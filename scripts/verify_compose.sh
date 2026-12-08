#!/usr/bin/env bash
# Build/start the Compose stack and run the one-shot sample verifier inside
# the `verifier` service (which has the GNU toolchain and talks to `api`).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

echo "==> building and starting the api service"
docker compose up --build -d api

echo "==> waiting for api health"
for _ in $(seq 1 60); do
    if docker compose exec -T api python3 -c \
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" \
        >/dev/null 2>&1; then
        echo "api healthy"
        break
    fi
    sleep 2
done

echo "==> running sample verification in the verifier container"
docker compose --profile verify run --rm verifier

echo "==> api logs (last 40 lines)"
docker compose logs --tail=40 api
