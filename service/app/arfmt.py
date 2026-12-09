"""GNU ``ar`` archive parser and a small standard-archive writer.

The packager needs to:

1. Walk a GNU **thin** archive (magic ``!<thin>\\n``) record by record,
   reporting the exact offset of a bad magic, an incomplete 60-byte member
   header, a bad ``\\`\\n`` end marker or an unparsable size field.
2. Decode GNU member names: inline ``name/`` fields and the ``//`` long-name
   table referenced by ``/offset`` fields.
3. Read the GNU ``/`` symbol index so that a *missing* thin member can still
   be judged against the link's symbol requirements.
4. Emit a normal (fat) GNU archive containing exactly the selected member
   bytes, preserving the original record names and their original order, with
   a freshly generated ``/`` symbol table and ``//`` long-name table.

The writer deliberately emits every ordinary member through a ``//``
reference (exactly what GNU ``ar`` does for thin members), which keeps names
such as ``obj/d2/util.o`` and duplicate basenames unambiguous.
"""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Sequence

from .errors import ArchiveHeader, ArchiveMagic, ArchiveTruncated, ArchiveFormat

AR_MAGIC_FAT = b"!<arch>\n"
AR_MAGIC_THIN = b"!<thin>\n"
HEADER_SIZE = 60
END_MARKER = b"`\n"
NAME_FIELD = 16

SPECIAL_SYMTAB = "/"
SPECIAL_LONGNAMES = "//"
SPECIAL_SYM64 = "/SYM64/"


@dataclass
class ArMember:
    """One 60-byte ar member record."""

    header_offset: int
    name: str  # decoded name as tools like `ar t` would print it
    raw_name_field: bytes
    mtime: int | None
    uid: int | None
    gid: int | None
    mode: int  # permission bits (octal field decoded)
    size: int  # value of the size field
    is_symbol_table: bool = False
    is_longname_table: bool = False
    is_sym64_table: bool = False
    # Inline payload for special members and for members of fat archives.
    data: bytes | None = None
    data_offset: int | None = None
    # Thin ordinary members carry no inline payload; the size field is the
    # size of the external file named by ``name``.
    thin_external: bool = False
    longname_ref_offset: int | None = None


@dataclass
class ArArchive:
    raw: bytes
    kind: str  # "fat" | "thin"
    magic: bytes
    members: list[ArMember] = field(default_factory=list)
    # offset (inside the // payload) -> long name
    long_names: dict[int, str] = field(default_factory=dict)
    # GNU 32-bit symbol index: header offset of the defining record -> names
    index_names_by_offset: dict[int, list[str]] = field(default_factory=dict)
    index_symbols: list[str] = field(default_factory=list)

    def ordinary_members(self) -> list[ArMember]:
        return [
            m
            for m in self.members
            if not m.is_symbol_table and not m.is_longname_table and not m.is_sym64_table
        ]


def _location(offset: int, **extra: Any) -> dict[str, Any]:
    loc: dict[str, Any] = {"type": "archive_offset", "offset": offset}
    loc.update(extra)
    return loc


def _parse_decimal_field(raw: bytes, offset: int, field_name: str, *, allow_blank: bool = False) -> int | None:
    text = raw.decode("ascii", errors="replace").strip()
    if text == "":
        if allow_blank:
            return None
        raise ArchiveHeader(
            f"ar member {field_name} field at offset {offset} is empty",
            location=_location(offset, field=field_name, actual=raw),
        )
    if not text.isdigit():
        raise ArchiveHeader(
            f"ar member {field_name} field at offset {offset} is not a decimal number: {text!r}",
            location=_location(offset, field=field_name, actual=raw),
        )
    return int(text)


def _parse_mode_field(raw: bytes, offset: int) -> int:
    text = raw.decode("ascii", errors="replace").strip()
    if not text:
        return 0o644
    if not all(c in "01234567" for c in text):
        raise ArchiveHeader(
            f"ar mode field at offset {offset} is not octal: {text!r}",
            location=_location(offset, field="mode", actual=raw),
        )
    return int(text, 8)


def _decode_long_table(payload: bytes) -> dict[int, str]:
    """Decode a GNU ``//`` long-name table (``name/\\n`` entries)."""
    table: dict[int, str] = {}
    p = 0
    n = len(payload)
    while p < n:
        term = payload.find(b"/\n", p)
        if term == -1:
            # Tolerate a bare newline / NUL termination from other producers.
            term_nl = payload.find(b"\n", p)
            term_nul = payload.find(b"\x00", p)
            candidates = [x for x in (term_nl, term_nul) if x != -1]
            if not candidates:
                table[p] = payload[p:].decode("utf-8", errors="replace")
                break
            end = min(candidates)
            table[p] = payload[p:end].decode("utf-8", errors="replace")
            p = end + 1
            continue
        table[p] = payload[p:term].decode("utf-8", errors="replace")
        p = term + 2
    return table


