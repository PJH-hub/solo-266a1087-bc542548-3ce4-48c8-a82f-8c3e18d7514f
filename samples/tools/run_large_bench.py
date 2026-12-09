#!/usr/bin/env python3
"""Large-fixture benchmark + end-to-end proof for the streaming packager.

This is the evidence driver for the 160 MiB-objects / 128 MiB-address-space
incident. In the default ``--spawn`` mode it:

1. (re)generates the GNU-toolchain large fixture via make_large_fixture.py;
2. starts the FIXED FastAPI/uvicorn app as a child with
   ``RLIMIT_AS = --as-limit-mb`` (default 128 MiB) and
   ``PACK_STAGE_DIR=<work>/stage``;
3. POSTs the 41-member / ~160 MiB thin library, streams the response to disk,
   times the download and independently verifies:
     - HTTP 200 + fat ar magic;
     - ``X-Pack-Archive-Sha256`` == SHA-256 of the received bytes ==
       manifest ``output.sha256``;
     - manifest order == filtered thin-record order;
     - every member's bytes hash-match its source ``.o`` (deep ar parse);
4. relinks in a CLEAN directory containing only ``entry_large.o`` and the
   downloaded library (direct path and ``-l`` form) and compares the program
   output with the original link's captured output;
5. exercises the two required failure samples against the SAME capped server:
   tail-record truncation (JSON with offset) and missing last required object
   (JSON with path), then downloads the small recovery library (200) and
   relinks it;
6. snapshots the whole input tree before/after to prove inputs are untouched;
7. samples peak staging-disk occupancy and server VmRSS/VmSize and writes
   ``work-large/bench_report.json``.

Stdlib-only for the driver itself (the spawned server needs fastapi/uvicorn,
provided via ``--deps`` / ``PYTHONPATH``).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_DEFAULT = Path(__file__).resolve().parents[2]
CHUNK = 1 << 20
http.client._MAXLINE = 8 * 1024 * 1024  # allow the base64 manifest header


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


class Report:
    def __init__(self) -> None:
        self.checks: list[Check] = []
        self.metrics: dict[str, Any] = {}

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""),
              flush=True)
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(c.ok for c in self.checks)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_tree(root: Path) -> dict[str, dict[str, Any]]:
    snap: dict[str, dict[str, Any]] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(root))
            snap[rel] = {"size": p.stat().st_size, "sha256": sha256_file(p)}
    return snap


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_health(host: str, port: int, timeout: int = 120) -> dict[str, Any]:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection(host, port, timeout=5)
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            body = resp.read()
            if resp.status == 200:
                return json.loads(body.decode())
            last = f"status {resp.status}"
        except (OSError, http.client.HTTPException) as exc:
            last = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"server did not become healthy: {last}")


class Sampler(threading.Thread):
    """Poll staging-disk occupancy and server /proc memory until stopped."""

    def __init__(self, stage_dir: Path, pid: int | None) -> None:
        super().__init__(daemon=True)
        self.stage_dir = stage_dir
        self.pid = pid
        self.stop_event = threading.Event()
        self.peak_disk_bytes = 0
        self.peak_disk_blocks_bytes = 0
        self.peak_files = 0
        self.peak_vm_rss_kb = 0
        self.peak_vm_size_kb = 0
        self.samples = 0

    def _disk(self) -> tuple[int, int, int]:
        apparent = blocks_bytes = files = 0
        try:
            for p in self.stage_dir.glob("fwpack-*.a"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                apparent += st.st_size
                blocks_bytes += st.st_blocks * 512
                files += 1
        except OSError:
            pass
        return apparent, blocks_bytes, files

    def _proc_mem(self) -> tuple[int, int] | None:
        if not self.pid:
            return None
        try:
            rss = vmsize = 0
            for line in Path(f"/proc/{self.pid}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1])
                elif line.startswith("VmSize:"):
                    vmsize = int(line.split()[1])
            return rss, vmsize
        except OSError:
            return None

    def run(self) -> None:
        while not self.stop_event.is_set():
            app, blk, nfiles = self._disk()
            self.peak_disk_bytes = max(self.peak_disk_bytes, app)
            self.peak_disk_blocks_bytes = max(self.peak_disk_blocks_bytes, blk)
            self.peak_files = max(self.peak_files, nfiles)
            mem = self._proc_mem()
            if mem:
                rss, vsize = mem
                self.peak_vm_rss_kb = max(self.peak_vm_rss_kb, rss)
                self.peak_vm_size_kb = max(self.peak_vm_size_kb, vsize)
            self.samples += 1
            self.stop_event.wait(0.05)

    def stop(self) -> None:
        self.stop_event.set()
        self.join(timeout=3)

    def proc_high_water(self) -> dict[str, int | None]:
        if not self.pid:
            return {}
        out: dict[str, int | None] = {"vm_hwm_kb": None, "vm_peak_kb": None,
                                      "as_limit_bytes": None}
        try:
            for line in Path(f"/proc/{self.pid}/status").read_text().splitlines():
                if line.startswith("VmHWM:"):
                    out["vm_hwm_kb"] = int(line.split()[1])
                elif line.startswith("VmPeak:"):
                    out["vm_peak_kb"] = int(line.split()[1])
            for line in Path(f"/proc/{self.pid}/limits").read_text().splitlines():
                if "Max address space" in line:
                    parts = line.split()
                    # e.g. "Max address space 134217728 134217728 bytes"
                    out["as_limit_bytes"] = int(parts[3])
        except OSError:
            pass
        return out


def http_post(host: str, port: int, path: str, payload: dict[str, str],
              timeout: float = 600) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request("POST", path, body=data,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(data))})
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        body = resp.read()
        return resp.status, headers, body
    finally:
        conn.close()


def http_download(host: str, port: int, path: str, payload: dict[str, str],
                  dest: Path, timeout: float = 900) -> dict[str, Any]:
    """POST and stream the response body to ``dest``; hash while writing."""
    data = json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    started = time.monotonic()
    try:
        conn.request("POST", path, body=data,
                     headers={"Content-Type": "application/json", "Content-Length": str(len(data))})
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        h = hashlib.sha256()
        nbytes = 0
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as out:
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                out.write(chunk)
                h.update(chunk)
                nbytes += len(chunk)
        elapsed = time.monotonic() - started
        return {"status": resp.status, "headers": headers, "sha256": h.hexdigest(),
                "bytes": nbytes, "seconds": elapsed}
    finally:
        conn.close()


def decode_manifest(headers: dict[str, str]) -> dict[str, Any]:
    raw = headers.get("x-pack-manifest-b64")
    if not raw:
        raise AssertionError("missing X-Pack-Manifest-B64 response header")
    return json.loads(base64.urlsafe_b64decode(raw.encode("ascii")))


def run_link(cc: str, cwd: Path, entry: Path, archive: Path, bin_path: Path,
             run: bool = True) -> tuple[subprocess.CompletedProcess, subprocess.CompletedProcess | None]:
    link = subprocess.run([cc, str(entry), str(archive), "-o", str(bin_path)],
                          cwd=str(cwd), capture_output=True, timeout=600)
    if link.returncode != 0 or not run:
        return link, None
    prog = subprocess.run([str(bin_path)], capture_output=True, timeout=300)
    return link, prog


def spawn_server(args: argparse.Namespace, repo: Path, work: Path, stage: Path,
                 build: Path) -> tuple[subprocess.Popen, Path]:
    deps = [p for p in (args.deps or []) if p]
    py_path = [str(repo / "service"), *deps]
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
        py_path.append(existing)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(py_path)
    env["BUILD_ROOT"] = str(build)
    env["PACK_STAGE_DIR"] = str(stage)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if args.malloc_arena_max:
        env["MALLOC_ARENA_MAX"] = str(args.malloc_arena_max)

    log_path = work / "server_capped.log"
    log_fh = log_path.open("wb")

    def cap_as() -> None:
        import resource
        limit = args.as_limit_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

    cmd = [sys.executable, "-m", "uvicorn", "app.main:app",
           "--host", args.host, "--port", str(args.port), "--log-level", "info"]
    proc = subprocess.Popen(cmd, cwd=str(repo), env=env, stdout=log_fh,
                           stderr=subprocess.STDOUT, preexec_fn=cap_as)
    return proc, log_path


def terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo-root", type=Path, default=REPO_DEFAULT)
    ap.add_argument("--build-root", type=Path, default=None)
    ap.add_argument("--work", type=Path, default=None)
    ap.add_argument("--base-url", default=None,
                    help="use an already-running server (e.g. http://api:8000) instead of spawning")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--as-limit-mb", type=int, default=128)
    ap.add_argument("--malloc-arena-max", default="1",
                    help="MALLOC_ARENA_MAX for the spawned server; caps glibc per-thread "
                         "64 MiB arena virtual reservations under RLIMIT_AS (empty to unset)")
    ap.add_argument("--deps", action="append", default=[],
                    help="extra PYTHONPATH dir for the spawned server (e.g. /tmp/pydeps)")
    ap.add_argument("--cc", default=os.environ.get("CC", "gcc"))
    ap.add_argument("--skip-generate", action="store_true")
    ap.add_argument("--report", type=Path, default=None)
    args = ap.parse_args()

    repo = args.repo_root.resolve()
    build = (args.build_root or (repo / "samples" / "large-build")).resolve()
    work = (args.work or (repo / "samples" / "work-large")).resolve()
    stage = work / "stage"
    integration = work / "integration"
    work.mkdir(parents=True, exist_ok=True)
    stage.mkdir(parents=True, exist_ok=True)
    expected_dir = work / "expected"
    report_path = args.report or (work / "bench_report.json")
    rep = Report()
    metrics: dict[str, Any] = {"args": {k: str(v) if isinstance(v, Path) else v
                                        for k, v in vars(args).items()}}

    # --- 0. fixture generation ---------------------------------------------
    if not args.skip_generate:
        gen = subprocess.run([sys.executable, "-I",
                              str(repo / "samples" / "tools" / "make_large_fixture.py"),
                              "--repo-root", str(repo)],
                             capture_output=True, text=True, timeout=600)
        (work / "fixture_generator.log").write_text(gen.stdout + gen.stderr, encoding="utf-8")
        rep.check("large fixture generated (GNU gcc/ar, ~160 MiB used objects)",
                  gen.returncode == 0, gen.stderr[-1500:])
        if gen.returncode != 0:
            write_report(report_path, rep, metrics)
            return 1
    fixture_meta = json.loads((work / "fixture.json").read_text(encoding="utf-8"))
    metrics["fixture"] = {k: v for k, v in fixture_meta.items() if k != "payload_sha256"}
    rep.check("fixture has 40 x 4 MiB block objects (~160 MiB) + hub",
              fixture_meta["blocks"] == 40 and fixture_meta["block_size_bytes"] == 4 * 1024 * 1024
              and abs(fixture_meta["block_object_total_bytes"] / 1024**2 - 160.0) < 1.0,
              f"block object total={fixture_meta['block_object_total_bytes']} bytes")

    # Project arfmt for independent archive parsing (checkout or Docker /app).
    for _cand in (repo / "service", Path("/app")):
        if (_cand / "app" / "arfmt.py").exists():
            sys.path.insert(0, str(_cand))
            break
    try:
        import app.arfmt as arfmt  # type: ignore
    except Exception as exc:  # pragma: no cover
        rep.check("import project arfmt for deep verification", False, str(exc))
        write_report(report_path, rep, metrics)
        return 1

    before_snapshot = snapshot_tree(build)
    metrics["input_tree_files_before"] = len(before_snapshot)

    # --- 1. start / connect server -----------------------------------------
    proc: subprocess.Popen | None = None
    log_path: Path | None = None
    sampler: Sampler | None = None
    if args.base_url:
        parts = urllib.parse.urlsplit(args.base_url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "https" else 8000)
        rep.check("using external server at " + args.base_url, True)
    else:
        host = args.host
        port = args.port or free_port()
        args.port = port  # spawn_server builds its command from args.port
        proc, log_path = spawn_server(args, repo, work, stage, build)
        sampler = Sampler(stage, proc.pid)
        sampler.start()
        metrics["spawned_server_pid"] = proc.pid
        metrics["as_limit_mb"] = args.as_limit_mb
        try:
            health = wait_health(host, port)
            rep.check("capped server became healthy", health.get("status") == "ok",
                      json.dumps(health)[:400])
            metrics["health"] = health
        except Exception as exc:  # noqa: BLE001
            rep.check("capped server became healthy", False, str(exc))
            if sampler:
                sampler.stop()
            terminate(proc)
            write_report(report_path, rep, metrics)
            return 1

    base = f"http://{host}:{port}"
    print(f"[bench] target server: {base} (RLIMIT_AS={args.as_limit_mb}MiB, stage={stage})", flush=True)

    try:
        # --- 2. the large package request -----------------------------------
        packed_path = work / "packed_large.http.a"
        t_wall = time.monotonic()
        dl = http_download(host, port, "/api/v1/package",
                           {"entry": "entry_large.o",
                            "thin_archive": "lib/lib_large_thin.a",
                            "output_name": "calib_large.a"},
                           packed_path)
        metrics["large_download"] = {k: v for k, v in dl.items() if k != "headers"}
        metrics["large_download"]["wall_seconds"] = round(time.monotonic() - t_wall, 3)
        metrics["large_download"]["mib"] = round(dl["bytes"] / 1024**2, 2)
        metrics["large_download"]["throughput_mib_s"] = round(
            dl["bytes"] / 1024**2 / max(dl["seconds"], 1e-6), 2)

        rep.check("large request HTTP 200 under 128 MiB AS cap", dl["status"] == 200,
                  f"status={dl['status']} bytes={dl['bytes']}")
        rep.check("downloaded body is a normal fat ar (magic !<arch>\\n)",
                  packed_path.read_bytes()[:8] == arfmt.AR_MAGIC_FAT,
                  repr(packed_path.read_bytes()[:8]))

        hdr_sha = dl["headers"].get("x-pack-archive-sha256")
        try:
            manifest = decode_manifest(dl["headers"])
        except Exception as exc:  # noqa: BLE001
            manifest = None
            rep.check("manifest header decodes", False, str(exc))
        if manifest is not None:
            man_sha = manifest["output"]["sha256"]
            rep.check("SHA-256 response header matches received library bytes",
                      hdr_sha == dl["sha256"], f"header={hdr_sha} body={dl['sha256']}")
            rep.check("manifest output.sha256 matches received library bytes",
                      man_sha == dl["sha256"] == hdr_sha,
                      f"manifest={man_sha} header={hdr_sha} body={dl['sha256']}")
            rep.check("manifest reports 41 members (hub + 40 blocks)",
                      manifest["output"]["member_count"] == 41
                      and len(manifest["members"]) == 41,
                      str(manifest["output"].get("member_count")))
            stage_s = dl["headers"].get("x-pack-stage-seconds")
            metrics["large_download"]["server_stage_seconds_header"] = stage_s

            # Order must equal the thin archive's ordinary record order filtered
            # to the selected names (here all 41 are selected).
            thin = arfmt.parse_archive((build / "lib" / "lib_large_thin.a").read_bytes(),
                                       source_path="lib_large_thin.a")
            thin_names = [m.name for m in thin.ordinary_members()]
            man_names = [m["name"] for m in manifest["members"]]
            rep.check("manifest order == thin record order (all 41 selected)",
                      man_names == thin_names,
                      f"manifest={man_names[:3]}... thin={thin_names[:3]}...")

            # Every member's source hash == manifest hash == bytes inside the
            # downloaded fat archive (deep parse, independent of the server).
            parsed_out = arfmt.parse_archive(packed_path.read_bytes(), source_path=packed_path)
            out_members = parsed_out.ordinary_members()
            by_name = {m.name: m for m in out_members}
            hash_ok = True
            hash_detail: list[str] = []
            for mem in manifest["members"]:
                src = Path(mem["source_path"])
                src_hash = sha256_file(src) if src.is_file() else None
                om = by_name.get(mem["name"])
                inner_hash = hashlib.sha256(om.data).hexdigest() if om is not None and om.data is not None else None
                if not (inner_hash == mem["sha256"] == src_hash):
                    hash_ok = False
                    hash_detail.append(f"{mem['name']}: inner={inner_hash} man={mem['sha256']} src={src_hash}")
            rep.check("all 41 members: archive bytes == manifest sha == source .o sha",
                      hash_ok, "; ".join(hash_detail[:5]))
            rep.check("downloaded archive has 41 parsed records and ar/nm accept it",
                      len(out_members) == 41
                      and subprocess.run(["ar", "t", str(packed_path)], capture_output=True).returncode == 0
                      and subprocess.run(["nm", "-s", str(packed_path)], capture_output=True).returncode == 0,
                      f"records={len(out_members)}")

        # Staging file should be removed by the FileResponse background task.
        deadline = time.time() + 10
        leftover = []
        while time.time() < deadline:
            leftover = list(stage.glob("fwpack-*.a"))
            if not leftover:
                break
            time.sleep(0.2)
        rep.check("staging archive removed after response (no temp leak)", not leftover,
                  f"leftover={[p.name for p in leftover]}")

        # --- 3. clean-machine relink proofs ---------------------------------
        expected_large = (expected_dir / "large.out").read_bytes()

        integ_direct = integration / "direct"
        if integ_direct.exists():
            shutil.rmtree(integ_direct)
        integ_direct.mkdir(parents=True)
        shutil.copy2(build / "entry_large.o", integ_direct / "entry_large.o")
        shutil.copy2(packed_path, integ_direct / "packed_large.a")
        link1, run1 = run_link(args.cc, integ_direct, Path("entry_large.o"),
                               Path("packed_large.a"), integ_direct / "calib_prog")
        rep.check("clean-machine direct relink (only entry.o + packed.a) succeeds",
                  link1.returncode == 0, link1.stderr.decode(errors="replace")[-1200:])
        if run1 is not None:
            rep.check("direct relinked output == original thin-link output",
                      run1.returncode == 0 and run1.stdout == expected_large,
                      f"got={run1.stdout[:200]!r} want={expected_large[:200]!r} stderr={run1.stderr[:300]!r}")
            metrics["relink_direct"] = {"link_rc": link1.returncode, "run_rc": run1.returncode,
                                        "stdout": run1.stdout.decode(errors="replace").strip(),
                                        "stderr_tail": link1.stderr.decode(errors="replace")[-500:]}

        integ_l = integration / "dashl"
        if integ_l.exists():
            shutil.rmtree(integ_l)
        (integ_l / "libdir").mkdir(parents=True)
        shutil.copy2(build / "entry_large.o", integ_l / "entry_large.o")
        shutil.copy2(packed_path, integ_l / "libdir" / "libcalib.a")
        link2 = subprocess.run([args.cc, "entry_large.o", "-L", "libdir", "-lcalib",
                                "-o", "calib_prog_l"], cwd=str(integ_l),
                               capture_output=True, timeout=600)
        run2 = subprocess.run([str(integ_l / "calib_prog_l")], capture_output=True, timeout=300)
        rep.check("clean-machine `gcc entry.o -Llibdir -lcalib` relink succeeds",
                  link2.returncode == 0, link2.stderr.decode(errors="replace")[-1200:])
        rep.check("-l relinked output == original output",
                  run2.returncode == 0 and run2.stdout == expected_large,
                  f"got={run2.stdout[:200]!r}")
        metrics["relink_dashl"] = {"link_rc": link2.returncode, "run_rc": run2.returncode,
                                   "stdout": run2.stdout.decode(errors="replace").strip()}

        # --- 4. failure samples against the SAME capped server --------------
        # (a) tail record truncated -> JSON with the offending offset.
        st1, h1, b1 = http_post(host, port, "/api/v1/package",
                                {"entry": "entry_large.o",
                                 "thin_archive": "lib/lib_large_tail_truncated.a"})
        err1 = json.loads(b1.decode("utf-8", "replace"))
        loc1 = err1.get("error", {}).get("location", {})
        expected_off = fixture_meta["last_record_header_offset"]
        rep.check("tail-truncated last record -> 422 archive_truncated JSON",
                  400 <= st1 < 500 and err1.get("error", {}).get("code") == "archive_truncated",
                  f"status={st1} body={b1[:300]!r}")
        rep.check("tail-truncation error carries record offset "
                  f"{expected_off} and no archive/hash header",
                  loc1.get("offset") == expected_off
                  and "x-pack-archive-sha256" not in {k.lower() for k in h1}
                  and not b1.startswith(arfmt.AR_MAGIC_FAT),
                  f"loc={loc1}")
        metrics["failure_tail_truncated"] = {"status": st1, "error": err1}

        # (b) last required object missing -> JSON with its path.
        st2, h2, b2 = http_post(host, port, "/api/v1/package",
                                {"entry": "entry_large.o",
                                 "thin_archive": "lib/lib_large_missing_last.a"})
        err2 = json.loads(b2.decode("utf-8", "replace"))
        loc2 = err2.get("error", {}).get("location", {})
        missing_path = fixture_meta["missing_last_object"]
        rep.check("missing last required object -> 422 required_object_missing JSON",
                  400 <= st2 < 500 and err2.get("error", {}).get("code") == "required_object_missing",
                  f"status={st2} body={b2[:300]!r}")
        rep.check("missing-object error carries the backing path "
                  f".../missing/calib_block_39.o and archive offset",
                  loc2.get("path") == missing_path and "calib_block_39.o" in str(loc2.get("path"))
                  and loc2.get("archive_offset") is not None
                  and "x-pack-archive-sha256" not in {k.lower() for k in h2}
                  and not b2.startswith(arfmt.AR_MAGIC_FAT),
                  f"loc={loc2}")
        metrics["failure_missing_last"] = {"status": st2, "error": err2}

        # --- 5. small library still downloads after the failures ------------
        small_path = work / "packed_small_recover.a"
        dl_s = http_download(host, port, "/api/v1/package",
                            {"entry": "small/entry_small.o",
                             "thin_archive": "lib/lib_small_recover.a",
                             "output_name": "small_recover.a"},
                            small_path)
        rep.check("small recovery library downloads 200 after error batch",
                  dl_s["status"] == 200 and small_path.read_bytes()[:8] == arfmt.AR_MAGIC_FAT,
                  f"status={dl_s['status']} bytes={dl_s['bytes']}")
        try:
            man_s = decode_manifest(dl_s["headers"])
            rep.check("small recovery manifest sha matches body and 1 member",
                      man_s["output"]["sha256"] == dl_s["sha256"]
                      and man_s["output"]["member_count"] == 1,
                      f"man={man_s['output']} body={dl_s['sha256']}")
        except Exception as exc:  # noqa: BLE001
            rep.check("small recovery manifest", False, str(exc))

        integ_s = integration / "small"
        if integ_s.exists():
            shutil.rmtree(integ_s)
        integ_s.mkdir(parents=True)
        shutil.copy2(build / "small" / "entry_small.o", integ_s / "entry_small.o")
        shutil.copy2(small_path, integ_s / "packed_small.a")
        link_s, run_s = run_link(args.cc, integ_s, Path("entry_small.o"),
                                 Path("packed_small.a"), integ_s / "small_prog")
        expected_small = expected_dir / "small_recover.out"
        exp_small_bytes = expected_small.read_bytes() if expected_small.exists() else b"SMALL_RECOVERY result=42\n"
        rep.check("small recovery library relinks and runs with expected output",
                  link_s.returncode == 0 and run_s is not None
                  and run_s.returncode == 0 and run_s.stdout == exp_small_bytes,
                  f"link_rc={link_s.returncode} {link_s.stderr.decode(errors='replace')[-400:]} "
                  f"run={run_s.stdout if run_s else None!r}")
        metrics["small_recovery"] = {"download": {k: v for k, v in dl_s.items() if k != "headers"},
                                     "link_rc": link_s.returncode,
                                     "stdout": (run_s.stdout.decode(errors="replace").strip()
                                                if run_s else None)}

        # One more good large-ish? No: repeat the small request once more to
        # prove the service keeps serving after recovery too.
        st3, _h3, b3 = http_post(host, port, "/api/v1/package",
                                 {"entry": "small/entry_small.o",
                                  "thin_archive": "lib/lib_small_recover.a"})
        rep.check("second small request after recovery still 200", st3 == 200
                  and b3[:8] == arfmt.AR_MAGIC_FAT, f"status={st3}")

        # --- 6. inputs unchanged during the whole request sequence -----------
        after_snapshot = snapshot_tree(build)
        rep.check("input build tree byte-identical before/after all requests",
                  before_snapshot == after_snapshot,
                  f"before_files={len(before_snapshot)} after_files={len(after_snapshot)}")
        metrics["input_tree_files_after"] = len(after_snapshot)

    finally:
        if sampler is not None:
            sampler.stop()
            metrics["sampling"] = {
                "samples": sampler.samples,
                "peak_stage_disk_apparent_bytes": sampler.peak_disk_bytes,
                "peak_stage_disk_blocks_bytes": sampler.peak_disk_blocks_bytes,
                "peak_stage_files": sampler.peak_files,
                "peak_server_vm_rss_kb": sampler.peak_vm_rss_kb,
                "peak_server_vm_size_kb": sampler.peak_vm_size_kb,
                **sampler.proc_high_water(),
                "stage_dir": str(stage),
            }
            usage = shutil.disk_usage(stage)
            metrics["disk_usage_stage_fs"] = {"total_bytes": usage.total,
                                              "free_bytes_before_run": None,
                                              "free_bytes_now": usage.free}
        if proc is not None:
            terminate(proc)
            if log_path is not None:
                try:
                    log_text = log_path.read_text(errors="replace")
                    metrics["server_log_tail"] = "\n".join(log_text.splitlines()[-40:])
                    if "Traceback" in log_text:
                        metrics["server_log_has_traceback"] = True
                except OSError:
                    pass

    write_report(report_path, rep, metrics)
    print("\n" + "=" * 72)
    print(f"BENCH REPORT: {sum(c.ok for c in rep.checks)}/{len(rep.checks)} checks passed")
    ld = metrics.get("large_download", {})
    sm = metrics.get("sampling", {})
    print(f"  large download: {ld.get('mib')} MiB in {ld.get('seconds')}s "
          f"(wall {ld.get('wall_seconds')}s, {ld.get('throughput_mib_s')} MiB/s; "
          f"server stage header={ld.get('server_stage_seconds_header')}s)")
    print(f"  peak staging disk: {sm.get('peak_stage_disk_apparent_bytes', 0)/1024**2:.1f} MiB "
          f"(blocks {sm.get('peak_stage_disk_blocks_bytes', 0)/1024**2:.1f} MiB)")
    print(f"  capped server peak RSS={sm.get('peak_server_vm_rss_kb')} kB "
          f"VmSize={sm.get('peak_server_vm_size_kb')} kB "
          f"VmHWM={sm.get('vm_hwm_kb')} kB VmPeak={sm.get('vm_peak_kb')} kB "
          f"AS limit={sm.get('as_limit_bytes')}")
    print(f"  report -> {report_path}")
    return 0 if rep.ok else 1


def write_report(path: Path, rep: Report, metrics: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "passed": sum(c.ok for c in rep.checks),
        "total": len(rep.checks),
        "all_passed": rep.ok,
        "checks": [c.as_dict() for c in rep.checks],
        "metrics": metrics,
    }
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
