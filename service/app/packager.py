"""Thin-archive -> self-contained normal archive packaging.

The selection algorithm is the static-link closure used by GNU ld for a
single archive:

* start from the undefined global symbols of the entry object;
* walk the archive's ordinary members in stored order;
* whenever a member defines a currently undefined symbol, take it and add
  its own undefined symbols to the working set;
* iterate to a fixed point (this covers indirect references and dependencies
  that point at an earlier archive member).

The returned archive lists the chosen members in the *original library
order* (the set is the exact transitive closure the original link needed).
Same-basename objects living in different directories are distinct records
with distinct backing files and are both retained.

Memory strategy (the 160 MiB-objects / 128 MiB-address-space incident)
----------------------------------------------------------------------
Selection never holds member payloads: each thin backing object is parsed
with the bounded streaming ELF reader (only headers/symbol tables) and its
bytes are copied straight from the backing file into a staged output file in
1 MiB chunks while both the member and the whole-archive SHA-256 are computed
on the fly. The HTTP layer serves that staging file with ``FileResponse``
(64 KiB send chunks) and deletes it afterwards, so the process address space
stays flat regardless of the total size of the selected objects.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from . import arfmt
from .elfread import ElfInfo, parse_elf_bytes, parse_elf_file
from .errors import (
    ObjectInvalid,
    PathSafety,
    RequiredObjectMissing,
    RequestValidation,
)

COPY_CHUNK = 1 << 20  # 1 MiB copy/hash buffer: bounded resident memory


@dataclass
class MemberPlan:
    record: arfmt.ArMember
    order_index: int  # index among ordinary records in archive order
    display_name: str
    resolved_path: Path | None
    # Inline payload for fat-input members (already inside the parsed image);
    # None for file-backed thin members, whose bytes are streamed on demand.
    content: bytes | None
    elf: ElfInfo | None
    provider_symbols: list[str]
    source_sha256: str | None
    payload_size: int = 0
    missing: bool = False
    selected: bool = False
    pulled_by: list[str] = field(default_factory=list)
    extraction_pass: int | None = None


@dataclass
class PackageResult:
    """Back-compat in-memory result (used by tests and the CLI helper)."""

    archive_bytes: bytes
    manifest: dict[str, Any]


@dataclass
class StagedPackage:
    """A normal archive already streamed to a temporary staging file."""

    path: Path
    manifest: dict[str, Any]
    size_bytes: int
    sha256: str
    stage_seconds: float


@dataclass
class Selection:
    manifest: dict[str, Any]
    plans: list[MemberPlan]
    selected: list[MemberPlan]
    root: Path
    thin_resolved: Path


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.resolve(strict=False).is_relative_to(root.resolve(strict=False))
    except AttributeError:  # pragma: no cover - Python <3.9
        return str(path.resolve(strict=False)).startswith(
            str(root.resolve(strict=False)) + os.sep
        )


def resolve_under_root(build_root: str | Path, user_path: str, *, what: str) -> Path:
    """Resolve a client-supplied path and confine it to ``build_root``."""
    if not isinstance(user_path, str) or not user_path.strip():
        raise RequestValidation(f"{what} path must be a non-empty string")
    if "\x00" in user_path:
        raise RequestValidation(f"{what} path contains a NUL byte")
    root = Path(build_root).resolve(strict=False)
    p = Path(user_path)
    if p.is_absolute():
        resolved = p.resolve(strict=False)
    else:
        resolved = (root / p).resolve(strict=False)
    if not _is_within(resolved, root):
        raise PathSafety(
            f"{what} path {user_path!r} escapes the configured build directory {root}",
            location={"type": "path", "path": str(resolved), "build_root": str(root),
                      "requested": user_path},
        )
    return resolved


def resolve_member_path(build_root: str | Path, archive_path: Path, record_name: str) -> Path:
    """Resolve a thin member's stored name to its backing object path.

    GNU ar encodes thin member names *relative to the archive's directory*
    (it rebases the member path argument; e.g. creating ``lib/t.a`` with
    member ``obj/x.o`` from the build root stores ``../obj/x.o``). Absolute
    stored names are used verbatim. Archives produced by other tooling may
    instead store build-root-relative names, so that base is tried second.
    Existing candidates win; if none exist the canonical archive-relative
    candidate is returned for the missing-object error.
    """
    root = Path(build_root).resolve(strict=False)
    name = record_name.replace("\\", "/")
    p = Path(name)
    if p.is_absolute():
        candidates = [p]
    else:
        candidates = [
            archive_path.parent / p,  # canonical GNU thin encoding
            root / p,                 # build-root-relative fallback
        ]
    for cand in candidates:
        if cand.exists():
            return cand.resolve(strict=False)
    return candidates[0].resolve(strict=False)


def _record_header_fields(member: arfmt.ArMember) -> dict[str, int]:
    return {
        "mtime": member.mtime or 0,
        "uid": member.uid or 0,
        "gid": member.gid or 0,
        "mode": member.mode or 0o644,
    }


def stage_dir() -> Path:
    """Directory used for streamed output archives (override via ``PACK_STAGE_DIR``)."""
    configured = os.environ.get("PACK_STAGE_DIR", "").strip()
    if configured:
        path = Path(configured)
    else:
        path = Path(tempfile.gettempdir()) / "fw-packager-stage"
    path.mkdir(parents=True, exist_ok=True)
    return path


def sweep_stale_stage(max_age_seconds: float = 3600.0) -> int:
    """Best-effort removal of leftover ``fwpack-*.a`` staging files.

    Runs at service startup so a previous killed process cannot accumulate
    temporary archives forever. Files newer than ``max_age_seconds`` are left
    alone (they may belong to a live peer).
    """
    removed = 0
    try:
        directory = stage_dir()
        cutoff = time.time() - max_age_seconds
        for entry in directory.glob("fwpack-*.a"):
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def remove_stage_file(path: str | Path) -> None:
    """Response background-task cleanup."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Selection (symbol closure) — no payload buffering
