#!/usr/bin/env bash
# Build and start the full Compose stack, check health through the API and the web proxy,
# verify PostgreSQL has no host port, then tear everything down (including volumes).
#
# Usage: scripts/compose_smoke.sh            (from the repo root; Docker required)
set -euo pipefail

cd "$(dirname "$0")/.."
PROJECT="${WI_SMOKE_PROJECT:-wi-smoke}"
API_PORT="${WI_API_PORT:-8000}"
WEB_PORT="${WI_WEB_PORT:-8080}"

cleanup() {
  docker compose -p "$PROJECT" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker compose -p "$PROJECT" up --build -d --wait --wait-timeout 180 postgres api frontend
docker compose -p "$PROJECT" up -d worker

wait_for() {
  local url="$1"
  for _ in $(seq 1 30); do
    if curl -fsS "$url" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  echo "timed out waiting for $url" >&2
  return 1
}

wait_for "http://127.0.0.1:${API_PORT}/api/v1/health"
wait_for "http://127.0.0.1:${WEB_PORT}/api/v1/health"
# Capture first, then grep: `curl | grep -q` fails under pipefail when grep exits early.
index_html="$(curl -fsS "http://127.0.0.1:${WEB_PORT}/")"
grep -q '<div id="root"></div>' <<<"$index_html"
api_headers="$(curl -fsS -D - -o /dev/null "http://127.0.0.1:${API_PORT}/api/v1/health")"
grep -qi '^cache-control: no-store' <<<"$api_headers"

# The web server lets a file of the largest allowed WI_IMPORT_MAX_FILE_BYTES through to the API, which
# refuses it here for lack of a session (never 413). Other routes keep the smaller cap. The status
# decides, not whether the connection was closed before everything was sent.
upload_status() {
  head -c "$1" /dev/zero | curl -sS -o /dev/null -w '%{http_code}' \
    -F "file=@-;filename=synthetic.csv" "http://127.0.0.1:${WEB_PORT}/api/v1/$2" || true
}
for route in imports imports/ibkr-flex market-data/import; do
  status="$(upload_status $((100 * 1024 * 1024)) "$route")"
  if [ "$status" != 401 ] && [ "$status" != 403 ]; then
    echo "a 100 MiB upload to $route got $status from the web server" >&2
    exit 1
  fi
done
status="$(upload_status $((26 * 1024 * 1024)) auth/login)"
if [ "$status" != 413 ]; then
  echo "a 26 MiB request to auth/login got $status instead of 413" >&2
  exit 1
fi

if docker compose -p "$PROJECT" port postgres 5432 2>/dev/null | grep -qE ':[1-9][0-9]*$'; then
  echo "PostgreSQL is published on the host" >&2
  exit 1
fi

sleep 3
if [ "$(docker compose -p "$PROJECT" ps --status running -q worker | wc -l)" -ne 1 ]; then
  echo "worker is not running" >&2
  docker compose -p "$PROJECT" logs worker >&2
  exit 1
fi

echo "compose smoke OK: api, frontend proxy and worker up; postgres not exposed"
