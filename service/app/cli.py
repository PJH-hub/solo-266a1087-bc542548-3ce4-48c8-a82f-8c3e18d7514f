"""Command-line front end to the same packaging core used by the API.

Example:

    PYTHONPATH=service python3 -m app.cli \
        --build-root samples/build \
        --entry main.o \
        --thin lib/libfw_thin.a \
        --out samples/work/packed.a \
        --manifest samples/work/packed.manifest.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .errors import PackagingError
from .packager import package_to_file


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Package link-used members of a GNU thin ar archive")
    ap.add_argument("--build-root", default=__import__("os").environ.get("BUILD_ROOT", "/build"))
    ap.add_argument("--entry", required=True, help="entry .o path inside the build root")
    ap.add_argument("--thin", required=True, help="GNU thin archive path inside the build root")
    ap.add_argument("--out", required=True, help="output normal .a path")
    ap.add_argument("--manifest", help="optional JSON manifest output path")
    args = ap.parse_args(argv)

    try:
        manifest = package_to_file(args.build_root, args.entry, args.thin, args.out)
    except PackagingError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    if args.manifest:
        Path(args.manifest).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    m = manifest
    print(
        f"wrote {args.out} ({m['output']['size_bytes']} bytes, "
        f"{m['output']['member_count']} members, sha256={m['output']['sha256']})"
    )
    for mem in m["members"]:
        print(f"  [{mem['order']}] {mem['name']} <- {','.join(mem['pulled_by'])}")
    for ex in m["excluded"]:
        print(f"  - excluded {ex['name']} ({ex['reason']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
