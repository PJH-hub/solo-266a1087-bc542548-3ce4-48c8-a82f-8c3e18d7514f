"""FW thin-archive packager service (FastAPI).

Run locally:

    BUILD_ROOT=/path/to/build PYTHONPATH=service \
        python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000

In Docker Compose the build root is mounted at ``/samples/build``.

The ``/api/v1/package`` handler stages the produced normal ``.a`` in a
temporary file (``PACK_STAGE_DIR`` or the system temp dir) using bounded
1 MiB copy buffers and serves it via :class:`starlette.responses.FileResponse`
(64 KiB send chunks). Nothing in the request path buffers the ~160 MiB archive
in the process address space, so the service keeps delivering under a
128 MiB ``RLIMIT_AS`` cap.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from starlette.responses import FileResponse

from . import packager
from .errors import PackagingError

logger = logging.getLogger("fwpack")


def _default_build_root() -> str:
    return os.environ.get("BUILD_ROOT", "/build")


BUILD_ROOT = Path(_default_build_root())


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        removed = packager.sweep_stale_stage()
        if removed:
            logger.info("removed %d stale staging archive(s) at startup", removed)
    except Exception:  # noqa: BLE001 - cleanup must never block startup
        logger.exception("staging sweep failed")
    yield


app = FastAPI(
    title="FW Thin Archive Packager",
    version="1.1.0",
    lifespan=lifespan,
    description=(
        "Package the members actually pulled by a link from a GNU ar thin "
        "archive into a self-contained normal .a, preserving original order "
        "and object bytes. The response is streamed from a staging file with "
        "bounded memory, so large (~160 MiB) closures work under a 128 MiB "
        "process address-space limit."
    ),
)


class PackageRequest(BaseModel):
    entry: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="Entry .o path, relative to BUILD_ROOT or absolute inside it.",
        examples=["main.o"],
    )
    thin_archive: str = Field(
        ...,
        min_length=1,
        max_length=4096,
        description="GNU ar thin archive path, relative to BUILD_ROOT or absolute inside it.",
        examples=["lib/libfw_thin.a"],
    )
    output_name: str = Field(
        default="packed.a",
        max_length=255,
        description="Suggested download filename (sanitized).",
    )


def _toolchain_info() -> dict[str, Any]:
    info: dict[str, Any] = {"ar": shutil.which("ar"), "gcc": shutil.which("gcc"),
                            "nm": shutil.which("nm"), "readelf": shutil.which("readelf")}
    for tool in ("ar", "gcc"):
        path = info.get(tool)
        if path:
            try:
                proc = subprocess.run([path, "--version"], capture_output=True, text=True,
                                      timeout=5, check=False)
                info[f"{tool}_version"] = (proc.stdout or proc.stderr).splitlines()[0] if (
                    proc.stdout or proc.stderr) else ""
            except (OSError, subprocess.SubprocessError):
                info[f"{tool}_version"] = None
    return info


def _sanitize_filename(output_name: str | None) -> str:
    filename = os.path.basename(output_name or "packed.a")
    if not filename.endswith(".a"):
        filename += ".a"
    # Strip anything that could break the Content-Disposition header.
    filename = "".join(c for c in filename if c.isprintable() and c not in '"\r\n') or "packed.a"
    return filename


@app.get("/healthz", tags=["meta"])
@app.get("/health", tags=["meta"])
def healthz() -> dict[str, Any]:
    stage = packager.stage_dir()
    return {
        "status": "ok",
        "service": "fw-thin-packager",
        "version": app.version,
        "build_root": str(BUILD_ROOT),
        "build_root_exists": BUILD_ROOT.is_dir(),
        "stage_dir": str(stage),
        "stage_dir_writable": os.access(stage, os.W_OK),
        "toolchain": _toolchain_info(),
    }


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "fw-thin-packager",
        "version": app.version,
        "endpoints": {
            "health": "GET /healthz",
            "package": "POST /api/v1/package -> application/x-gnu-ar (normal .a, streamed)",
            "analyze": "POST /api/v1/analyze -> selection manifest JSON",
            "docs": "/docs",
        },
        "build_root": str(BUILD_ROOT),
        "stage_dir": str(packager.stage_dir()),
    }


@app.post("/api/v1/analyze", tags=["package"])
@app.post("/analyze", tags=["package"])
def analyze(req: PackageRequest) -> dict[str, Any]:
    """Return the selection manifest JSON.

    The same bounded streaming staging pass as ``/package`` is used (so the
    analysis stays flat under the address-space cap even for ~160 MiB
    closures); the staged archive is removed immediately and no binary body
    is returned.
    """
    staged = packager.stage_package(BUILD_ROOT, req.entry, req.thin_archive)
    try:
        return staged.manifest
    finally:
        packager.remove_stage_file(staged.path)


@app.post("/api/v1/package", tags=["package"])
@app.post("/package", tags=["package"])
def package(req: PackageRequest) -> FileResponse:
    """Return a normal GNU ``.a`` containing only the link-used members.

    Success: ``200`` with ``application/x-gnu-ar`` bytes streamed from a
    staging file and an ``X-Pack-Manifest-B64`` header carrying the full JSON
    manifest; ``X-Pack-Archive-Sha256`` is the SHA-256 of the exact body
    bytes. The staging file is removed after the response is sent.

    Failure: ``4xx`` JSON ``{"error": {code, message, location, details}}``;
    no archive body is produced and the service keeps serving later requests.
    """
    staged = packager.stage_package(BUILD_ROOT, req.entry, req.thin_archive)
    filename = _sanitize_filename(req.output_name)
    manifest_b64 = packager.manifest_header_value(staged.manifest)

    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Pack-Member-Count": str(staged.manifest["output"]["member_count"]),
        "X-Pack-Archive-Sha256": staged.sha256,
        "X-Pack-Manifest-B64": manifest_b64,
        "X-Pack-Stage-Seconds": f"{staged.stage_seconds:.3f}",
        "Cache-Control": "no-store",
    }
    return FileResponse(
        path=str(staged.path),
        media_type="application/x-gnu-ar",
        headers=headers,
        background=BackgroundTask(packager.remove_stage_file, staged.path),
    )


@app.exception_handler(PackagingError)
async def packaging_error_handler(_request: Any, exc: PackagingError) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content=exc.to_dict())


@app.exception_handler(Exception)
async def unhandled_error_handler(_request: Any, exc: Exception) -> JSONResponse:
    # Any unexpected failure still leaves a JSON envelope (never a bare 500
    # text page), and the process stays alive for subsequent requests.
    logger.exception("unhandled error while packaging: %s", exc)
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "packaging_internal_error",
                "message": f"internal packaging failure: {type(exc).__name__}: {exc}",
                "location": {},
                "details": {},
            }
        },
    )