def _decode_member_name(raw: bytes, long_names: dict[int, str], header_offset: int) -> tuple[str, int | None]:
    """Return (display name, long-table ref offset or None)."""
    stripped = raw.rstrip(b" ")
    if stripped == b"/":
        return SPECIAL_SYMTAB, None
    if stripped == b"//":
        return SPECIAL_LONGNAMES, None
    if stripped == SPECIAL_SYM64.encode("ascii"):
        return SPECIAL_SYM64, None
    if stripped.startswith(b"/"):
        ref = stripped[1:]
        if ref.isdigit():
            off = int(ref)
            if off not in long_names:
                raise ArchiveHeader(
                    f"member name reference /{off} at archive offset {header_offset} "
                    "does not point into the // long-name table",
                    location=_location(header_offset, name_field=raw),
                )
            return long_names[off], off
    # Inline GNU/BSD short name: "foo.o/" (GNU) or "foo.o" padded (BSD).
    name = stripped.decode("utf-8", errors="replace")
    if name.endswith("/"):
        name = name[:-1]
    return name, None


def _parse_gnu_symtab(data: bytes, archive: ArArchive, member: ArMember) -> None:
    """Parse the 32-bit GNU ``/`` symbol index."""
    if len(data) < 4:
        raise ArchiveFormat(
            "GNU symbol table is shorter than its 4-byte symbol count",
            location=_location(member.header_offset, member_name="/"),
        )
    (count,) = struct.unpack_from(">I", data, 0)
    header_bytes = 4 + 4 * count
    if header_bytes > len(data):
        raise ArchiveTruncated(
            f"symbol table at offset {member.header_offset} declares {count} symbols "
            f"but its offset array needs {header_bytes} bytes; table size is {len(data)}",
            location=_location(member.data_offset or member.header_offset + HEADER_SIZE,
                               member_name="/", declared_count=count),
        )
    offsets = list(struct.unpack_from(f">{count}I", data, 4))
    names_blob = data[header_bytes:]
    names = names_blob.split(b"\x00")
    for i, off in enumerate(offsets):
        if i >= len(names):
            raise ArchiveTruncated(
                f"symbol table at offset {member.header_offset} is missing name {i}",
                location=_location(member.header_offset, member_name="/"),
            )
        name = names[i].decode("utf-8", errors="replace")
        archive.index_symbols.append(name)
        archive.index_names_by_offset.setdefault(off, []).append(name)


def _parse_sym64(data: bytes, member: ArMember) -> None:
    # Best-effort: /SYM64/ uses an 8-byte big-endian count followed by
    # 8-byte offsets. Our outputs never need it; input archives from the
    # sample toolchain are 32-bit.
    if len(data) < 8:
        raise ArchiveFormat("truncated /SYM64/ symbol table",
                            location=_location(member.header_offset, member_name="/SYM64/"))
    (count,) = struct.unpack_from(">Q", data, 0)
    needed = 8 + 8 * count
    if needed > len(data):
        raise ArchiveTruncated(
            f"/SYM64/ table declares {count} symbols but is truncated",
            location=_location(member.header_offset, member_name="/SYM64/"),
        )
    # Names follow the offset array; map nothing into index_names_by_offset
    # because this path is not exercised by the samples.
    names_blob = data[needed:]
    for raw_name in names_blob.split(b"\x00")[:count]:
        if raw_name:
            pass  # parsed for validation only


