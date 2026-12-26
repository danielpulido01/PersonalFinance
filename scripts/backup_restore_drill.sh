#!/usr/bin/env bash
# Backup/restore drill on the local Docker Compose stack with the SYNTHETIC demo (WI-24).
#
# 1. Start a throwaway Compose project (compose.yaml + compose.demo.yaml): PostgreSQL with no
#    host port, migrate, API and worker, private data in a temp directory.
# 2. Load the synthetic demo through the API and snapshot the main read endpoints.
# 3. Fingerprint every table (row count + md5 of all rows) in the private/market/research/ops
#    schemas, then take an encrypted backup from the host (pg tools run inside the container).
# 4. Negative checks: restoring with a WRONG key, or from a TRUNCATED archive, fails with a
#    fixed error code and leaves the target database and blob directory empty.
# 5. Restore into a fresh database + empty blob directory, migrate it, and compare: identical
#    table fingerprints, every restored blob decrypts with the blob key, and an API started on
#    the restored database serves identical answers.
# 6. Write a Markdown report (WI_DRILL_REPORT, default: printed only) and tear everything down.
#
# Usage (repo root; Docker with Compose v2 and uv required):
#   scripts/backup_restore_drill.sh
#   UV="python -m uv" WI_DRILL_REPORT=docs/runbook/backup-restore-drill-log.md \
#       scripts/backup_restore_drill.sh        # Windows host where uv is not on PATH
#   WI_DRILL_KEEP=1 ...                       # keep the stack and temp dir for inspection
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$(pwd)"
UV="${UV:-uv}"
PROJECT="wi-drill-$$"
API_PORT="${WI_DRILL_API_PORT:-18000}"
RESTORED_PORT="${WI_DRILL_RESTORED_PORT:-18001}"
WORK="$(mktemp -d)"
REPORT="${WI_DRILL_REPORT:-}"
DB=wealth_intelligence
RESTORE_DB=wi_restore
WRONG_DB=wi_restore_wrong_key
PW="wi-drill-only"   # synthetic, throwaway project only
started=$(date -u +%Y-%m-%dT%H:%M:%SZ)

winpath() { if command -v cygpath >/dev/null 2>&1; then cygpath -m "$1"; else printf '%s' "$1"; fi; }
now_ms() { python -c 'import time; print(int(time.time() * 1000))'; }

COMPOSE=(docker compose -p "$PROJECT" -f "$(winpath "$REPO/compose.yaml")"
  -f "$(winpath "$REPO/compose.demo.yaml")")
# Prefix handed to the backup CLI: pg_dump/pg_restore/psql run inside the DB container.
PG_EXEC="${COMPOSE[*]} exec -T postgres"

cleanup() {
  if [ "${WI_DRILL_KEEP:-0}" = "1" ]; then
    echo "kept: project $PROJECT, work dir $WORK" >&2
    return
  fi
  docker rm -f "$PROJECT-restored-api" >/dev/null 2>&1 || true
  "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "$WORK" 2>/dev/null || true
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*" >&2; }
fail() { echo "DRILL FAILED: $*" >&2; exit 1; }

mkdir -p "$WORK/data" "$WORK/secrets" "$WORK/backup-secrets" "$WORK/backups"
# Linux bind mounts: the container user (uid 10001) must write the temp data dir and read the
# blob key. Throwaway synthetic drill only; a real install keeps 0700/0600 (see runbook).
chmod 777 "$WORK/data"
export WI_DATA_DIR="$(winpath "$WORK/data")" WI_SECRETS_DIR="$(winpath "$WORK/secrets")"
export WI_API_PORT="$API_PORT" WI_POSTGRES_USER=wi WI_POSTGRES_PASSWORD="$PW" WI_POSTGRES_DB="$DB"
export WI_DEMO_PASSWORD="${WI_DEMO_PASSWORD:-synthetic-demo-passphrase}"

cd "$REPO/backend"
step "keys (blob key for the stack, a SEPARATE backup key, and a wrong key)"
$UV run python scripts/generate_blob_key.py "$WORK/secrets/blob.key" >/dev/null
chmod 644 "$WORK/secrets/blob.key"
$UV run python -m app.backup.cli generate-key "$WORK/backup-secrets/backup.key" >/dev/null
$UV run python -m app.backup.cli generate-key "$WORK/backup-secrets/wrong.key" >/dev/null

step "start Compose project $PROJECT (api on 127.0.0.1:$API_PORT, DB without host port)"
cd "$REPO"
"${COMPOSE[@]}" up --build -d api worker >&2
for _ in $(seq 1 120); do
  curl -fsS "http://127.0.0.1:$API_PORT/api/v1/health" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$API_PORT/api/v1/health" >/dev/null || fail "api not healthy"

psql_in() {  # psql_in DB < sql
  "${COMPOSE[@]}" exec -T postgres psql -U wi -d "$1" -At -F ' ' -v ON_ERROR_STOP=1 -q
}
fingerprint() {  # every table of the app schemas: name, row count, md5 of all rows
  psql_in "$1" <<'SQL'
SELECT table_schema || '.' || table_name,
  (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I.%I',
     table_schema, table_name), false, true, '')))[1]::text,
  (xpath('/row/h/text()', query_to_xml(format(
     'SELECT md5(coalesce(string_agg(x::text, %L ORDER BY x::text), %L)) AS h FROM %I.%I x',
     '|', '', table_schema, table_name), false, true, '')))[1]::text
