"""FW thin-archive packager service (FastAPI).

Run locally:

    BUILD_ROOT=/path/to/build PYTHONPATH=service \
        python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000

In Docker Compose the build root is mounted at ``/samples/build``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import packager
from .errors import PackagingError


def _default_build_root() -> str:
    return os.environ.get("BUILD_ROOT", "/build")


BUILD_ROOT = Path(_default_build_root())

app = FastAPI(
    title="FW Thin Archive Packager",
    version="1.0.0",
    description=(
        "Package the members actually pulled by a link from a GNU ar thin "
        "archive into a self-contained normal .a, preserving original order."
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


@app.get("/healthz", tags=["meta"])
@app.get("/health", tags=["meta"])
def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "fw-thin-packager",
        "version": app.version,
        "build_root": str(BUILD_ROOT),
        "build_root_exists": BUILD_ROOT.is_dir(),
        "toolchain": _toolchain_info(),
    }


@app.get("/", tags=["meta"])
def root() -> dict[str, Any]:
    return {
        "service": "fw-thin-packager",
        "endpoints": {
            "health": "GET /healthz",
            "package": "POST /api/v1/package -> application/x-gnu-ar (normal .a)",
            "analyze": "POST /api/v1/analyze -> selection manifest JSON",
            "docs": "/docs",
        },
        "build_root": str(BUILD_ROOT),
    }


@app.post("/api/v1/analyze", tags=["package"])
@app.post("/analyze", tags=["package"])
def analyze(req: PackageRequest) -> dict[str, Any]:
    """Run the full analysis and return the selection manifest (no archive)."""
    result = packager.analyze(BUILD_ROOT, req.entry, req.thin_archive)
    return result.manifest


@app.post("/api/v1/package", tags=["package"])
@app.post("/package", tags=["package"])
def package(req: PackageRequest) -> Response:
    """Return a normal GNU ``.a`` containing only the link-used members.

    Success: ``200`` with ``application/x-gnu-ar`` bytes and an
    ``X-Pack-Manifest-B64`` header carrying the full JSON manifest.

    Failure: ``4xx`` JSON ``{"error": {code, message, location, details}}``;
    no archive body is produced and the service keeps serving later requests.
    """
    result = packager.analyze(BUILD_ROOT, req.entry, req.thin_archive)

    filename = os.path.basename(req.output_name or "packed.a")
    if not filename.endswith(".a"):
        filename += ".a"
    # Strip anything that could break the Content-Disposition header.
    filename = "".join(c for c in filename if c.isprintable() and c not in '"\r\n') or "packed.a"

    manifest_b64 = packager.manifest_header_value(result.manifest)
    return Response(
        content=result.archive_bytes,
        media_type="application/x-gnu-ar",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Pack-Member-Count": str(result.manifest["output"]["member_count"]),
            "X-Pack-Archive-Sha256": result.manifest["output"]["sha256"],
            "X-Pack-Manifest-B64": manifest_b64,
            "Cache-Control": "no-store",
        },
    )


@app.exception_handler(PackagingError)
async def packaging_error_handler(_request: Any, exc: PackagingError) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content=exc.to_dict())
