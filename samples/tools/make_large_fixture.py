#!/usr/bin/env python3
"""Generate the ~160 MiB "calibration objects" thin-archive fixture.

The production incident this fixture reproduces:

* a GNU ``ar rcT`` thin library whose selected members are large calibration
  objects (the actually-link-used objects total about 160 MiB);
* the packaging process has a 128 MiB address-space cap (``ulimit -v`` /
  RLIMIT_AS); the old in-memory packager buffered every member plus the
  assembled archive and died with MemoryError -> HTTP 500.

Everything here is produced with the GNU toolchain (``gcc`` drives ``as`` and
``ar``). The big object payloads are embedded with GNU as ``.incbin`` so the
generated ``.o`` files are exactly the chosen size without generating hundreds
of MiB of C initializer text. Each block object still carries real ELF symbol
table entries (``calib_data_NN`` / ``calib_len_NN``) so the packager's symbol
closure selects every one of them through the hub object.

The script is stdlib-only and safe to run with ``python3 -I``::

    python3 -I samples/tools/make_large_fixture.py \
        --repo-root /workspace [--blocks 40] [--block-size-mib 4]

It writes:

    samples/large-build/
        entry_large.c / entry_large.o        # prints the hub checksum
        calib_hub.c   / calib_hub.o          # calib_run(): FNV-1a over all blocks
        blocks/payload_NN.bin                # deterministic raw payloads
        blocks/calib_block_NN.s / .o         # .incbin payload + 2 globals
        small/entry_small.c/.o               # tiny recovery scenario
        small/small_util.c/.o
        missing/calib_block_39.o             # copy used by the missing-last fixture
        lib/lib_large_thin.a                 # GOOD thin archive (hub + 40 blocks)
        lib/lib_large_tail_truncated.a       # good archive cut inside last header
        lib/lib_large_missing_last.a         # last record -> deleted backing object
        lib/lib_small_recover.a              # tiny thin lib for post-failure recovery
    samples/work-large/expected/large.out
    samples/work-large/expected/small_recover.out
    samples/work-large/fixture.json         # sizes, offsets, checksums
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_DEFAULT = Path(__file__).resolve().parents[2]

# 40 blocks * 4 MiB == 160 MiB of actually-selected object payload.
DEFAULT_BLOCKS = 40
DEFAULT_BLOCK_MIB = 4
CHUNK = 1 << 20


def log(msg: str) -> None:
    print(f"[large-fixture] {msg}", flush=True)


def run_cmd(cmd: list[str], *, cwd: Path | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise SystemExit(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{proc.stdout[-2000:]}\nstderr:\n{proc.stderr[-4000:]}"
        )
    return proc


def deterministic_payload(block_index: int, size: int) -> bytes:
    """Repeat a small block-specific pattern to exactly ``size`` bytes."""
    pattern_len = 4096
    pattern = bytearray(pattern_len)
    seed = (block_index * 0x9E3779B1) & 0xFFFFFFFF
    for i in range(pattern_len):
        pattern[i] = ((i * 31 + (i >> 3) * 17 + (seed >> (i & 23))) & 0xFF)
    # Exactly 8 bytes ("CALIB" + 3-digit index) so the slice assignment does
    # not resize the pattern.
    pattern[0:8] = f"CALIB{block_index:03d}".encode("ascii")
    assert len(pattern) == pattern_len
    repeats = (size + pattern_len - 1) // pattern_len
    payload = (bytes(pattern) * repeats)[:size]
    assert len(payload) == size
    return payload


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_fixture(repo: Path, blocks: int, block_mib: int, cc: str, ar: str) -> dict:
    build = repo / "samples" / "large-build"
    work = repo / "samples" / "work-large"
    expected = work / "expected"
    if build.exists():
        shutil.rmtree(build)
    if expected.exists():
        shutil.rmtree(expected)
    (build / "lib").mkdir(parents=True)
    (build / "blocks").mkdir()
    (build / "small").mkdir()
    (build / "missing").mkdir()
    expected.mkdir(parents=True)

    block_size = block_mib * 1024 * 1024
    t0 = time.time()
    payload_hashes: list[str] = []
    total_payload = 0

    # --- 1. payloads + assembly block objects -----------------------------
    log(f"generating {blocks} payloads x {block_mib} MiB ({blocks * block_mib} MiB total)")
    for i in range(blocks):
        payload = deterministic_payload(i, block_size)
        total_payload += len(payload)
        payload_hashes.append(hashlib.sha256(payload).hexdigest())
        pbin = build / "blocks" / f"payload_{i:02d}.bin"
        pbin.write_bytes(payload)

        asm = f"""    .section .calib_data,"a",@progbits
    .globl calib_data_{i:02d}
    .type calib_data_{i:02d},@object
calib_data_{i:02d}:
    .incbin "payload_{i:02d}.bin"
    .section .data
    .balign 8
    .globl calib_len_{i:02d}
    .type calib_len_{i:02d},@object
calib_len_{i:02d}:
    .quad {block_size}
    .section .note.GNU-stack,"",@progbits
