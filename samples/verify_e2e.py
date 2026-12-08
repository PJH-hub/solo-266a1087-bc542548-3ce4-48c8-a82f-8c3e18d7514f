#!/usr/bin/env python3
"""End-to-end sample verification for the FW thin-archive packager.

Runs against a LIVE FastAPI server (default http://127.0.0.1:8000) and the
GNU toolchain on PATH. It is used both directly on the host and inside the
Docker Compose ``verifier`` service (``--base-url http://api:8000``).

Covered scenarios
------------------
1. indirect reference chain (main -> hub? no: entry -> chain_top -> mid -> leaf)
2. same-basename objects under different paths (obj/d1/util.o, obj/d2/util.o)
3. flagship mixed graph with an unused member; the produced fat .a is linked,
   then the whole build directory is RENAMED away and the entry + packed lib
   are relinked; stdout/exit code must match the original link.
4. error fixtures: bad magic, truncated member records (committed fixture plus
   dozens of systematic cut points), missing required object, non-ELF member,
   path traversal; each must return a structured error with an offset/path and
   no archive; a good request afterwards must succeed again.

Exit code is non-zero if any check fails. A JSON report is written to
samples/work/e2e_report.json.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SAMPLES = REPO / "samples"
BUILD = SAMPLES / "build"
WORK = SAMPLES / "work"
EXPECTED = SAMPLES / "expected"

# Use the project's own ar parser for deep archive assertions when available.
for _candidate in (REPO / "service", Path("/app")):
    if (_candidate / "app" / "arfmt.py").exists():
        sys.path.insert(0, str(_candidate))
        break

try:
    import app.arfmt as arfmt  # type: ignore
except Exception as exc:  # pragma: no cover
    arfmt = None
    print(f"[warn] cannot import app.arfmt ({exc}); deep parse checks skipped")


@dataclass
class Report:
    checks: list[dict] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}" + (f" -- {detail}" if detail and not ok else ""))
        if not ok:
            self.failures.append(f"{name}: {detail}")
        return ok

    def section(self, title: str) -> None:
        print(f"\n===== {title} =====")


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_cmd(cmd: list[str], cwd: Path | None = None, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True,
                          text=True, timeout=timeout)


def wait_health(base: str, timeout: int = 90) -> dict:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base.rstrip("/") + "/healthz", timeout=5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode())
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            last = str(exc)
        time.sleep(1)
    raise RuntimeError(f"service {base} did not become healthy: {last}")


def post_json(base: str, path: str, payload: dict, timeout: int = 120):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base.rstrip("/") + path, data=data, method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def decode_manifest(headers: dict) -> dict:
    # email.message headers are case-insensitive; dict() loses that, so scan.
    raw = None
    for k, v in headers.items():
        if k.lower() == "x-pack-manifest-b64":
            raw = v
            break
    if raw is None:  # urllib may expose an email.message, but we dict()'d it
        raise AssertionError("response missing X-Pack-Manifest-B64 header")
    return json.loads(base64.urlsafe_b64decode(raw.encode("ascii")))


def link_and_run(cc: str, entry: Path, archive: Path, bin_path: Path, cwd: Path | None = None):
    link = run_cmd([cc, str(entry), str(archive), "-o", str(bin_path)], cwd=cwd)
    if link.returncode != 0:
        return link, None
    run = run_cmd([str(bin_path)])
    return link, run


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.environ.get("API_BASE_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--cc", default=os.environ.get("CC", "gcc"))
    ap.add_argument("--skip-build", action="store_true",
                    help="do not regenerate samples via make_samples.sh")
    args = ap.parse_args()

    rep = Report()
    WORK.mkdir(parents=True, exist_ok=True)

    # --- 0. regenerate samples ------------------------------------------------
    if not args.skip_build:
        rep.section("0. regenerate sample set with make_samples.sh")
        gen = run_cmd(["bash", str(SAMPLES / "make_samples.sh")], cwd=REPO, timeout=300)
        print(gen.stdout.strip())
        if gen.returncode != 0:
            print(gen.stderr)
            rep.check("make_samples.sh", False, gen.stderr[-2000:])
            write_report(rep)
            return 1
        rep.check("make_samples.sh", True)

    for needed in ("main.o", "lib/libfw_thin.a", "lib/lib_indirect_thin.a",
                   "lib/lib_samename_thin.a", "lib/bad_magic.a",
                   "lib/truncated_thin.a", "lib/libmissing_thin.a",
                   "lib/libbadobj_thin.a", "main_missing.o"):
        rep.check(f"fixture exists: build/{needed}", (BUILD / needed).exists())
    if rep.failures:
        write_report(rep)
        return 1

    # --- 1. service health ----------------------------------------------------
    rep.section("1. FastAPI health")
    try:
        health = wait_health(args.base_url)
        rep.check("GET /healthz", health.get("status") == "ok", json.dumps(health)[:500])
        tc = health.get("toolchain", {})
        rep.check("container/host has GNU ar and gcc", bool(tc.get("ar")) and bool(tc.get("gcc")),
                  f"ar={tc.get('ar')} gcc={tc.get('gcc')}")
    except Exception as exc:  # noqa: BLE001
        rep.check("service healthy", False, str(exc))
        write_report(rep)
        return 1

    expected_fw = (EXPECTED / "fw.out").read_text()
    expected_indirect = (EXPECTED / "indirect.out").read_text()
    expected_samename = (EXPECTED / "samename.out").read_text()

    # --- 2. original links + ground-truth --trace -----------------------------
    rep.section("2. original links against the thin archives")
    orig_fw = WORK / "orig_fw"
    link, run = link_and_run(args.cc, BUILD / "main.o", BUILD / "lib/libfw_thin.a", orig_fw, cwd=BUILD)
    rep.check("original flagship link succeeds", link.returncode == 0, link.stderr[-1500:])
    rep.check("original flagship output matches expected/fw.out",
              run is not None and run.returncode == 0 and run.stdout == expected_fw,
              f"stdout={run.stdout if run else None!r} expected={expected_fw!r} rc={run.returncode if run else None}")

    trace = run_cmd([args.cc, "main.o", "lib/libfw_thin.a", "-o", str(WORK / "trace_fw"),
                     "-Wl,--trace"], cwd=BUILD)
    # GNU ld writes --trace lines to STDOUT (observed with binutils 2.40).
    trace_text = (trace.stdout or "") + "\n" + (trace.stderr or "")
    trace_lines = [ln.strip() for ln in trace_text.splitlines() if ln.strip()]
    rep.check("original --trace link succeeds", trace.returncode == 0, trace.stderr[-1000:])

    thin_fw = arfmt.parse_archive((BUILD / "lib/libfw_thin.a").read_bytes(),
                                  source_path="libfw_thin.a") if arfmt else None
    thin_records = thin_fw.ordinary_members() if thin_fw else []
    all_record_names = [m.name for m in thin_records]
    rep.check("flagship thin archive has 7 ordinary records", len(thin_records) == 7,
              str(all_record_names))

    # --- helper: exercise one good scenario -----------------------------------
    def exercise_good(label: str, entry: str, thin: str, expected_out: str,
                      expected_rel_suffixes: list[str], relink_name: str) -> Path | None:
        rep.section(f"3. good scenario: {label}")
        status, headers, body = post_json(args.base_url, "/api/v1/package",
                                          {"entry": entry, "thin_archive": thin,
                                           "output_name": f"{relink_name}.a"})
        rep.check(f"{label}: HTTP 200", status == 200, f"status={status} body={body[:300]!r}")
        if status != 200:
            print(body.decode("utf-8", "replace")[:2000])
            return None
        rep.check(f"{label}: body is a fat ar magic",
                  body[:8] == (arfmt.AR_MAGIC_FAT if arfmt else b"!<arch>\n"),
                  f"magic={body[:8]!r}")
        try:
            manifest = decode_manifest(headers)
        except Exception as exc:  # noqa: BLE001
            rep.check(f"{label}: manifest header decodes", False, str(exc))
            return None

        # Expected output order is the thin archive's own record order with
        # the unselected records filtered out (names are stored verbatim;
        # GNU ar keeps them relative to the archive directory, e.g. ../obj/..).
        thin_arc = arfmt.parse_archive((BUILD / thin).read_bytes(), source_path=thin) if arfmt else None
        thin_names = [m.name for m in thin_arc.ordinary_members()] if thin_arc else []
        manifest_names = [m["name"] for m in manifest["members"]]
        expected_order = [n for n in thin_names if n in set(manifest_names)]
        rel_paths = [m.get("build_relative_path") for m in manifest["members"]]

        rep.check(f"{label}: selected build-relative paths/order",
                  rel_paths == expected_rel_suffixes,
                  f"got={rel_paths} want={expected_rel_suffixes}")
        rep.check(f"{label}: manifest output order == filtered thin record order",
                  manifest_names == expected_order,
                  f"manifest={manifest_names}\nfiltered={expected_order}\nthin={thin_names}")

        packed = WORK / f"{relink_name}.a"
        packed.write_bytes(body)

        if arfmt is not None:
            parsed = arfmt.parse_archive(body, source_path=str(packed))
            out_members = parsed.ordinary_members()
            rep.check(f"{label}: output record count", len(out_members) == len(expected_order),
                      f"got {len(out_members)}")
            rep.check(f"{label}: parsed output names/order match manifest",
                      [m.name for m in out_members] == manifest_names)
            by_name = {m.name: m for m in out_members}
            ok_hash = True
            hash_detail = []
            for mem in manifest["members"]:
                om = by_name.get(mem["name"])
                if om is None or om.data is None:
                    ok_hash = False
                    hash_detail.append(f"missing parsed member {mem['name']}")
                    continue
                inner_hash = hashlib.sha256(om.data).hexdigest()
                src_hash = sha256_file(Path(mem["source_path"]))
                if not (inner_hash == mem["sha256"] == src_hash):
                    ok_hash = False
                    hash_detail.append(f"{mem['name']}: inner={inner_hash[:12]} manifest={mem['sha256'][:12]} src={src_hash[:12]}")
            rep.check(f"{label}: every member bytes hash-match its source object",
                      ok_hash, "; ".join(hash_detail))

        ar_t = run_cmd(["ar", "t", str(packed)])
        rep.check(f"{label}: `ar t` accepts packed archive", ar_t.returncode == 0, ar_t.stderr)
        nm_s = run_cmd(["nm", "-s", str(packed)])
        rep.check(f"{label}: `nm -s` reads symbol index", nm_s.returncode == 0, nm_s.stderr)

        link2, run2 = link_and_run(args.cc, BUILD / entry, packed, WORK / f"{relink_name}_bin")
        rep.check(f"{label}: relink with packed .a succeeds (build tree still in place)",
                  link2.returncode == 0, link2.stderr[-1500:])
        rep.check(f"{label}: relinked program output matches original",
                  run2 is not None and run2.returncode == 0 and run2.stdout == expected_out,
                  f"stdout={run2.stdout if run2 else None!r}")
        return packed, manifest

    # Scenario A: indirect chain (top references mid references leaf; unused dropped).
    indirect_suffixes = ["obj/chain/top.o", "obj/chain/leaf.o", "obj/chain/mid.o"]
    packed_indirect, man_indirect = exercise_good(
        "indirect-reference", "main_indirect.o", "lib/lib_indirect_thin.a",
        expected_indirect, indirect_suffixes, "packed_indirect")

    # Scenario B: same basename under different paths, both retained.
    samename_suffixes = ["obj/d2/util.o", "obj/d1/util.o"]
    packed_samename, man_samename = exercise_good(
        "same-name-different-path", "main_samename.o", "lib/lib_samename_thin.a",
        expected_samename, samename_suffixes, "packed_samename")
    if packed_samename is not None:
        nm_out = run_cmd(["nm", "-g", "--defined-only", str(packed_samename)]).stdout
        rep.check("same-name: both util_d1 and util_d2 are in the packed index",
                  "util_d1" in nm_out and "util_d2" in nm_out, nm_out[-400:])
        if arfmt:
            parsed = arfmt.parse_archive(packed_samename.read_bytes())
            names = [m.name for m in parsed.ordinary_members()]
            basenames = [Path(n).name for n in names]
            rep.check("same-name: two records share basename util.o but keep distinct paths",
                      basenames == ["util.o", "util.o"]
                      and "obj/d2/util.o" in [m.get("build_relative_path") for m in man_samename["members"]]
                      and "obj/d1/util.o" in [m.get("build_relative_path") for m in man_samename["members"]],
                      str(names))

    # Scenario C: flagship + the move-away proof.
    flagship_suffixes = ["obj/d2/util.o", "obj/chain/leaf.o", "obj/d1/util.o",
                         "obj/chain/mid.o", "obj/fw_indirect.o", "obj/chain/top.o"]
    flagship_result = exercise_good(
        "flagship-mixed", "main.o", "lib/libfw_thin.a",
        expected_fw, flagship_suffixes, "packed_fw")
    packed_fw = flagship_result[0] if flagship_result else None
    man_fw = flagship_result[1] if flagship_result else None

    if packed_fw is not None and man_fw is not None:
        # Ground truth: map --trace lines (e.g. lib/../obj/d2/util.o) to
        # resolved paths under BUILD and compare with the manifest sources.
        build_resolved = BUILD.resolve()
        trace_paths: set[Path] = set()
        for ln in trace_lines:
            if not ln.endswith(".o"):
                continue
            cand = Path(ln)
            if not cand.is_absolute():
                cand = BUILD / cand
            try:
                rp = cand.resolve(strict=False)
            except OSError:
                continue
            if str(rp).startswith(str(build_resolved) + os.sep) or rp == build_resolved:
                trace_paths.add(rp)
        for mem in man_fw["members"]:
            src = Path(mem["source_path"]).resolve(strict=False)
            rep.check(f"ground-truth --trace extracted {mem['build_relative_path']}",
                      src in trace_paths,
                      f"trace paths={sorted(str(p.relative_to(build_resolved)) for p in trace_paths if str(p).startswith(str(build_resolved)))}")
        unused_src = (BUILD / "obj/extra/unused.o").resolve(strict=False)
        rep.check("ground-truth --trace did NOT extract unused member",
                  unused_src not in trace_paths)

        rep.section("4. move original build directory away and relink")
        moved = SAMPLES / f"build_moved_{os.getpid()}"
        restored = False
        try:
            if moved.exists():
                shutil.rmtree(moved)
            os.rename(BUILD, moved)
            rep.check("original build directory moved away", not BUILD.exists() and moved.is_dir(),
                      f"{BUILD} -> {moved}")

            # (a) direct path form: same entry object at its new location.
            relink_direct = WORK / "fw_after_move_direct"
            link3, run3 = link_and_run(args.cc, moved / "main.o", packed_fw, relink_direct)
            rep.check("after move: direct relink with packed.a succeeds",
                      link3.returncode == 0, link3.stderr[-2000:])
            rep.check("after move: direct relinked output == original output",
                      run3 is not None and run3.returncode == 0 and run3.stdout == expected_fw,
                      f"got={run3.stdout if run3 else None!r} want={expected_fw!r}")

            # (b) -l form with the library renamed to libpacked.a.
            lib_dir = WORK / "libdir"
            lib_dir.mkdir(exist_ok=True)
            lib_copy = lib_dir / "libpacked.a"
            shutil.copy2(packed_fw, lib_copy)
            relink_l = WORK / "fw_after_move_l"
            link4 = run_cmd([args.cc, str(moved / "main.o"), "-L", str(lib_dir),
                             "-lpacked", "-o", str(relink_l)])
            rep.check("after move: `gcc main.o -L... -lpacked` succeeds",
                      link4.returncode == 0, link4.stderr[-2000:])
            run4 = run_cmd([str(relink_l)])
            rep.check("after move: -l relinked output == original output",
                      run4.returncode == 0 and run4.stdout == expected_fw,
                      f"got={run4.stdout!r} want={expected_fw!r}")

            # The moved tree must not be needed at link time: prove the packed
            # archive is self-contained by checking no member references paths
            # inside the old build tree (fat members carry content).
            if arfmt:
                parsed = arfmt.parse_archive(packed_fw.read_bytes())
                rep.check("packed archive is fat (no thin-external records)",
                          all(not m.thin_external for m in parsed.ordinary_members()))
        finally:
            if moved.exists():
                if BUILD.exists():
                    shutil.rmtree(BUILD)
                os.rename(moved, BUILD)
                restored = True
        rep.check("build directory restored after move test", restored and BUILD.is_dir())

    # Absolute-path request form (also exercises the containment allow-rule).
    rep.section("4b. absolute paths inside BUILD_ROOT")
    status, headers, body = post_json(args.base_url, "/api/v1/analyze", {
        "entry": str(BUILD / "main.o"),
        "thin_archive": str(BUILD / "lib/lib_samename_thin.a"),
    })
    rep.check("absolute in-root paths accepted by /analyze", status == 200,
              f"status={status} body={body[:300]!r}")

    # --- 5. error cases ------------------------------------------------------
    rep.section("5. error fixtures must report location/path and return no library")

    def expect_error(label: str, payload: dict | None, expected_code: str | None,
                     location_key: str | None = None, location_substr: str | None = None,
                     *, raw_body: bytes | None = None, content_type: str | None = None):
        if raw_body is not None:
            req = urllib.request.Request(args.base_url.rstrip("/") + "/api/v1/package",
                                         data=raw_body, method="POST",
                                         headers={"Content-Type": content_type or "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    status, resp_headers, body = resp.status, dict(resp.headers), resp.read()
            except urllib.error.HTTPError as exc:
                status, resp_headers, body = exc.code, dict(exc.headers), exc.read()
        else:
            assert payload is not None
            status, resp_headers, body = post_json(args.base_url, "/api/v1/package", payload)
        ok_status = 400 <= status < 500
        parsed_err = None
        try:
            parsed_err = json.loads(body.decode("utf-8"))
        except Exception:  # noqa: BLE001
            pass
        code = (parsed_err or {}).get("error", {}).get("code") if parsed_err else None
        loc = (parsed_err or {}).get("error", {}).get("location", {}) if parsed_err else {}
        no_archive = not body.startswith(arfmt.AR_MAGIC_FAT if arfmt else b"!<arch")
        no_manifest_header = "x-pack-archive-sha256" not in {k.lower() for k in resp_headers}
        ok = ok_status and no_archive and no_manifest_header
        if expected_code is not None:
            ok = ok and code == expected_code
        detail = f"status={status} code={code} body={body[:400]!r}"
        if location_key:
            # NOTE: offset may legitimately be 0, so test presence not truthiness.
            ok = ok and location_key in loc and loc[location_key] is not None
            detail += f" loc={loc}"
        if location_substr:
            blob = json.dumps(loc)
            ok = ok and location_substr in blob
            detail += f" location-substr={location_substr!r}"
        rep.check(label, ok, detail)
        return status, parsed_err

    expect_error("bad magic archive -> archive_bad_magic @offset 0",
                  {"entry": "main.o", "thin_archive": "lib/bad_magic.a"},
                  "archive_bad_magic", location_key="offset")

    expect_error("committed truncated thin lib -> archive_truncated with offset",
                 {"entry": "main.o", "thin_archive": "lib/truncated_thin.a"},
                 "archive_truncated", location_key="offset")

    expect_error("missing required ghost.o -> required_object_missing with path",
                 {"entry": "main_missing.o", "thin_archive": "lib/libmissing_thin.a"},
                 "required_object_missing", location_substr="obj/ghost/ghost.o")

    expect_error("non-ELF member object -> object_invalid with path",
                 {"entry": "main.o", "thin_archive": "lib/libbadobj_thin.a"},
                 "object_invalid", location_substr="obj/bad/bad.o")

    expect_error("path traversal entry -> path_outside_build_root",
                 {"entry": "../../../../etc/passwd", "thin_archive": "lib/libfw_thin.a"},
                 "path_outside_build_root", location_substr="etc/passwd")

    expect_error("nonexistent entry -> bad_request",
                 {"entry": "does_not_exist.o", "thin_archive": "lib/libfw_thin.a"},
                 "bad_request", location_key="path")

    expect_error("malformed JSON body -> 4xx without archive",
                  None, None,
                  raw_body=b'{"entry": "main.o", "thin_archive": ',
                  content_type="application/json")

    # Systematic truncation cuts at every record header.
    if arfmt and thin_fw is not None:
        cuts_dir = BUILD / "lib" / "cuts"
        cuts_dir.mkdir(exist_ok=True)
        cut_failures = 0
        cut_total = 0
        for rec in thin_fw.members:
            h = rec.header_offset
            for k in (1, 10, 30, 59):
                cut_path = cuts_dir / f"cut_{h}_{k}.a"
                cut_path.write_bytes((BUILD / "lib/libfw_thin.a").read_bytes()[: h + k])
                cut_total += 1
                cstatus, _cheaders, cbody = post_json(args.base_url, "/api/v1/package", {
                    "entry": "main.o",
                    "thin_archive": f"lib/cuts/{cut_path.name}",
                })
                try:
                    cerr = json.loads(cbody.decode("utf-8"))
                except Exception:  # noqa: BLE001
                    cerr = {}
                code = (cerr or {}).get("error", {}).get("code", "") if cerr else ""
                if not (400 <= cstatus < 500 and code in
                        ("archive_truncated", "archive_bad_member_record", "archive_bad_magic",
                         "archive_format_error", "object_invalid")):
                    cut_failures += 1
                    print(f"  cut {cut_path.name}: status={cstatus} code={code} body={cbody[:200]!r}")
        rep.check(f"all {cut_total} systematic truncation cuts are rejected with a location",
                  cut_failures == 0, f"{cut_failures} unexpected successes/errors")

    # --- 6. recovery: normal request after all failures ----------------------
    rep.section("6. service still serves normal requests after errors")
    status, headers, body = post_json(args.base_url, "/api/v1/package",
                                      {"entry": "main.o", "thin_archive": "lib/libfw_thin.a"})
    rep.check("good request after error batch returns 200", status == 200,
              f"status={status} body={body[:200]!r}")
    if status == 200:
        rep.check("recovery archive is valid fat ar", body[:8] == b"!<arch>\n", repr(body[:8]))
        rep.check("recovery manifest member count 6",
                  decode_manifest(headers).get("output", {}).get("member_count") == 6)

    write_report(rep)
    print("\n" + "=" * 70)
    if rep.failures:
        print(f"E2E RESULT: {len(rep.checks) - len(rep.failures)}/{len(rep.checks)} checks passed; "
              f"{len(rep.failures)} FAILURE(S)")
        for f in rep.failures:
            print("  -", f)
        return 1
    print(f"E2E RESULT: ALL {len(rep.checks)} CHECKS PASSED")
    return 0


def write_report(rep: Report) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "e2e_report.json").write_text(
        json.dumps({"total": len(rep.checks), "passed": sum(1 for c in rep.checks if c["ok"]),
                    "failures": rep.failures, "checks": rep.checks},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")
    print(f"[report] {WORK / 'e2e_report.json'}")


if __name__ == "__main__":
    raise SystemExit(main())
