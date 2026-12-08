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
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import arfmt
from .elfread import ElfInfo, parse_elf_bytes
from .errors import (
    ObjectInvalid,
    PathSafety,
    RequiredObjectMissing,
    RequestValidation,
)


@dataclass
class MemberPlan:
    record: arfmt.ArMember
    order_index: int  # index among ordinary records in archive order
    display_name: str
    resolved_path: Path | None
    content: bytes | None
    elf: ElfInfo | None
    provider_symbols: list[str]
    source_sha256: str | None
    missing: bool = False
    selected: bool = False
    pulled_by: list[str] = field(default_factory=list)
    extraction_pass: int | None = None


@dataclass
class PackageResult:
    archive_bytes: bytes
    manifest: dict[str, Any]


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


def analyze(build_root: str | Path, entry_path: str, thin_archive_path: str) -> PackageResult:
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

    try:
        entry_bytes = entry_resolved.read_bytes()
    except OSError as exc:
        raise ObjectInvalid(f"cannot read entry object {entry_resolved}: {exc}",
                            location={"type": "path", "path": str(entry_resolved)}) from exc
    entry_elf = parse_elf_bytes(entry_bytes, str(entry_resolved))

    try:
        archive_bytes = thin_resolved.read_bytes()
    except OSError as exc:
        raise ObjectInvalid(f"cannot read archive {thin_resolved}: {exc}",
                            location={"type": "path", "path": str(thin_resolved)}) from exc

    archive = arfmt.parse_archive(archive_bytes, source_path=thin_resolved)
    records = archive.ordinary_members()

    plans: list[MemberPlan] = []
    for idx, rec in enumerate(records):
        plan = MemberPlan(
            record=rec,
            order_index=idx,
            display_name=rec.name,
            resolved_path=None,
            content=rec.data if not rec.thin_external else None,
            elf=None,
            provider_symbols=list(archive.index_names_by_offset.get(rec.header_offset, [])),
            source_sha256=None,
        )

        if not rec.thin_external and rec.data is not None:
            # Fat input: the member payload is inline.
            plan.content = rec.data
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
            try:
                content = resolved.read_bytes()
            except OSError as exc:
                raise ObjectInvalid(
                    f"cannot read thin member {rec.name}: {exc}",
                    location={"type": "path", "path": str(resolved),
                              "archive_offset": rec.header_offset},
                ) from exc
            plan.content = content
            plan.source_sha256 = _sha256(content)
            plan.elf = parse_elf_bytes(content, str(resolved))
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

    out_members = [
        arfmt.OutputMember(
            name=p.display_name,
            data=p.content or b"",
            symbols=p.provider_symbols,
            **_record_header_fields(p.record),
        )
        for p in selected_in_order
    ]
    packed = arfmt.write_fat_archive(out_members)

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
            "size_bytes": len(packed),
            "sha256": _sha256(packed),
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
                "object_size": len(p.content or b""),
                "sha256": p.source_sha256,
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
    return PackageResult(archive_bytes=packed, manifest=manifest)


def manifest_header_value(manifest: dict[str, Any]) -> str:
    raw = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")