"""
        sas = build / "blocks" / f"calib_block_{i:02d}.s"
        sas.write_text(asm, encoding="utf-8")
        # gcc drives as; cwd is the blocks dir so bare .incbin names resolve.
        run_cmd([cc, "-std=c11", "-O0", "-c", f"calib_block_{i:02d}.s",
                 "-o", f"calib_block_{i:02d}.o"], cwd=build / "blocks", timeout=300)
        if (i + 1) % 8 == 0:
            log(f"  assembled {i + 1}/{blocks} block objects")

    # --- 2. hub + entry C sources -------------------------------------------
    # The block objects export BOTH a data symbol and a length variable (the
    # latter is a real initialized ``.quad``, so it cannot seed a static
    # initializer); the hub wires the table at runtime so the link closure
    # references every ``calib_data_NN`` and ``calib_len_NN``.
    externs = "\n".join(
        f"extern unsigned char calib_data_{i:02d}[];\n"
        f"extern unsigned long calib_len_{i:02d};"
        for i in range(blocks)
    )
    table_init = "\n".join(
        f"    blocks[{i}].data = calib_data_{i:02d}; "
        f"blocks[{i}].len = calib_len_{i:02d};"
        for i in range(blocks)
    )
    hub_c = f"""/* Generated calibration hub: pulls every large block into the link and
 * computes a deterministic FNV-1a-64 checksum over all calibration bytes. */
#include <stdio.h>

{externs}

#define CALIB_BLOCK_COUNT {blocks}
struct calib_block {{ const unsigned char *data; unsigned long len; }};
static struct calib_block blocks[CALIB_BLOCK_COUNT];