FROM information_schema.tables
WHERE table_schema IN ('private', 'market', 'research', 'ops') AND table_type = 'BASE TABLE'
UNION ALL SELECT 'public.alembic_version', count(*)::text, string_agg(version_num, ',')
FROM public.alembic_version
ORDER BY 1;
SQL
}
blob_hashes() {  # relative path + sha256 of every stored blob
  (cd "$1" && find . -type f ! -name '.*' | LC_ALL=C sort | xargs -r sha256sum)
}

cd "$REPO/backend"
step "load the synthetic demo through the API"
$UV run python scripts/ingest_demo.py --api "http://127.0.0.1:$API_PORT" >"$WORK/ingest.json"
ingest_steps=$(grep -c '"step"' "$WORK/ingest.json" || true)
$UV run python scripts/drill_snapshot.py --api "http://127.0.0.1:$API_PORT" \
  --out "$WORK/source.json" >&2
fingerprint "$DB" >"$WORK/source.fp"
tables=$(wc -l <"$WORK/source.fp" | tr -d ' ')
rows=$(awk '$1 != "public.alembic_version" {s += $2} END {print s}' "$WORK/source.fp")
private_rows=$(awk '$1 ~ /^private\./ {s += $2} END {print s}' "$WORK/source.fp")
[ "$private_rows" -gt 0 ] || fail "no private rows after the demo load"
blob_hashes "$WORK/data/blobs" >"$WORK/source.blobs"
blobs=$(wc -l <"$WORK/source.blobs" | tr -d ' ')
[ "$blobs" -gt 0 ] || fail "no source blobs after the demo load"

# Host-side CLI settings: the bind-mounted blob directory and key, no direct DB connection.
export WI_BLOB_DIR="$WORK/data/blobs" WI_PUBLIC_BLOB_DIR="$WORK/data/public"
export WI_BACKUP_DIR="$WORK/backups" WI_BLOB_KEY_FILE="$WORK/secrets/blob.key"
url() { printf 'postgresql+psycopg://wi:%s@postgres:5432/%s' "$PW" "$1"; }

step "encrypted backup (host CLI, pg_dump inside the container)"
t0=$(now_ms)
$UV run python scripts/backup.py --pg-exec "$PG_EXEC" --database-url "$(url "$DB")" \
  --key-file "$WORK/backup-secrets/backup.key" --output-dir "$WORK/backups" >&2
backup_ms=$(( $(now_ms) - t0 ))
archive=$(ls "$WORK"/backups/wi-backup-*.wibk | head -n1)
archive_bytes=$(wc -c <"$archive" | tr -d ' ')
verify_out=$($UV run python -m app.backup.cli verify "$archive" \
  --key-file "$WORK/backup-secrets/backup.key")
echo "$verify_out" >&2

step "negative: wrong key and truncated archive change nothing"
"${COMPOSE[@]}" exec -T postgres createdb -U wi "$WRONG_DB"
set +e
wrong_out=$($UV run python scripts/restore.py "$archive" --pg-exec "$PG_EXEC" \
  --database-url "$(url "$WRONG_DB")" --blob-dir "$WORK/data/wrong-blobs" \
  --key-file "$WORK/backup-secrets/wrong.key" 2>&1)
wrong_rc=$?
head -c $(( archive_bytes / 2 )) "$archive" >"$WORK/truncated.wibk"
trunc_out=$($UV run python scripts/restore.py "$WORK/truncated.wibk" --pg-exec "$PG_EXEC" \
  --database-url "$(url "$WRONG_DB")" --blob-dir "$WORK/data/wrong-blobs" \
  --key-file "$WORK/backup-secrets/backup.key" 2>&1)
