#!/usr/bin/env bash
# Start a throwaway local stack (PostgreSQL 17 container, API, worker, Vite dev server) with
# the SYNTHETIC demo loaded through the API and offline SEC/FRED replay, run the Playwright
# smoke test against it, then tear everything down.
#
# Usage (repo root; Docker, uv and pnpm required; browsers via `pnpm exec playwright install`):
#   scripts/e2e_stack.sh                 # CI (uv on PATH)
#   UV="python -m uv" scripts/e2e_stack.sh   # Windows host where uv is not on PATH
#   WI_E2E_KEEP=1 scripts/e2e_stack.sh   # keep the stack running after the tests (Ctrl+C stops)
#   WI_E2E_SPEC=e2e/screenshots.spec.ts WI_SCREENSHOTS_DIR="$PWD/docs/screenshots" \
#     scripts/e2e_stack.sh               # run one spec (here: regenerate the docs screenshots)
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$(pwd)"
UV="${UV:-uv}"
API_PORT="${WI_E2E_API_PORT:-8765}"
WEB_PORT=5173  # fixed by frontend/vite.config.ts (strictPort)
PG_NAME="wi-e2e-pg-$$"
WORK="$(mktemp -d)"
PIDS=()

cleanup() {
  for pid in "${PIDS[@]:-}"; do
    [ -n "$pid" ] && kill "$pid" >/dev/null 2>&1 || true
  done
  docker rm -f "$PG_NAME" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

docker run -d --rm --name "$PG_NAME" -e POSTGRES_USER=wi -e POSTGRES_PASSWORD=wi-e2e-only \
  -e POSTGRES_DB=wi_e2e -p 127.0.0.1::5432 postgres:17-alpine >/dev/null
PG_PORT="$(docker port "$PG_NAME" 5432/tcp | head -n1 | sed 's/.*://')"
# The image restarts the server once after initdb, so wait for a real TCP query to succeed.
for _ in $(seq 1 60); do
  docker exec "$PG_NAME" psql -h 127.0.0.1 -U wi -d wi_e2e -c "select 1" >/dev/null 2>&1 && break
  sleep 1
done

mkdir -p "$WORK/secrets" "$WORK/blobs" "$WORK/public" "$WORK/backups"
export WI_ENV=ci WI_LOG_LEVEL=WARNING WI_LOG_JSON=true WI_DOCS_ENABLED=false
export WI_DATABASE_URL="postgresql+psycopg://wi:wi-e2e-only@127.0.0.1:${PG_PORT}/wi_e2e"
export WI_BLOB_DIR="$WORK/blobs" WI_PUBLIC_BLOB_DIR="$WORK/public" WI_BACKUP_DIR="$WORK/backups"
export WI_BLOB_KEY_FILE="$WORK/secrets/blob.key"
export WI_PUBLIC_REPLAY_DIR="$REPO/demo/public"
export WI_SEC_USER_AGENT="Wealth Intelligence synthetic e2e e2e@example.com"
export WI_FRED_API_KEY="synthetic0demo0fred0key000000000"  # synthetic; replay only
export WI_ALLOWED_ORIGINS="http://127.0.0.1:${WEB_PORT},http://localhost:${WEB_PORT}"
export WI_WORKER_POLL_INTERVAL_SECONDS=0.5
export WI_DEMO_PASSWORD="${WI_E2E_PASSWORD:-synthetic-demo-passphrase}"
export WI_E2E_PASSWORD="$WI_DEMO_PASSWORD"

cd "$REPO/backend"
$UV run python scripts/generate_blob_key.py "$WI_BLOB_KEY_FILE" >/dev/null
$UV run alembic upgrade head
$UV run uvicorn app.main:create_app --factory --host 127.0.0.1 --port "$API_PORT" \
  --no-access-log >"$WORK/api.log" 2>&1 &
PIDS+=("$!")
$UV run python -m app.jobs.worker >"$WORK/worker.log" 2>&1 &
PIDS+=("$!")

cd "$REPO/frontend"
WI_API_PROXY_TARGET="http://127.0.0.1:${API_PORT}" pnpm exec vite >"$WORK/web.log" 2>&1 &
PIDS+=("$!")

wait_for() {
  for _ in $(seq 1 90); do
    if curl -fsS "$1" >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  echo "timed out waiting for $1" >&2
  tail -n 50 "$WORK"/*.log >&2 || true
  return 1
}
wait_for "http://127.0.0.1:${API_PORT}/api/v1/health"
wait_for "http://127.0.0.1:${WEB_PORT}/api/v1/health"

cd "$REPO/backend"
$UV run python scripts/ingest_demo.py --api "http://127.0.0.1:${API_PORT}" >"$WORK/ingest.log"
echo "demo loaded: $(grep -c '"step"' "$WORK/ingest.log") steps"

cd "$REPO/frontend"
status=0
# shellcheck disable=SC2086 # WI_E2E_SPEC may name several spec files
WI_E2E_BASE_URL="http://127.0.0.1:${WEB_PORT}" pnpm exec playwright test ${WI_E2E_SPEC:-} || status=$?
if [ "$status" -ne 0 ]; then
  echo "--- api log ---" >&2; tail -n 80 "$WORK/api.log" >&2 || true
  echo "--- worker log ---" >&2; tail -n 40 "$WORK/worker.log" >&2 || true
fi
if [ "${WI_E2E_KEEP:-0}" = "1" ]; then
  echo "stack kept: web http://127.0.0.1:${WEB_PORT} (user demo). Ctrl+C to stop."
  wait
fi
exit "$status"
