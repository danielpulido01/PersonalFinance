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