def parse_archive(buf: bytes, *, source_path: str | Path | None = None) -> ArArchive:
    """Parse a complete ar archive image.

    Structural problems raise :class:`ArchiveMagic` / :class:`ArchiveTruncated`
    / :class:`ArchiveHeader` with the offending offset.
    """
    where = f" ({source_path})" if source_path else ""
    if len(buf) < len(AR_MAGIC_FAT):
        raise ArchiveMagic(
            f"archive{where} is only {len(buf)} bytes; need an 8-byte ar magic",
            location={"type": "path" if source_path else "archive_offset",
                      "path": str(source_path) if source_path else None,
                      "offset": 0, "available_bytes": len(buf)},
        )
    magic = buf[:8]
    if magic == AR_MAGIC_THIN:
        kind = "thin"
    elif magic == AR_MAGIC_FAT:
        kind = "fat"
    else:
        raise ArchiveMagic(
            f"bad ar magic at offset 0{where}: found {magic!r}; "
            f"expected {AR_MAGIC_FAT!r} (normal) or {AR_MAGIC_THIN!r} (thin)",
            location={
                "type": "path" if source_path else "archive_offset",
                "path": str(source_path) if source_path else None,
                "offset": 0,
                "actual_magic_hex": magic.hex(),
                "actual_magic_ascii": magic.decode("latin-1", errors="replace"),
            },
        )

    archive = ArArchive(raw=buf, kind=kind, magic=magic)
    off = len(AR_MAGIC_FAT)

    while off < len(buf):
        record_start = off
        if len(buf) - off < HEADER_SIZE:
            raise ArchiveTruncated(
                f"member record header truncated at archive offset {record_start}{where}: "
                f"need {HEADER_SIZE} bytes for the ar header, only {len(buf) - off} remain",
                location=_location(
                    record_start,
                    path=str(source_path) if source_path else None,
                    needed_bytes=HEADER_SIZE,
                    available_bytes=len(buf) - off,
                    record_stage="header",
                ),
            )
        hdr = buf[off : off + HEADER_SIZE]
        if hdr[58:60] != END_MARKER:
            raise ArchiveHeader(
                f"bad ar header end marker at offset {record_start + 58}{where}: "
                f"found {hdr[58:60]!r}, expected {END_MARKER!r}",
                location=_location(
                    record_start + 58,
                    path=str(source_path) if source_path else None,
                    actual_end_marker_hex=hdr[58:60].hex(),
                ),
            )

        name_field = hdr[0:16]
        mtime = _parse_decimal_field(hdr[16:28], record_start + 16, "mtime", allow_blank=True)
        uid = _parse_decimal_field(hdr[28:34], record_start + 28, "uid", allow_blank=True)
        gid = _parse_decimal_field(hdr[34:40], record_start + 34, "gid", allow_blank=True)
        mode = _parse_mode_field(hdr[40:48], record_start + 40)
        size = _parse_decimal_field(hdr[48:58], record_start + 48, "size")
        assert size is not None

        # Long-name table may appear before its referencing members; we need
        # its payload decoded before names can be resolved. Special records
        # are therefore parsed inline first, and name decoding happens in a
        # second pass below.
        member = ArMember(
            header_offset=record_start,
            name="",
            raw_name_field=name_field,
            mtime=mtime,
            uid=uid,
            gid=gid,
            mode=mode,
            size=size,
        )

        stripped_name = name_field.rstrip(b" ")
        if stripped_name == b"/":
            member.is_symbol_table = True
            data_start = record_start + HEADER_SIZE
            if len(buf) < data_start + size:
                raise ArchiveTruncated(
                    f"symbol table data truncated at offset {data_start}{where}: "
                    f"declared size {size}, available {len(buf) - data_start}",
                    location=_location(data_start, path=str(source_path) if source_path else None,
                                       declared_size=size, record_stage="symbol_table_data"),
                )
            member.data_offset = data_start
            member.data = buf[data_start : data_start + size]
            _parse_gnu_symtab(member.data, archive, member)
            off = data_start + size + (size & 1)
        elif stripped_name == b"//":
            member.is_longname_table = True
            data_start = record_start + HEADER_SIZE
            if len(buf) < data_start + size:
                raise ArchiveTruncated(
                    f"long-name table data truncated at offset {data_start}{where}: "
                    f"declared size {size}, available {len(buf) - data_start}",
                    location=_location(data_start, path=str(source_path) if source_path else None,
                                       declared_size=size, record_stage="longname_table_data"),
                )
            member.data_offset = data_start
            member.data = buf[data_start : data_start + size]
            archive.long_names = _decode_long_table(member.data)
            off = data_start + size + (size & 1)
        elif stripped_name == SPECIAL_SYM64.encode("ascii"):
            member.is_sym64_table = True
            data_start = record_start + HEADER_SIZE
            if len(buf) < data_start + size:
                raise ArchiveTruncated(
                    f"/SYM64/ data truncated at offset {data_start}{where}",
                    location=_location(data_start, path=str(source_path) if source_path else None),
                )
            member.data_offset = data_start
            member.data = buf[data_start : data_start + size]
            _parse_sym64(member.data, member)
            off = data_start + size + (size & 1)
        elif kind == "thin":
            # Ordinary thin member: header only; ``size`` describes the
            # external backing file and no payload (or padding) follows.
            member.thin_external = True
            off = record_start + HEADER_SIZE
        else:
            data_start = record_start + HEADER_SIZE
            if len(buf) < data_start + size:
                raise ArchiveTruncated(
                    f"member {name_field!r} data truncated at offset {data_start}{where}: "
                    f"declared size {size}, available {len(buf) - data_start}",
                    location=_location(
                        data_start,
                        path=str(source_path) if source_path else None,
                        member_name_field=name_field.decode("ascii", errors="replace"),
                        declared_size=size,
                        record_stage="member_data",
                    ),
                )
            member.data_offset = data_start
            member.data = buf[data_start : data_start + size]
            off = data_start + size + (size & 1)

        archive.members.append(member)

    # Second pass: decode names now that the // table is known.
    for member in archive.members:
        member.name, member.longname_ref_offset = _decode_member_name(
            member.raw_name_field, archive.long_names, member.header_offset
        )

    return archive


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