# ---------------------------------------------------------------------------


def select_package(build_root: str | Path, entry_path: str, thin_archive_path: str) -> Selection:
    root = Path(build_root)
    if not root.is_dir():
        raise RequestValidation(
            f"configured BUILD_ROOT does not exist or is not a directory: {root}",
            location={"type": "build_root", "path": str(root)},
        )

    entry_resolved = resolve_under_root(root, entry_path, what="entry .o")
    thin_resolved = resolve_under_root(root, thin_archive_path, what="thin archive")

    if not entry_resolved.is_file():
        raise RequestValidation(
            f"entry object does not exist: {entry_resolved}",
            location={"type": "path", "path": str(entry_resolved)},
        )
    if entry_resolved.suffix != ".o":
        raise RequestValidation(
            f"entry must be a .o object file, got {entry_resolved.name!r}",
            location={"type": "path", "path": str(entry_resolved)},
        )
    if not thin_resolved.is_file():
        raise RequestValidation(
            f"thin archive does not exist: {thin_resolved}",
            location={"type": "path", "path": str(thin_resolved)},
        )

    # The entry is conventionally small; parse it with the bounded reader too.
    entry_elf = parse_elf_file(entry_resolved)

    try:
        archive_bytes = thin_resolved.read_bytes()
    except OSError as exc:
        raise ObjectInvalid(f"cannot read archive {thin_resolved}: {exc}",
                            location={"type": "path", "path": str(thin_resolved)}) from exc

    archive = arfmt.parse_archive(archive_bytes, source_path=thin_resolved)
    records = archive.ordinary_members()

    plans: list[MemberPlan] = []
    for idx, rec in enumerate(records):
        index_symbols = list(archive.index_names_by_offset.get(rec.header_offset, []))
        plan = MemberPlan(
            record=rec,
            order_index=idx,
            display_name=rec.name,
            resolved_path=None,
            content=rec.data if not rec.thin_external else None,
            elf=None,
            provider_symbols=index_symbols,
            source_sha256=None,
            payload_size=rec.size if not rec.thin_external else 0,
        )

        if not rec.thin_external and rec.data is not None:
            # Fat input: the member payload is inline in the parsed image.
            plan.payload_size = len(rec.data)
            plan.source_sha256 = _sha256(rec.data)
            plan.elf = parse_elf_bytes(rec.data, rec.name)
            plan.provider_symbols = list(plan.elf.defined_globals)
            plans.append(plan)
            continue

        resolved = resolve_member_path(root, thin_resolved, rec.name)
        plan.resolved_path = resolved
        if not _is_within(resolved, root):
            raise PathSafety(
                f"thin member {rec.name!r} resolves outside the build directory: {resolved}",
                location={"type": "path", "path": str(resolved),
                          "archive_offset": rec.header_offset, "member_name": rec.name},
            )
        if resolved.is_file():
            # Bounded streaming ELF parse: large calibration sections are not
            # read into memory here; the bytes are copied later during staging.
            try:
                plan.elf = parse_elf_file(resolved)
                plan.payload_size = resolved.stat().st_size
            except ObjectInvalid:
                raise
            except OSError as exc:
                raise ObjectInvalid(
                    f"cannot read thin member {rec.name}: {exc}",
                    location={"type": "path", "path": str(resolved),
                              "archive_offset": rec.header_offset},
                ) from exc
            plan.provider_symbols = list(plan.elf.defined_globals)
        else:
            # Missing backing file. The archive's own symbol index still tells
            # us what this record would provide; the closure decides whether
            # the object is actually required by the link.
            plan.missing = True
            if not plan.provider_symbols:
                plan.provider_symbols = []
        plans.append(plan)

    # --- fixed-point closure in archive order ---------------------------
    # `pending` holds undefined symbols not yet assigned to a provider. When a
    # member is selected it satisfies every pending symbol it defines (removed
    # from pending), and its own undefined symbols join pending. Repeated
    # ordered passes cover dependencies that point at an earlier record. This
    # mirrors ld's archive-index walk: for a duplicated symbol the first
    # member in archive order that defines it is the one extracted.
    pending: set[str] = set(entry_elf.undefined_globals)
    all_required: set[str] = set(pending)
    selected: list[MemberPlan] = []
    selected_set: set[int] = set()
    pass_no = 0
    while True:
        pass_no += 1
        changed = False
        for plan in plans:
            if plan.order_index in selected_set:
                continue
            hits = sorted(set(plan.provider_symbols) & pending)
            if not hits:
                continue
            if plan.missing:
                raise RequiredObjectMissing(
                    "link needs thin-archive member "
                    f"{plan.display_name!r} but its object file is missing: "
                    f"{plan.resolved_path}",
                    location={
                        "type": "path",
                        "path": str(plan.resolved_path),
                        "archive_path": str(thin_resolved),
                        "archive_offset": plan.record.header_offset,
                        "member_name": plan.display_name,
                        "required_symbols": hits,
                    },
                    details={"code_hint": "restore the object under the build directory "
                                          "or regenerate the thin archive"},
                )
            # This member wins the symbols it currently satisfies.
            pending.difference_update(hits)
            plan.selected = True
            plan.pulled_by = hits
            plan.extraction_pass = pass_no
            selected.append(plan)
            selected_set.add(plan.order_index)
            if plan.elf is not None:
                new_undefined = set(plan.elf.undefined_globals)
                pending.update(new_undefined)
                all_required.update(new_undefined)
            changed = True
        if not changed:
            break
    # Symbols still pending are satisfied by outside libraries (e.g. libc);
    # they are not part of this archive's closure.

    # Output order = original archive order (not extraction order).
    selected_in_order = [p for p in plans if p.selected]

    manifest: dict[str, Any] = {
        "schema": "fw-thin-packager-manifest/1",
        "build_root": str(root),
        "request": {"entry": entry_path, "thin_archive": thin_archive_path},
        "input_kind": archive.kind,
        "archive_magic": archive.magic.decode("ascii", errors="replace"),
        "entry": {
            "name": entry_resolved.name,
            "path": str(entry_resolved),
            "elf_class": entry_elf.elf_class,
            "e_machine": entry_elf.e_machine,
            "defined_symbols": entry_elf.defined_globals,
            "undefined_symbols": entry_elf.undefined_globals,
        },
        "output": {
            "format": "gnu-ar",
            "kind": "fat",
            "member_count": len(selected_in_order),
            "size_bytes": 0,  # filled by the streaming builder
            "sha256": None,    # filled by the streaming builder
            "streaming": True,
        },
        "members": [
            {
                "order": i,
                "name": p.display_name,
                "source_path": str(p.resolved_path) if p.resolved_path else p.record.name,
                "build_relative_path": (
                    os.path.relpath(p.resolved_path, root)
                    if p.resolved_path is not None and _is_within(p.resolved_path, root)
                    else None
                ),
                "archive_offset": p.record.header_offset,
                "record_size_field": p.record.size,
                "object_size": p.payload_size,
                "sha256": None,  # filled while streaming the payload
                "symbols": p.provider_symbols,
                "pulled_by": p.pulled_by,
                "extraction_pass": p.extraction_pass,
            }
            for i, p in enumerate(selected_in_order)
        ],
        "excluded": [
            {
                "name": p.display_name,
                "archive_offset": p.record.header_offset,
                "source_path": str(p.resolved_path) if p.resolved_path else p.record.name,
                "reason": "no currently undefined global symbol is provided by this member",
                "available": not p.missing,
            }
            for p in plans
            if not p.selected
        ],
        "closure": {
            "entry_undefined": sorted(entry_elf.undefined_globals),
            "archive_resolved_symbols": sorted(
                {s for p in selected_in_order for s in p.pulled_by}
            ),
            "all_required_symbols": sorted(all_required),
            "still_pending_after_archive": sorted(pending),
            "extraction_order": [p.display_name for p in selected],
            "output_order": [p.display_name for p in selected_in_order],
        },
    }
    return Selection(
        manifest=manifest,
        plans=plans,
        selected=selected_in_order,
        root=root,
        thin_resolved=thin_resolved,
    )


