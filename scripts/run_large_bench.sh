#!/usr/bin/env bash
# One-command large-scale proof for the thin-archive packager fix.
#
# Generates the ~160 MiB GNU thin-archive fixture, starts the FIXED API under a
# 128 MiB RLIMIT_AS address-space cap, runs the download/hash/order checks,
# performs clean-machine relinks and the two failure/recovery samples, and
# writes samples/work-large/bench_report.json with timing and peak disk/RSS.
#
# Usage: bash scripts/run_large_bench.sh [extra args passed to run_large_bench.py]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

DEPS_ARGS=()
# The web stack may be installed system-wide (Docker image / venv) or into a
# local target during this sandbox's host verification.
if ! python3 -c "import fastapi, uvicorn" >/dev/null 2>&1; then
    for d in "${WEB_DEPS:-}" /tmp/pydeps "$REPO_ROOT/.pydeps"; do
        if [ -n "$d" ] && [ -d "$d/fastapi" ]; then
            DEPS_ARGS+=(--deps "$d")
            echo "==> using web deps target: $d"
            break
        fi
    done
fi

echo "==> running large-fixture bench (128 MiB AS cap on the API process)"
python3 -I samples/tools/run_large_bench.py \
    --repo-root "$REPO_ROOT" \
    --as-limit-mb "${AS_LIMIT_MB:-128}" \
    "${DEPS_ARGS[@]}" "$@"