@dataclass
class OutputMember:
    name: str
    data: bytes
    symbols: list[str]
    mode: int = 0o644
    mtime: int = 0
    uid: int = 0
    gid: int = 0


def _ar_field(value: str, width: int, what: str) -> bytes:
    raw = value.encode("ascii")
    if len(raw) > width:
        raise ArchiveFormat(
            f"ar {what} value {value!r} is longer than {width} bytes",
            location={"type": "writer", "field": what, "value": value},
        )
    return raw + b" " * (width - len(raw))


def _ar_header(
    name_field: bytes,
    size: int,
    *,
    mtime: int | None = 0,
    uid: int | None = 0,
    gid: int | None = 0,
    mode: int | None = 0o644,
    blank_numerics: bool = False,
) -> bytes:
    if len(name_field) != NAME_FIELD:
        raise ArchiveFormat(f"ar name field must be {NAME_FIELD} bytes, got {len(name_field)}")
    if blank_numerics:
        mtime_b = b" " * 12
        uid_b = b" " * 6
        gid_b = b" " * 6
        mode_b = b" " * 8
    else:
        mtime_b = _ar_field(str(mtime if mtime is not None else 0), 12, "mtime")
        uid_b = _ar_field(str(uid if uid is not None else 0), 6, "uid")
        gid_b = _ar_field(str(gid if gid is not None else 0), 6, "gid")
        mode_text = oct(mode if mode is not None else 0o644)[2:]
        mode_b = _ar_field(mode_text, 8, "mode")
    size_b = _ar_field(str(size), 10, "size")
    header = name_field + mtime_b + uid_b + gid_b + mode_b + size_b + END_MARKER
    assert len(header) == HEADER_SIZE
    return header


@dataclass
class ArchiveEntry:
    """One output archive member; payload is supplied by a copy callback."""

    name: str
    size: int
    symbols: list[str]
    mode: int = 0o644
    mtime: int = 0
    uid: int = 0
    gid: int = 0


@dataclass
class ArchiveLayout:
    long_blob: bytes
    long_refs: list[int]
    sym_data: bytes
    sym_data_len: int
    sym_data_padded: int
    long_header_off: int
    long_data_off: int
    long_data_padded: int
    first_member_off: int
    member_offsets: list[int]
    total_size: int


def build_archive_layout(entries: Sequence[ArchiveEntry]) -> ArchiveLayout:
    """Compute all absolute offsets and the small ``/`` and ``//`` payloads."""
    # Long-name table: every member name encoded as ``name/\n``.
    long_blob = bytearray()
    long_refs: list[int] = []
    for m in entries:
        long_refs.append(len(long_blob))
        long_blob += m.name.encode("utf-8") + b"/\n"
    long_blob = bytes(long_blob)

    symbol_count = sum(len(m.symbols) for m in entries)
    sym_names_blob = b"".join(
        s.encode("utf-8") + b"\x00" for m in entries for s in m.symbols
    )
    sym_data_len = 4 + 4 * symbol_count + len(sym_names_blob)

    # Layout (all offsets absolute in the output image).
    sym_header_off = len(AR_MAGIC_FAT)  # 8
    sym_data_off = sym_header_off + HEADER_SIZE
    sym_data_padded = sym_data_len + (sym_data_len & 1)
    long_header_off = sym_data_off + sym_data_padded
    long_data_off = long_header_off + HEADER_SIZE
    long_data_padded = len(long_blob) + (len(long_blob) & 1)
    first_member_off = long_data_off + long_data_padded

    member_offsets: list[int] = []
    cursor = first_member_off
    for m in entries:
        member_offsets.append(cursor)
        cursor += HEADER_SIZE + m.size + (m.size & 1)
    total_size = cursor

    if symbol_count >= 0x100000000 or any(o >= 0x100000000 for o in member_offsets):
        raise ArchiveFormat(
            "packed archive exceeds the 32-bit GNU symbol-table offset range; "
            "/SYM64/ output is not implemented in this build",
            location={"type": "writer", "max_offset": max(member_offsets or [0])},
        )

    # --- / symbol table (offsets per symbol, flattened in member order) ---
    sym_data = bytearray()
    sym_data += struct.pack(">I", symbol_count)
    for i, m in enumerate(entries):
        for _sym in m.symbols:
            sym_data += struct.pack(">I", member_offsets[i])
    sym_data += sym_names_blob
    sym_data = bytes(sym_data)
    if len(sym_data) != sym_data_len:
        raise ArchiveFormat("internal error: symbol table length mismatch")

    return ArchiveLayout(
        long_blob=long_blob,
        long_refs=long_refs,
        sym_data=sym_data,
        sym_data_len=sym_data_len,
        sym_data_padded=sym_data_padded,
        long_header_off=long_header_off,
        long_data_off=long_data_off,
        long_data_padded=long_data_padded,
        first_member_off=first_member_off,
        member_offsets=member_offsets,
        total_size=total_size,
    )


