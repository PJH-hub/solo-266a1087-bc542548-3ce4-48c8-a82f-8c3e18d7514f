#!/usr/bin/env bash
# Run the FULL sample verification on the host against a uvicorn server started
# from the working tree. Requires python3 with fastapi/uvicorn and the GNU
# toolchain (gcc/ar/nm) on PATH. This is the same code path the Docker
# Compose `verifier` service exercises.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PORT="${PORT:-8000}"
export BUILD_ROOT="$REPO_ROOT/samples/build"
export PYTHONPATH="$REPO_ROOT/service${PYTHONPATH:+:$PYTHONPATH}"
WORK="$REPO_ROOT/samples/work"
mkdir -p "$WORK"

echo "==> starting uvicorn on 127.0.0.1:${PORT} (BUILD_ROOT=${BUILD_ROOT})"
python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
    >"$WORK/uvicorn.log" 2>&1 &
SERVER_PID=$!

cleanup() {
    if kill -0 "$SERVER_PID" 2>/dev/null; then
        kill "$SERVER_PID" 2>/dev/null || true
        wait "$SERVER_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT

for _ in $(seq 1 90); do
    if python3 - <<PY 2>/dev/null
import urllib.request
urllib.request.urlopen("http://127.0.0.1:${PORT}/healthz", timeout=2)
PY
    then
        echo "==> service is healthy"
        break
    fi
    sleep 1
done

python3 "$REPO_ROOT/samples/verify_e2e.py" \
    --base-url "http://127.0.0.1:${PORT}" "$@"