# ---------------------------------------------------------------------------
# Streaming archive construction
# ---------------------------------------------------------------------------


class _HashingSink:
    """File-like wrapper that hashes every byte written to the archive."""

    def __init__(self, underlying: BinaryIO) -> None:
        self._underlying = underlying
        self._hasher = hashlib.sha256()

    def write(self, data: bytes) -> int:
        self._hasher.update(data)
        return self._underlying.write(data)

    def flush(self) -> None:
        self._underlying.flush()

    @property
    def sha256(self) -> str:
        return self._hasher.hexdigest()


def _copy_plan_payload(plan: MemberPlan, sink: BinaryIO) -> tuple[int, str]:
    """Copy one selected member's original bytes to ``sink``; hash them.

    Thin members are streamed from their backing ``.o`` file in bounded
    chunks. Fat-inline members use the bytes already parsed from the input
    archive. The member bytes are copied verbatim (no transformation).
    """
    member_hasher = hashlib.sha256()
    copied = 0

    if plan.resolved_path is not None and plan.record.thin_external:
        try:
            with plan.resolved_path.open("rb") as src:
                while True:
                    chunk = src.read(COPY_CHUNK)
                    if not chunk:
                        break
                    sink.write(chunk)
                    member_hasher.update(chunk)
                    copied += len(chunk)
        except OSError as exc:
            raise ObjectInvalid(
                f"cannot stream thin member {plan.display_name} from {plan.resolved_path}: {exc}",
                location={"type": "path", "path": str(plan.resolved_path),
                          "archive_offset": plan.record.header_offset},
            ) from exc
    elif plan.content is not None:
        data = plan.content
        for start in range(0, len(data), COPY_CHUNK):
            chunk = data[start : start + COPY_CHUNK]
            sink.write(chunk)
            member_hasher.update(chunk)
            copied += len(chunk)
    else:  # pragma: no cover - closure rejects missing plans before build
        raise ObjectInvalid(
            f"selected member {plan.display_name!r} has no readable payload",
            location={"type": "path",
                      "path": str(plan.resolved_path) if plan.resolved_path else None,
                      "archive_offset": plan.record.header_offset},
        )

    if copied != plan.payload_size:
        raise ObjectInvalid(
            f"member {plan.display_name!r} changed size during packaging: "
            f"record/stat size {plan.payload_size}, copied {copied}",
            location={"type": "path",
                      "path": str(plan.resolved_path) if plan.resolved_path else None,
                      "archive_offset": plan.record.header_offset},
        )
    return copied, member_hasher.hexdigest()