def write_archive_tables(fh: BinaryIO, layout: ArchiveLayout) -> None:
    """Write the fat magic plus the generated ``/`` and ``//`` records."""
    fh.write(AR_MAGIC_FAT)

    # --- / symbol table ---
    fh.write(_ar_header(b"/" + b" " * (NAME_FIELD - 1), layout.sym_data_len, mode=0))
    fh.write(layout.sym_data)
    if layout.sym_data_len & 1:
        fh.write(b"\n")

    # --- // long-name table ---
    fh.write(_ar_header(
        b"//" + b" " * (NAME_FIELD - 2), len(layout.long_blob), blank_numerics=True))
    fh.write(layout.long_blob)
    if len(layout.long_blob) & 1:
        fh.write(b"\n")


def write_member_record_header(fh: BinaryIO, entry: ArchiveEntry, long_ref: int) -> None:
    """Write one ordinary member's 60-byte header (name via ``/<offset>``)."""
    ref_text = f"/{long_ref}"
    name_field = ref_text.encode("ascii") + b" " * (NAME_FIELD - len(ref_text))
    fh.write(
        _ar_header(
            name_field,
            entry.size,
            mtime=entry.mtime,
            uid=entry.uid,
            gid=entry.gid,
            mode=entry.mode if entry.mode else 0o644,
        )
    )


def write_streaming_archive(
    fh: BinaryIO,
    entries: Sequence[ArchiveEntry],
    copy_payload: Callable[[int, ArchiveEntry, BinaryIO], int],
) -> int:
    """Serialize ``entries`` to ``fh`` without assembling the image in RAM.

    ``copy_payload(index, entry, fh)`` copies exactly ``entry.size`` payload
    bytes to ``fh`` (chunked file I/O in the caller) and returns the count.
    Odd payloads get the standard single-byte ``\\n`` alignment padding.
    Returns the expected total archive size.
    """
    layout = build_archive_layout(entries)
    write_archive_tables(fh, layout)

    for i, entry in enumerate(entries):
        write_member_record_header(fh, entry, layout.long_refs[i])
        copied = copy_payload(i, entry, fh)
        if copied != entry.size:
            raise ArchiveFormat(
                f"member {entry.name!r}: payload copy produced {copied} bytes but the "
                f"ar size field declares {entry.size}",
                location={"type": "writer", "member": entry.name,
                          "copied_bytes": copied, "declared_size": entry.size},
            )
        if entry.size & 1:
            fh.write(b"\n")

    return layout.total_size


def write_fat_archive(members: list[OutputMember]) -> bytes:
    """Serialize ``members`` as a valid GNU-format normal (fat) ar archive.

    Member order is the order of the input list (the caller passes the
    selected members in original-library order). A GNU ``/`` symbol index and
    a ``//`` long-name table are generated. This in-memory entry point is used
    by unit tests and the small-request analysis path; the HTTP large-file
    path uses :func:`write_streaming_archive` directly against a staging file.
    """
    entries = [
        ArchiveEntry(
            name=m.name,
            size=len(m.data),
            symbols=m.symbols,
            mode=m.mode,
            mtime=m.mtime,
            uid=m.uid,
            gid=m.gid,
        )
        for m in members
    ]
    out = io.BytesIO()

    def copy_payload(i: int, _entry: ArchiveEntry, fh: BinaryIO) -> int:
        data = members[i].data
        fh.write(data)
        return len(data)

    total_size = write_streaming_archive(out, entries, copy_payload)
    result = out.getvalue()
    if len(result) != total_size:
        raise ArchiveFormat(
            f"internal error: writer produced {len(result)} bytes, expected {total_size}"
        )
    return result
