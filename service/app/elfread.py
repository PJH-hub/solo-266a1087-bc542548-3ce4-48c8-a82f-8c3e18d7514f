"""Minimal, dependency-free ELF reader for relocatable object files.

Only the information needed for static-archive member selection is extracted:

* ELF magic / class / endianness / ``e_type`` (must be ``ET_REL``);
* the set of global/weak **defined** symbol names (what a member provides);
* the set of global/weak **undefined** symbol names (what it needs).

The parser is architecture-agnostic (32/64-bit, little/big endian) so the same
service can package firmware objects for e.g. ARM/RISC-V as long as the final
link is done with a matching toolchain.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ObjectInvalid

ELF_MAGIC = b"\x7fELF"
ET_REL = 1
SHN_UNDEF = 0
SHN_COMMON = 0xFFF2
SHT_SYMTAB = 2
STB_LOCAL = 0
STB_GLOBAL = 1
STB_WEAK = 2
STT_SECTION = 3
STT_FILE = 4


@dataclass
class ElfInfo:
    path: str
    elf_class: int  # 1 = ELF32, 2 = ELF64
    endian: str  # '<' or '>'
    e_type: int
    e_machine: int
    defined_globals: list[str] = field(default_factory=list)
    undefined_globals: list[str] = field(default_factory=list)
    has_llvm_bitcode_section: bool = False

    @property
    def is_relocatable(self) -> bool:
        return self.e_type == ET_REL


def _cstring(buf: bytes, offset: int) -> str:
    end = buf.find(b"\x00", offset)
    if end == -1:
        end = len(buf)
    return buf[offset:end].decode("utf-8", errors="replace")


def parse_elf_bytes(data: bytes, path: str = "<bytes>") -> ElfInfo:
    """Parse an ELF object from bytes.

    Raises :class:`ObjectInvalid` (with a path/offset location) for anything
    that is not a well-formed relocatable ELF object.
    """
    loc = {"type": "path", "path": path}
    if len(data) < 16 or data[:4] != ELF_MAGIC:
        raise ObjectInvalid(
            f"not an ELF object: bad ELF magic {data[:4]!r} at offset 0",
            location={**loc, "offset": 0, "actual_magic_hex": data[:8].hex()},
        )
    elf_class = data[4]
    if elf_class not in (1, 2):
        raise ObjectInvalid(
            f"unsupported ELF class byte {elf_class}",
            location={**loc, "offset": 4},
        )
    data_enc = data[5]
    if data_enc == 1:
        endian = "<"
    elif data_enc == 2:
        endian = ">"
    else:
        raise ObjectInvalid(
            f"unsupported ELF endianness byte {data_enc}",
            location={**loc, "offset": 5},
        )
    if data[6] != 1:  # EV_CURRENT
        raise ObjectInvalid(f"unsupported ELF version {data[6]}", location={**loc, "offset": 6})

    try:
        if elf_class == 2:  # ELF64 header
            (e_type, e_machine) = struct.unpack_from(endian + "HH", data, 16)
            (e_shoff,) = struct.unpack_from(endian + "Q", data, 40)
            (e_shentsize, e_shnum, e_shstrndx) = struct.unpack_from(endian + "HHH", data, 58)
            sym_size_expected = 24
        else:  # ELF32 header
            (e_type, e_machine) = struct.unpack_from(endian + "HH", data, 16)
            (e_shoff,) = struct.unpack_from(endian + "I", data, 32)
            (e_shentsize, e_shnum, e_shstrndx) = struct.unpack_from(endian + "HHH", data, 46)
            sym_size_expected = 16
    except struct.error as exc:
        raise ObjectInvalid(f"truncated ELF header: {exc}", location=loc) from exc

    return _parse_elf_structure(
        data, path, loc, elf_class, endian, e_type, e_machine,
        e_shoff, e_shentsize, e_shnum, e_shstrndx, sym_size_expected,
    )


def _parse_elf_structure(
    data: bytes,
    path: str,
    loc: dict[str, Any],
    elf_class: int,
    endian: str,
    e_type: int,
    e_machine: int,
    e_shoff: int,
    e_shentsize: int,
    e_shnum: int,
    e_shstrndx: int,
    sym_size_expected: int,
) -> ElfInfo:
    """Shared section/symbol walk over an in-memory ELF image."""
    if e_type != ET_REL:
        raise ObjectInvalid(
            f"not a relocatable C object: e_type={e_type} (expected ET_REL=1; "
            "shared objects/executables/archives are not accepted as members)",
            location={**loc, "offset": 16, "e_type": e_type},
        )

    if e_shoff == 0 or e_shnum == 0:
        # No section table: nothing to link through symbolically; accept but
        # report empty symbol sets (such objects cannot satisfy references).
        return ElfInfo(path, elf_class, endian, e_type, e_machine)

    if e_shentsize < (64 if elf_class == 2 else 40):
        raise ObjectInvalid(
            f"invalid section header entry size {e_shentsize}", location=loc
        )

    def sh_fields(index: int) -> dict[str, int]:
        off = e_shoff + index * e_shentsize
        if off + e_shentsize > len(data):
            raise ObjectInvalid(
                f"section header {index} truncated at offset {off}",
                location={**loc, "offset": off, "section_index": index},
            )
        if elf_class == 2:
            name, stype, flags, addr, offset, size, link, info, align, entsize = (
                struct.unpack_from(endian + "IIQQQQIIQQ", data, off)
            )
        else:
            name, stype, flags, addr, offset, size, link, info, align, entsize = (
                struct.unpack_from(endian + "IIIIIIIIII", data, off)
            )
        return {
            "name": name,
            "type": stype,
            "offset": offset,
            "size": size,
            "link": link,
            "entsize": entsize,
        }

    sections = [sh_fields(i) for i in range(e_shnum)]
    return _collect_symbols(
        data, path, loc, elf_class, endian, sections, e_shstrndx, sym_size_expected,
        ElfInfo(path, elf_class, endian, e_type, e_machine),
    )


def _collect_symbols(
    data: bytes,
    path: str,
    loc: dict[str, Any],
    elf_class: int,
    endian: str,
    sections: list[dict[str, int]],
    e_shstrndx: int,
    sym_size_expected: int,
    info: ElfInfo,
) -> ElfInfo:
    """Fill ``info`` with global/weak defined and undefined symbol names."""
    # Section-name string table (for the .llvmbc check).
    shstr = b""
    has_bitcode = False
    if e_shstrndx < len(sections):
        shstr_hdr = sections[e_shstrndx]
        shstr = data[shstr_hdr["offset"] : shstr_hdr["offset"] + shstr_hdr["size"]]
        for sec in sections:
            if sec["name"] < len(shstr):
                sec_name = _cstring(shstr, sec["name"])
                if sec_name in (".llvmbc", ".llvm_bc") or sec_name.startswith(".llvmbc"):
                    has_bitcode = True

    defined: list[str] = []
    undefined: list[str] = []
    seen_def: set[str] = set()
    seen_undef: set[str] = set()

    for sec in sections:
        if sec["type"] != SHT_SYMTAB:
            continue
        link_idx = sec["link"]
        if link_idx >= len(sections):
            raise ObjectInvalid(
                f"symbol table section links to missing strtab index {link_idx}",
                location=loc,
            )
        strtab = sections[link_idx]
        strbuf = data[strtab["offset"] : strtab["offset"] + strtab["size"]]
        entsize = sec["entsize"] or sym_size_expected
        count = sec["size"] // entsize
        base = sec["offset"]
        for i in range(count):
            so = base + i * entsize
            if so + sym_size_expected > len(data):
                raise ObjectInvalid(
                    f"symbol table entry {i} truncated at offset {so}",
                    location={**loc, "offset": so, "symbol_index": i},
                )
            try:
                if elf_class == 2:
                    st_name, st_info, _st_other, st_shndx = struct.unpack_from(
                        endian + "IBBH", data, so
                    )
                else:
                    st_name, _st_value, _st_size, st_info, _st_other, st_shndx = (
                        struct.unpack_from(endian + "IIIBBH", data, so)
                    )
            except struct.error as exc:
                raise ObjectInvalid(f"malformed symbol entry {i}: {exc}", location=loc) from exc

            if st_name == 0 or st_name >= len(strbuf):
                continue
            name = _cstring(strbuf, st_name)
            if not name:
                continue
            bind = st_info >> 4
            st_type = st_info & 0x0F
            if bind not in (STB_GLOBAL, STB_WEAK):
                continue  # file-local symbols cannot satisfy cross-object refs
            if st_type in (STT_SECTION, STT_FILE):
                continue
            if st_shndx == SHN_UNDEF:
                if name not in seen_undef:
                    seen_undef.add(name)
                    undefined.append(name)
            else:  # defined section or SHN_COMMON tentative definition
                if name not in seen_def:
                    seen_def.add(name)
                    defined.append(name)

    info.defined_globals = defined
    info.undefined_globals = undefined
    info.has_llvm_bitcode_section = has_bitcode
    return info


def parse_elf_stream(f: Any, path: str) -> ElfInfo:
    """Parse an ELF object from a seekable binary file with bounded reads.

    Only the ELF header, section-header table, section-name string table and
    ``SHT_SYMTAB``/its string table are read; large data sections (e.g.
    multi-MiB calibration blobs embedded in ``.o`` files) are never pulled into
    memory. This keeps the packaging worker's address space flat regardless of
    member size.
    """
    loc = {"type": "path", "path": path}

    def read_at(offset: int, size: int) -> bytes:
        f.seek(offset)
        chunk = f.read(size)
        if len(chunk) != size:
            raise ObjectInvalid(
                f"short read at offset {offset}: wanted {size} bytes, got {len(chunk)}",
                location={**loc, "offset": offset, "wanted_bytes": size,
                          "available_bytes": len(chunk)},
            )
        return chunk

    head = read_at(0, 64)
    if len(head) < 16 or head[:4] != ELF_MAGIC:
        raise ObjectInvalid(
            f"not an ELF object: bad ELF magic {head[:4]!r} at offset 0",
            location={**loc, "offset": 0, "actual_magic_hex": head[:8].hex()},
        )
    elf_class = head[4]
    if elf_class not in (1, 2):
        raise ObjectInvalid(f"unsupported ELF class byte {elf_class}",
                            location={**loc, "offset": 4})
    data_enc = head[5]
    endian = "<" if data_enc == 1 else ">" if data_enc == 2 else None
    if endian is None:
        raise ObjectInvalid(f"unsupported ELF endianness byte {data_enc}",
                            location={**loc, "offset": 5})
    if head[6] != 1:
        raise ObjectInvalid(f"unsupported ELF version {head[6]}",
                            location={**loc, "offset": 6})

    try:
        if elf_class == 2:
            (e_type, e_machine) = struct.unpack_from(endian + "HH", head, 16)
            (e_shoff,) = struct.unpack_from(endian + "Q", head, 40)
            (e_shentsize, e_shnum, e_shstrndx) = struct.unpack_from(endian + "HHH", head, 58)
            sym_size_expected = 24
            min_entsize = 64
        else:
            (e_type, e_machine) = struct.unpack_from(endian + "HH", head, 16)
            (e_shoff,) = struct.unpack_from(endian + "I", head, 32)
            (e_shentsize, e_shnum, e_shstrndx) = struct.unpack_from(endian + "HHH", head, 46)
            sym_size_expected = 16
            min_entsize = 40
    except struct.error as exc:
        raise ObjectInvalid(f"truncated ELF header: {exc}", location=loc) from exc

    if e_type != ET_REL:
        raise ObjectInvalid(
            f"not a relocatable C object: e_type={e_type} (expected ET_REL=1; "
            "shared objects/executables/archives are not accepted as members)",
            location={**loc, "offset": 16, "e_type": e_type},
        )

    info = ElfInfo(path, elf_class, endian, e_type, e_machine)
    if e_shoff == 0 or e_shnum == 0:
        return info
    if e_shentsize < min_entsize:
        raise ObjectInvalid(f"invalid section header entry size {e_shentsize}", location=loc)

    sh_table = read_at(e_shoff, e_shentsize * e_shnum)
    sections: list[dict[str, int]] = []
    for i in range(e_shnum):
        off = i * e_shentsize
        if elf_class == 2:
            name, stype, _flags, _addr, offset, size, link, _info, _align, entsize = (
                struct.unpack_from(endian + "IIQQQQIIQQ", sh_table, off)
            )
        else:
            name, stype, _flags, _addr, offset, size, link, _info, _align, entsize = (
                struct.unpack_from(endian + "IIIIIIIIII", sh_table, off)
            )
        sections.append({"name": name, "type": stype, "offset": offset,
                         "size": size, "link": link, "entsize": entsize})

    # Section-name string table.
    shstr = b""
    has_bitcode = False
    if e_shstrndx < len(sections):
        sh = sections[e_shstrndx]
        shstr = read_at(sh["offset"], sh["size"]) if sh["size"] else b""
        for sec in sections:
            if sec["name"] < len(shstr):
                sec_name = _cstring(shstr, sec["name"])
                if sec_name in (".llvmbc", ".llvm_bc") or sec_name.startswith(".llvmbc"):
                    has_bitcode = True
    info.has_llvm_bitcode_section = has_bitcode

    defined: list[str] = []
    undefined: list[str] = []
    seen_def: set[str] = set()
    seen_undef: set[str] = set()

    for sec in sections:
        if sec["type"] != SHT_SYMTAB:
            continue
        link_idx = sec["link"]
        if link_idx >= len(sections):
            raise ObjectInvalid(
                f"symbol table section links to missing strtab index {link_idx}", location=loc)
        strtab = sections[link_idx]
        strbuf = read_at(strtab["offset"], strtab["size"]) if strtab["size"] else b""
        symbuf = read_at(sec["offset"], sec["size"]) if sec["size"] else b""
        entsize = sec["entsize"] or sym_size_expected
        count = sec["size"] // entsize
        for i in range(count):
            so = i * entsize
            if so + sym_size_expected > len(symbuf):
                raise ObjectInvalid(
                    f"symbol table entry {i} truncated at offset {sec['offset'] + so}",
                    location={**loc, "offset": sec["offset"] + so, "symbol_index": i},
                )
            try:
                if elf_class == 2:
                    st_name, st_info, _st_other, st_shndx = struct.unpack_from(
                        endian + "IBBH", symbuf, so)
                else:
                    st_name, _st_value, _st_size, st_info, _st_other, st_shndx = (
                        struct.unpack_from(endian + "IIIBBH", symbuf, so))
            except struct.error as exc:
                raise ObjectInvalid(f"malformed symbol entry {i}: {exc}", location=loc) from exc
            if st_name == 0 or st_name >= len(strbuf):
                continue
            name = _cstring(strbuf, st_name)
            if not name:
                continue
            bind = st_info >> 4
            st_type = st_info & 0x0F
            if bind not in (STB_GLOBAL, STB_WEAK):
                continue
            if st_type in (STT_SECTION, STT_FILE):
                continue
            if st_shndx == SHN_UNDEF:
                if name not in seen_undef:
                    seen_undef.add(name)
                    undefined.append(name)
            elif name not in seen_def:
                seen_def.add(name)
                defined.append(name)

    info.defined_globals = defined
    info.undefined_globals = undefined
    return info


def parse_elf_file(path: str | Path) -> ElfInfo:
    p = Path(path)
    try:
        with p.open("rb") as fh:
            return parse_elf_stream(fh, str(p))
    except FileNotFoundError as exc:
        raise ObjectInvalid(
            f"object file not found: {p}",
            location={"type": "path", "path": str(p)},
        ) from exc
    except OSError as exc:
        raise ObjectInvalid(f"cannot read object file {p}: {exc}",
                            location={"type": "path", "path": str(p)}) from exc