def build_selection_archive(selection: Selection, sink: BinaryIO) -> int:
    """Write the selected members as a fat GNU ar archive to ``sink``.

    Fills ``selection.manifest["output"]`` and each member's ``sha256``.
    Returns the total archive size. Wrap ``sink`` in :class:`_HashingSink` to
    obtain the whole-archive SHA-256 of exactly the bytes written.
    """
    entries = [
        arfmt.ArchiveEntry(
            name=p.display_name,
            size=p.payload_size,
            symbols=p.provider_symbols,
            **_record_header_fields(p.record),
        )
        for p in selection.selected
    ]
    member_manifests = selection.manifest["members"]
    if len(member_manifests) != len(selection.selected):  # pragma: no cover
        raise RuntimeError("manifest/selection member count mismatch")

    def copy_payload(index: int, entry: arfmt.ArchiveEntry, out: BinaryIO) -> int:
        plan = selection.selected[index]
        copied, member_sha = _copy_plan_payload(plan, out)
        member_manifests[index]["sha256"] = member_sha
        plan.source_sha256 = member_sha
        return copied

    total = arfmt.write_streaming_archive(sink, entries, copy_payload)
    selection.manifest["output"]["size_bytes"] = total
    # The sink may be a _HashingSink; its ``sha256`` is a property returning
    # the digest string (a plain file/BytesIO has no such attribute).
    sha_value = getattr(sink, "sha256", None)
    if isinstance(sha_value, str):
        selection.manifest["output"]["sha256"] = sha_value
    elif callable(sha_value):  # pragma: no cover - alternate sink protocol
        selection.manifest["output"]["sha256"] = sha_value()
    return total


