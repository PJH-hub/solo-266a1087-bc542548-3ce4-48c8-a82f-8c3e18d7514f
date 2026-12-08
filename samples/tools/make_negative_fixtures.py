#!/usr/bin/env python3
"""Build the negative/truncated thin-archive fixtures for the sample set.

These fixtures are crafted at the byte level so that the failure modes are
deterministic (a wrong magic, a member header cut in half, a thin record
pointing at a non-ELF file). The helper only uses the Python standard library
and is safe to run with ``python3 -I``.

Usage: python3 make_negative_fixtures.py --build-root samples/build
"""

from __future__ import annotations

import argparse
from pathlib import Path

AR_MAGIC_FAT = b"!<arch>\n"
AR_MAGIC_THIN = b"!<thin>\n"
END = b"`\n"


def ar_header(name_field: bytes, size: int, mode: str = "644") -> bytes:
    """Build one 60-byte GNU ar member header (left-justified fields)."""

    def field(value: bytes, width: int) -> bytes:
        assert len(value) <= width, (value, width)
        return value + b" " * (width - len(value))

    return (
        field(name_field, 16)
        + field(b"0", 12)  # mtime
        + field(b"0", 6)  # uid
        + field(b"0", 6)  # gid
        + field(mode.encode(), 8)  # octal mode
        + field(str(size).encode(), 10)
        + END
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-root", required=True, type=Path)
    args = ap.parse_args()
    build: Path = args.build_root.resolve()
    lib = build / "lib"
    bad_dir = build / "obj" / "bad"
    lib.mkdir(parents=True, exist_ok=True)
    bad_dir.mkdir(parents=True, exist_ok=True)

    # 1) Bad archive magic -------------------------------------------------
    (lib / "bad_magic.a").write_bytes(
        b"BADMAGIC!! this is not an ar archive at all\n" + b"\x00" * 16
    )

    # 2) Truncated thin library: two ordinary thin records; the second
    #    60-byte header is only 30 bytes long when the file ends.
    name0 = b"alpha.o/"  # inline GNU short name, 9 bytes
    rec0 = ar_header(name0 + b" " * (16 - len(name0)), size=4)
    rec1_header_prefix = ar_header(b"beta.o/" + b" " * (16 - 7), size=8)[:30]
    truncated = AR_MAGIC_THIN + rec0 + rec1_header_prefix
    (lib / "truncated_thin.a").write_bytes(truncated)

    # 3) A thin record whose backing object is plain text (bad ELF magic).
    bad_object = b"this file is intentionally NOT an ELF C object\n"
    (bad_dir / "bad.o").write_bytes(bad_object)
    bad_name = b"obj/bad/bad.o/"  # 14 chars, fits the 16-byte name field
    bad_record = ar_header(bad_name + b" " * (16 - len(bad_name)), size=len(bad_object))
    (lib / "libbadobj_thin.a").write_bytes(AR_MAGIC_THIN + bad_record)

    print("negative fixtures written under", lib)
    for p in sorted(lib.glob("*.a")):
        print(f"  {p.relative_to(build)}: {p.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