int calib_run(void)
{{
{table_init}
    unsigned long long h = 1469598103934665603ULL;
    unsigned long long total = 0;
    for (unsigned b = 0; b < CALIB_BLOCK_COUNT; ++b) {{
        const unsigned char *p = blocks[b].data;
        unsigned long n = blocks[b].len;
        total += n;
        for (unsigned long j = 0; j < n; ++j) {{
            h ^= (unsigned long long)p[j];
            h *= 1099511628211ULL;
        }}
    }}
    printf("LARGE_CALIB blocks=%u bytes=%llu sha=%016llx\\n",
           (unsigned)CALIB_BLOCK_COUNT, total, h);
    return 0;
}}
"""
    write_text(build / "calib_hub.c", hub_c)
    write_text(build / "entry_large.c",
               "/* Large-fixture entry: only knows calib_run(). */\n"
               "int calib_run(void);\n"
               "int main(void) { return calib_run(); }\n")

    write_text(build / "small" / "small_util.c",
               "int small_value(void) { return 42; }\n")
    write_text(build / "small" / "entry_small.c",
               "#include <stdio.h>\n"
               "int small_value(void);\n"
               "int main(void) { printf(\"SMALL_RECOVERY result=%d\\n\", small_value()); return 0; }\n")

    log("compiling hub/entry/small objects with GNU gcc")
    run_cmd([cc, "-std=c11", "-O0", "-g", "-Wall", "-Wextra", "-c",
             "calib_hub.c", "-o", "calib_hub.o"], cwd=build)
    run_cmd([cc, "-std=c11", "-O0", "-g", "-Wall", "-Wextra", "-c",
             "entry_large.c", "-o", "entry_large.o"], cwd=build)
    run_cmd([cc, "-std=c11", "-O0", "-g", "-c", "small/small_util.c",
             "-o", "small/small_util.o"], cwd=build)
    run_cmd([cc, "-std=c11", "-O0", "-g", "-c", "small/entry_small.c",
             "-o", "small/entry_small.o"], cwd=build)

    # --- 3. GOOD thin archive: hub first, then blocks in order -------------
    good_members = ["calib_hub.o"] + [f"blocks/calib_block_{i:02d}.o" for i in range(blocks)]
    log("creating GOOD thin archive lib/lib_large_thin.a with GNU ar rcT")
    run_cmd([ar, "rcT", "lib/lib_large_thin.a", *good_members], cwd=build, timeout=300)

    # --- 4. original link + expected output (ground truth) ------------------
    log("performing ORIGINAL link against the thin archive")
    orig_bin = build / "large_orig"
    run_cmd([cc, "entry_large.o", "lib/lib_large_thin.a", "-o", str(orig_bin)],
            cwd=build, timeout=600)
    orig_run = subprocess.run([str(orig_bin)], capture_output=True, timeout=300)
    if orig_run.returncode != 0:
        raise SystemExit(f"original large program failed: {orig_run.stderr.decode(errors='replace')}")
    (expected / "large.out").write_bytes(orig_run.stdout)
    log(f"original output: {orig_run.stdout.decode().strip()}")

    # Small recovery library + original expectation.
    run_cmd([ar, "rcT", "lib/lib_small_recover.a", "small/small_util.o"], cwd=build)
    small_orig = build / "small_orig"
    run_cmd([cc, "small/entry_small.o", "lib/lib_small_recover.a", "-o", str(small_orig)],
            cwd=build)
    small_run = subprocess.run([str(small_orig)], capture_output=True, timeout=60)
    if small_run.returncode != 0:
        raise SystemExit(f"small original failed: {small_run.stderr.decode(errors='replace')}")
    (expected / "small_recover.out").write_bytes(small_run.stdout)

    # --- 5. tail-truncated fixture: cut inside the LAST ordinary header -----
    # Locate the project's arfmt: from a checkout (<repo>/service) or from
    # the Docker image (/app, where service/app is copied).
    for _cand in (repo / "service", Path("/app")):
        if (_cand / "app" / "arfmt.py").exists():
            sys.path.insert(0, str(_cand))
            break
    try:
        from app import arfmt  # type: ignore
    except Exception as exc:  # pragma: no cover
        raise SystemExit(f"cannot import project arfmt to locate last record: {exc}")

    good_arc_bytes = (build / "lib" / "lib_large_thin.a").read_bytes()
    parsed = arfmt.parse_archive(good_arc_bytes, source_path="lib_large_thin.a")
    ordinary = parsed.ordinary_members()
    if len(ordinary) != blocks + 1:
        raise SystemExit(f"expected {blocks + 1} ordinary records, got {len(ordinary)}")
    last_off = ordinary[-1].header_offset
    truncated = good_arc_bytes[: last_off + 30]
    (build / "lib" / "lib_large_tail_truncated.a").write_bytes(truncated)
    log(f"tail-truncated fixture: cut at {last_off + 30} "
        f"(last record header starts at offset {last_off}, only 30/60 bytes kept)")

    # --- 6. missing-LAST-required-object fixture ----------------------------
    # The last record points at a dedicated copy which is deleted after ar
    # writes the index; the archive's `/` table still names its symbols.
    shutil.copy2(build / f"blocks/calib_block_{blocks - 1:02d}.o",
                  build / "missing" / f"calib_block_{blocks - 1:02d}.o")
    missing_members = ["calib_hub.o"] + [
        f"blocks/calib_block_{i:02d}.o" for i in range(blocks - 1)
    ] + [f"missing/calib_block_{blocks - 1:02d}.o"]
    run_cmd([ar, "rcT", "lib/lib_large_missing_last.a", *missing_members], cwd=build)
    missing_obj = build / "missing" / f"calib_block_{blocks - 1:02d}.o"
    missing_obj.unlink()
    log(f"missing-last fixture: removed {missing_obj.relative_to(build)} "
        f"(last archive record still carries calib_data_{blocks - 1:02d} in its index)")

    # --- 7. fixture summary -------------------------------------------------
    obj_bytes = sum((build / "blocks" / f"calib_block_{i:02d}.o").stat().st_size
                    for i in range(blocks))
    thin_size = (build / "lib" / "lib_large_thin.a").stat().st_size
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "blocks": blocks,
        "block_size_bytes": block_size,
        "payload_total_bytes": total_payload,
        "block_object_total_bytes": obj_bytes,
        "used_objects_note": "hub + entry are small; the 40 block objects are the ~160 MiB used set",
        "thin_archive_bytes": thin_size,
        "thin_archive_records": len(ordinary),
        "last_record_header_offset": last_off,
        "tail_truncated_cut_bytes": last_off + 30,
        "missing_last_object": str(missing_obj.resolve()),
        "expected_large_stdout": (expected / "large.out").read_text().strip(),
        "expected_small_stdout": (expected / "small_recover.out").read_text().strip(),
        "payload_sha256": payload_hashes,
        "toolchain": {
            "cc": run_cmd([cc, "--version"]).stdout.splitlines()[0],
            "ar": run_cmd([ar, "--version"]).stdout.splitlines()[0],
        },
        "elapsed_seconds": round(time.time() - t0, 2),
    }
    (work / "fixture.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False),
                                       encoding="utf-8")
    log(f"DONE in {summary['elapsed_seconds']}s; block .o total = {obj_bytes/1024/1024:.1f} MiB; "
        f"thin lib = {thin_size/1024:.1f} KiB")
    log(f"expected large output: {summary['expected_large_stdout']}")
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo-root", type=Path, default=REPO_DEFAULT)
    ap.add_argument("--blocks", type=int, default=DEFAULT_BLOCKS)
    ap.add_argument("--block-size-mib", type=int, default=DEFAULT_BLOCK_MIB)
    ap.add_argument("--cc", default=os.environ.get("CC", "gcc"))
    ap.add_argument("--ar", dest="ar_bin", default=os.environ.get("AR", "ar"))
    args = ap.parse_args()

    for tool in (args.cc, args.ar_bin):
        if shutil.which(tool) is None and not Path(tool).is_file():
            raise SystemExit(f"required GNU tool not found on PATH: {tool}")

    summary = build_fixture(args.repo_root.resolve(), args.blocks,
                            args.block_size_mib, args.cc, args.ar_bin)
    print(json.dumps({k: v for k, v in summary.items() if k != "payload_sha256"},
                     indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