def analyze(build_root: str | Path, entry_path: str, thin_archive_path: str) -> PackageResult:
    """Full selection + in-memory archive build (CLI/tests/``/analyze``).

    The selection itself is streaming; only the final assembled archive bytes
    are held (small sample workloads). The HTTP ``/package`` path uses
    :func:`stage_package` to stay bounded at 160 MiB scale.
    """
    selection = select_package(build_root, entry_path, thin_archive_path)
    buf = io.BytesIO()
    hashing = _HashingSink(buf)
    build_selection_archive(selection, hashing)
    packed = buf.getvalue()
    if selection.manifest["output"]["sha256"] is None:
        selection.manifest["output"]["sha256"] = _sha256(packed)
    return PackageResult(archive_bytes=packed, manifest=selection.manifest)


def package_to_file(
    build_root: str | Path,
    entry_path: str,
    thin_archive_path: str,
    out_path: str | Path,
) -> dict[str, Any]:
    """Stream the packaged archive directly to ``out_path`` (CLI)."""
    selection = select_package(build_root, entry_path, thin_archive_path)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as fh:
        hashing = _HashingSink(fh)
        build_selection_archive(selection, hashing)
        fh.flush()
    return selection.manifest


def stage_package(
    build_root: str | Path,
    entry_path: str,
    thin_archive_path: str,
) -> StagedPackage:
    """Select and stream the archive into a temporary staging file.

    The file is the exact response body; the returned manifest carries the
    matching output SHA-256 (computed over the same byte stream).
    """
    started = time.monotonic()
    selection = select_package(build_root, entry_path, thin_archive_path)
    directory = stage_dir()
    fd, raw_name = tempfile.mkstemp(prefix="fwpack-", suffix=".a", dir=str(directory))
    staged = Path(raw_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            hashing = _HashingSink(fh)
            size = build_selection_archive(selection, hashing)
            fh.flush()
            os.fsync(fh.fileno())
        digest = hashing.sha256
    except BaseException:
        remove_stage_file(staged)
        raise
    return StagedPackage(
        path=staged,
        manifest=selection.manifest,
        size_bytes=size,
        sha256=digest,
        stage_seconds=time.monotonic() - started,
    )


def manifest_header_value(manifest: dict[str, Any]) -> str:
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
