#!/usr/bin/env bash
# Local, copy-pasteable API examples for the FW thin-archive packager.
#
# Prerequisites: the service is running (see README sections 2-3), e.g.
#   BUILD_ROOT=$PWD/samples/build PYTHONPATH=$PWD/service \
#       python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# and the small sample tree has been generated with `bash samples/make_samples.sh`.
#
# Override the target with API_BASE=http://host:port bash samples/api_examples.sh
# The script only uses curl + python3 (no jq). It writes downloaded artifacts
# and headers under samples/work/examples/.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
API_BASE="${API_BASE:-http://127.0.0.1:8000}"
OUT="$REPO_ROOT/samples/work/examples"
mkdir -p "$OUT"

say() { printf '\n\033[1;36m==== %s ====\033[0m\n' "$*"; }
json_pp() { python3 -m json.tool 2>/dev/null || cat; }

say "0. health check  ($API_BASE/healthz)"
curl -sS "$API_BASE/healthz" | python3 -c 'import json,sys; h=json.load(sys.stdin); print("status=",h["status"],"version=",h["version"],"build_root_exists=",h["build_root_exists"],"stage=",h.get("stage_dir"))'

if [ ! -f "$REPO_ROOT/samples/build/main.o" ]; then
    say "sample tree missing -> running samples/make_samples.sh"
    bash "$REPO_ROOT/samples/make_samples.sh" >/dev/null
fi

say "1. POST /api/v1/package — flagship mixed thin library -> packed FW_DEMO library"
curl -sS -X POST "$API_BASE/api/v1/package" \
    -H 'Content-Type: application/json' \
    -d '{"entry":"main.o","thin_archive":"lib/libfw_thin.a","output_name":"fw_packed.a"}' \
    -D "$OUT/fw_headers.txt" -o "$OUT/packed_fw.a"
grep -iE '^(HTTP/|content-type|content-disposition|x-pack-|content-length)' "$OUT/fw_headers.txt" | sed 's/\(X-Pack-Manifest-B64: \).*/\1<base64 manifest, see header>/'
python3 - "$OUT" <<'PY'
import base64, hashlib, json, sys, pathlib
out = pathlib.Path(sys.argv[1])
hdr = (out / "fw_headers.txt").read_text(errors="replace")
sha_hdr = next(v.strip() for k, v in (l.split(":", 1) for l in hdr.splitlines() if ":" in l)
               if k.strip().lower() == "x-pack-archive-sha256")
body = (out / "packed_fw.a").read_bytes()
sha_body = hashlib.sha256(body).hexdigest()
man_b64 = next(v.strip() for k, v in (l.split(":", 1) for l in hdr.splitlines() if ":" in l)
               if k.strip().lower() == "x-pack-manifest-b64")
man = json.loads(base64.urlsafe_b64decode(man_b64))
print(f"body bytes={len(body)} magic={body[:8]!r}")
print(f"sha header={sha_hdr}")
print(f"sha body  ={sha_body}  match={sha_hdr == sha_body == man['output']['sha256']}")
print("members:", [(m["order"], m["build_relative_path"]) for m in man["members"]])
PY

say "2. POST /api/v1/analyze — selection manifest only (no archive bytes)"
curl -sS -X POST "$API_BASE/api/v1/analyze" \
    -H 'Content-Type: application/json' \
    -d '{"entry":"main_samename.o","thin_archive":"lib/lib_samename_thin.a"}' \
    | python3 -c 'import json,sys; m=json.load(sys.stdin); print("member_count=",m["output"]["member_count"]); [print(" ", x["order"], x["build_relative_path"], x["pulled_by"]) for x in m["members"]]'

say "3. relink on a clean machine with ONLY the entry .o + downloaded library"
rm -rf "$OUT/relink" && mkdir -p "$OUT/relink"
cp "$REPO_ROOT/samples/build/main.o" "$OUT/relink/main.o"
cp "$OUT/packed_fw.a" "$OUT/relink/libfw_packed.a"
( cd "$OUT/relink" && gcc main.o libfw_packed.a -o fw_from_api && ./fw_from_api )
echo "expected: $(cat "$REPO_ROOT/samples/expected/fw.out")"

say "4. error sample A — truncated thin tail record -> JSON with offset (HTTP 422)"
curl -sS -X POST "$API_BASE/api/v1/package" \
    -H 'Content-Type: application/json' \
    -d '{"entry":"main.o","thin_archive":"lib/truncated_thin.a"}' \
    -o "$OUT/error_truncated.json" -w 'HTTP_STATUS=%{http_code}\n'
python3 -m json.tool "$OUT/error_truncated.json"

say "5. error sample B — required object missing -> JSON with path (HTTP 422)"
curl -sS -X POST "$API_BASE/api/v1/package" \
    -H 'Content-Type: application/json' \
    -d '{"entry":"main_missing.o","thin_archive":"lib/libmissing_thin.a"}' \
    -o "$OUT/error_missing.json" -w 'HTTP_STATUS=%{http_code}\n'
python3 -m json.tool "$OUT/error_missing.json"

say "6. service keeps serving a small library after the error batch"
curl -sS -o "$OUT/packed_samename.a" -w 'recovery HTTP_STATUS=%{http_code} bytes=%{size_download}\n' \
    -X POST "$API_BASE/api/v1/package" \
    -H 'Content-Type: application/json' \
    -d '{"entry":"main_samename.o","thin_archive":"lib/lib_samename_thin.a","output_name":"samename.a"}'
( cd "$OUT" && gcc "$REPO_ROOT/samples/build/main_samename.o" packed_samename.a -o samename_from_api && ./samename_from_api )
echo "expected: $(cat "$REPO_ROOT/samples/expected/samename.out")"

if [ "${WITH_LARGE:-1}" = "1" ] && [ -f "$REPO_ROOT/samples/large-build/lib/lib_large_thin.a" ]; then
    say "7. LARGE sample (~160 MiB) — time the download against a server whose BUILD_ROOT is samples/large-build"
    echo "Tip: scripts/run_large_bench.sh starts such a capped server automatically."
    echo "     Against the default small-sample server (BUILD_ROOT=samples/build) set WITH_LARGE=0."
    curl -sS -m 600 -D "$OUT/large_headers.txt" -o "$OUT/packed_large.a" \
        -w 'large HTTP_STATUS=%{http_code} total=%{time_total}s size=%{size_download} bytes speed=%{speed_download} B/s\n' \
        -X POST "$API_BASE/api/v1/package" -H 'Content-Type: application/json' \
        -d '{"entry":"entry_large.o","thin_archive":"lib/lib_large_thin.a","output_name":"calib_large.a"}'
    ls -l "$OUT/packed_large.a" | awk '{printf "large archive bytes=%s (%.1f MiB)\n", $5, $5/1048576}'
    grep -i 'x-pack-archive-sha256' "$OUT/large_headers.txt"
    sha256sum "$OUT/packed_large.a"
fi

say "done. artifacts in $OUT"