trunc_rc=$?
set -e
wrong_tables=$(psql_in "$WRONG_DB" <<<"SELECT count(*) FROM information_schema.tables
  WHERE table_schema IN ('private','market','research','ops','public');")
wrong_blobs=0
if [ -d "$WORK/data/wrong-blobs" ]; then
  wrong_blobs=$(find "$WORK/data/wrong-blobs" -type f | wc -l | tr -d ' ')
fi
[ "$wrong_rc" -ne 0 ] || fail "restore with a wrong key succeeded"
[ "$trunc_rc" -ne 0 ] || fail "restore of a truncated archive succeeded"
[ "$wrong_tables" = "0" ] && [ "$wrong_blobs" = "0" ] || fail "failed restore left data behind"

step "restore into a fresh database + empty blob directory, then migrate"
"${COMPOSE[@]}" exec -T postgres createdb -U wi "$RESTORE_DB"
t0=$(now_ms)
$UV run python scripts/restore.py "$archive" --pg-exec "$PG_EXEC" \
  --database-url "$(url "$RESTORE_DB")" --blob-dir "$WORK/data/restored-blobs" \
  --key-file "$WORK/backup-secrets/backup.key" >&2
restore_ms=$(( $(now_ms) - t0 ))
cd "$REPO"
"${COMPOSE[@]}" run --rm --no-deps -e WI_DATABASE_URL="$(url "$RESTORE_DB")" migrate >&2

step "compare restored database, blobs and API answers"
fingerprint "$RESTORE_DB" >"$WORK/restored.fp"
diff -u "$WORK/source.fp" "$WORK/restored.fp" >&2 || fail "table fingerprints differ"
blob_hashes "$WORK/data/restored-blobs" >"$WORK/restored.blobs"
diff -u "$WORK/source.blobs" "$WORK/restored.blobs" >&2 || fail "blob hashes differ"
cd "$REPO/backend"
blob_check=$($UV run python scripts/drill_snapshot.py --verify-blobs \
  "$WORK/data/restored-blobs" "$WORK/secrets/blob.key")
echo "$blob_check" >&2

cd "$REPO"
"${COMPOSE[@]}" run -d --no-deps --name "$PROJECT-restored-api" \
  -p "127.0.0.1:$RESTORED_PORT:8000" \
  -e WI_DATABASE_URL="$(url "$RESTORE_DB")" -e WI_BLOB_DIR=/srv/wi-data/restored-blobs \
  api >/dev/null
for _ in $(seq 1 90); do
  curl -fsS "http://127.0.0.1:$RESTORED_PORT/api/v1/health" >/dev/null 2>&1 && break
  sleep 1
done
cd "$REPO/backend"
$UV run python scripts/drill_snapshot.py --api "http://127.0.0.1:$RESTORED_PORT" \
  --out "$WORK/restored.json" >&2
compare=$($UV run python scripts/drill_snapshot.py --compare "$WORK/source.json" \
  "$WORK/restored.json") || fail "restored API answers differ: $compare"
endpoints=$(python -c 'import json,sys; print(json.loads(sys.argv[1])["endpoints"])' "$compare")

revision=$(awk '$1 == "public.alembic_version" {print $3}' "$WORK/source.fp")
pg_version=$("${COMPOSE[@]}" exec -T postgres postgres --version | awk '{print $3}')
commit=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)
finished=$(date -u +%Y-%m-%dT%H:%M:%SZ)

render() {
cat <<EOF
# Backup/restore drill log

Generated by \`scripts/backup_restore_drill.sh\`; do not edit by hand. All data is the
SYNTHETIC demo dataset (\`demo/data\`, \`demo/public\`); keys and archives lived in a temporary
directory that the script deleted afterwards.

## Run

- Started / finished (UTC): $started / $finished
- Commit: $commit
- Stack: Docker Compose project \`wi-drill-*\` (\`compose.yaml\` + \`compose.demo.yaml\`), PostgreSQL $pg_version, no database host port
- Alembic revision: $revision
- Demo load: $ingest_steps ingest steps through the HTTP API

## Result: PASS

| Check | Result |
|---|---|
| Source data | $tables tables, $rows rows ($private_rows in \`private\`), $blobs encrypted source blobs |
| Encrypted backup (host CLI, \`pg_dump\` inside the container) | $archive_bytes bytes in $backup_ms ms |
| \`verify\` (decrypt + manifest + every SHA-256) | $verify_out |
| Restore with a wrong backup key | refused (\`$(echo "$wrong_out" | tail -n1)\`), target left empty |
| Restore from a truncated archive | refused (\`$(echo "$trunc_out" | tail -n1)\`), target left empty |
| Restore into a fresh DB + empty blob dir | done in $restore_ms ms, then \`alembic upgrade head\` (no-op) |
| Table fingerprints (row count + md5 of every row, all app schemas) | identical for all $tables tables |
| Restored blobs | identical SHA-256 for $blobs files; decrypt with the blob key: $blob_check |
| API on the restored database (separate container) | identical answers on $endpoints read endpoints (accounts, reconciliation, transactions, imports, transfers, net worth USD/CRC, cash flow, holdings, FX) |
EOF
}
if [ -n "$REPORT" ]; then
  render >"$REPO/$REPORT"
  echo "report written: $REPORT" >&2
fi
render
