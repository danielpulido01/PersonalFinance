# Runbook

Operating Wealth Intelligence on one computer: setup, migrations, reset, backup/restore drill,
connector configuration and troubleshooting. All commands run from the repo root unless a
`cd` is shown. On the Windows development hosts `uv` is not on PATH: write `python -m uv`
wherever this page says `uv` (as in `UV="python -m uv" scripts/...`).

## 1. Setup

Requirements: Docker Desktop / Engine with Compose v2. For development and the scripts also
Python 3.12 + uv, Node 22 + pnpm 10.

```bash
cp .env.example .env                 # change WI_POSTGRES_PASSWORD (URL-safe characters)
mkdir -p secrets data/compose
(cd backend && uv sync && uv run python scripts/generate_blob_key.py ../secrets/blob.key)
docker compose -f compose.yaml -f compose.demo.yaml up --build -d
curl http://127.0.0.1:8000/api/v1/health      # {"status":"ok","version":"0.1.0"}
```

Open http://127.0.0.1:8080. The first visit shows the setup page: choose the owner username,
a long password, the workspace name and the home currency (USD or CRC). The book currency is
USD.

* `compose.yaml` alone is the minimal stack (no blob key, data inside the containers).
  `compose.demo.yaml` adds the host data directory (`WI_DATA_DIR`, default `./data/compose`),
  the read-only secrets directory with `blob.key` (`WI_SECRETS_DIR`, default `./secrets`) and the
  offline SEC/FRED replay of the synthetic fixtures. For live public data remove the three replay
  lines from it (for IBKR also the two blank `WI_IBKR_FLEX_*` lines) and configure the connectors
  below.
* `data/` and `secrets/` are git-ignored. Keep `secrets/` out of backups and synced folders.

### Load the synthetic demo

```bash
cd backend
WI_DEMO_PASSWORD='a-long-local-demo-passphrase' \
  uv run python scripts/ingest_demo.py --api http://127.0.0.1:8000
```

On a fresh install this performs setup (owner `demo`); otherwise it logs in. It is idempotent.
See [demo/README.md](../../demo/README.md) for what the dataset contains.

### Development without Docker

See the [README](../../README.md#development-without-docker): `uv run alembic upgrade head`, then
uvicorn with `--factory` and `python -m app.jobs.worker`, and `pnpm dev` for the SPA.

## 2. Migrations

Alembic lives in `backend/migrations`. Compose runs `alembic upgrade head` in the one-shot
`migrate` service before `api` and `worker` start, so `docker compose up` applies new revisions.

```bash
docker compose run --rm migrate                              # apply (Compose)
cd backend && uv run alembic upgrade head                    # apply (host, WI_DATABASE_URL)
uv run alembic current && uv run alembic heads               # exactly one head expected
uv run alembic downgrade -1                                  # roll back one revision
```

Before an upgrade: take a backup (section 4). Every revision has a `downgrade()`, but downgrading
below `0001` drops the whole schema; the supported rollback path for data is **restore the
backup taken before the upgrade**. Revisions so far: `0001` (whole logical schema, ledger
invariants), `0002` auth, `0003_research_watchlist`, `0004` job dead-letter + batch revision,
`0005_research_filing_index`, `0006_category_rules`.

## 3. Reset

| Goal | Command | What it deletes |
|---|---|---|
| Stop, keep data | `docker compose -f compose.yaml -f compose.demo.yaml down` | nothing |
| Full reset (irreversible) | `... down -v` then delete `data/compose` | database volume, blobs, public documents, backups in that dir |
| Delete private data, keep public research | Settings -> "Delete all private data" (phrase `DELETE ALL PRIVATE DATA` + password), or `POST /api/v1/settings/purge` | every `private` row, workspace jobs, private blobs, cache and model dirs, optionally backups |
| Forgotten password | there is no reset flow: restore a backup, or do a full reset | - |

Purge remnants (also listed in the UI): backups stored elsewhere, deleted tuples in PostgreSQL
files/WAL until `VACUUM FULL` or volume deletion, SSD/snapshot copies, the key files, copies
outside the app.

## 4. Backup and restore

Backups are `pg_dump` (custom format) + the encrypted private blobs + a manifest (format and app
version, Alembic revision, SHA-256 of every file), packed in a tar and encrypted with a
**separate backup key** (AES-256-GCM, chunked STREAM construction). The blob key is never in a
backup; keep both keys apart from the archives (for example on an offline USB drive).
Target: a manual backup weekly and before every upgrade, a restore drill once per development
session. No SLA.

```bash
cd backend
uv run python scripts/generate_blob_key.py /abs/path/wi-secrets/backup.key    # once
PGX="docker compose -f $(pwd)/../compose.yaml -f $(pwd)/../compose.demo.yaml exec -T postgres"
export WI_BLOB_DIR=../data/compose/blobs WI_BLOB_KEY_FILE=../secrets/blob.key
uv run python scripts/backup.py --pg-exec "$PGX" \
  --database-url "postgresql+psycopg://wi:PASSWORD@postgres:5432/wealth_intelligence" \
  --key-file /abs/path/wi-secrets/backup.key --output-dir /abs/path/backups
uv run python -m app.backup.cli verify /abs/path/backups/wi-backup-....wibk \
  --key-file /abs/path/wi-secrets/backup.key
```

With `--pg-exec`, `pg_dump`, `pg_restore` and the small metadata queries (`psql`) run inside the
database container, so the database never needs a host port. Without it the local client
binaries (>= 17) connect with the URL's host and port.

Restore goes into a **fresh, empty** database and an empty blob directory (do not migrate the
target first):

```bash
docker compose -f compose.yaml -f compose.demo.yaml exec -T postgres createdb -U wi wi_restore
cd backend
uv run python scripts/restore.py /abs/path/backups/wi-backup-....wibk --pg-exec "$PGX" \
  --database-url "postgresql+psycopg://wi:PASSWORD@postgres:5432/wi_restore" \
  --blob-dir ../data/compose/restored-blobs --key-file /abs/path/wi-secrets/backup.key
cd .. && docker compose -f compose.yaml -f compose.demo.yaml run --rm --no-deps \
  -e WI_DATABASE_URL="postgresql+psycopg://wi:PASSWORD@postgres:5432/wi_restore" migrate
```

To switch to the restored data, point `WI_POSTGRES_DB` and the blob directory at the restored
copies (or restore into a fresh install's empty database). Restore decrypts into a private temp
directory, verifies the manifest and every hash, checks that the Alembic revision is known and
that the target is empty, and only then runs `pg_restore --single-transaction` and writes the
blobs: a wrong key, a missing, tampered or truncated archive changes nothing. A warning
`blob_key_mismatch` means the current blob key is not the one the backup's blobs were encrypted
with.

### Drill (scripted, synthetic data)

```bash
UV="python -m uv" WI_DRILL_REPORT=docs/runbook/backup-restore-drill-log.md \
  scripts/backup_restore_drill.sh
```

The drill starts a throwaway Compose project (`wi-drill-<pid>`, API on `127.0.0.1:18000`),
loads the synthetic demo through the API, snapshots 22 read endpoints and fingerprints all
tables (row count + md5 of every row), backs up from the host, checks that a **wrong key** and a
**truncated archive** are refused and leave the target empty, restores into a fresh database,
migrates it, and then requires identical table fingerprints, identical blob hashes, blobs that
decrypt with the blob key, and identical API answers from a second API container running on the
restored database. It tears everything down afterwards (`WI_DRILL_KEEP=1` keeps it).

Latest recorded run: [backup-restore-drill-log.md](backup-restore-drill-log.md) (PASS).
Automated coverage of the same paths: `backend/tests/integration/test_backup_restore_purge.py`
(round trip, wrong key, tampering, non-empty target, purge) and
`backend/tests/unit/test_backup_*.py`.

## 5. Connectors

All connectors are optional, read-only and owner-initiated. Secrets go in `.env` or key files
outside the repo, database, blob directory and backups; they are masked in every log.

In Docker, `compose.yaml` passes the values from `.env` to `api` and `worker`. Settings that name a
folder or a file need a mount and an override file; `.env.example` lists them. The optional
research model settings are not passed either. `compose.demo.yaml` replaces the SEC, FRED and IBKR
values with synthetic or blank ones, whatever `.env` holds.

| Connector | Settings | Notes |
|---|---|---|
| SEC EDGAR (public filings, XBRL facts) | `WI_SEC_USER_AGENT="Wealth Intelligence personal research you@example.com"`, `WI_SEC_REQUESTS_PER_SECOND=2`, `WI_SEC_CACHE_TTL_SECONDS=3600` | SEC fair-access rules require a descriptive User-Agent with a contact e-mail; without it sync fails with `sec_user_agent_missing`. Stay well under 10 requests/s |
| FRED (macro series) | `WI_FRED_API_KEY` (free key from fred.stlouisfed.org) | Without a key macro sync is disabled (`fred_disabled`); a rejected key gives `fred_bad_api_key` |
| IBKR Flex Web Service | `WI_IBKR_FLEX_TOKEN_FILE` (preferred) or `WI_IBKR_FLEX_TOKEN`, `WI_IBKR_FLEX_QUERY_ID`, optional `WI_IBKR_FLEX_BASE_URL` (host must be an IBKR host), `WI_IBKR_FLEX_MAX_ATTEMPTS` | Create an **Activity** Flex Query (XML) in Client Portal and a Flex Web Service token, restricted to your IP if possible. The token is a URL parameter: keep it in a file and rotate it if exposed. Without these, upload the Activity Flex XML manually (`POST /imports/ibkr-flex`, Imports page). Sync runs in the worker, which needs internet egress (not in the base Compose stack) |
| USD/CRC reference rates and prices | CSV upload (`POST /market-data/import`) | Rates are CRC per USD with source and date. Automated BCCR access is deferred (WI-S04) |
| Optional research model | `WI_RESEARCH_LLM_ENABLED=true`, `WI_ANTHROPIC_API_KEY`, caps `WI_RESEARCH_LLM_MAX_INPUT_TOKENS`, `WI_RESEARCH_LLM_MAX_OUTPUT_TOKENS`, `WI_RESEARCH_LLM_DAILY_TOKEN_BUDGET` | Off by default. Receives only public evidence (ADR 006) |
| Offline replay (demo/CI only) | `WI_PUBLIC_REPLAY_DIR=<repo>/demo/public` | SEC/FRED answered from recorded synthetic files; nothing goes to the network |

**Retries (SEC and FRED).** Connection errors, broken replies and HTTP 429/5xx are tried again.
Refused hosts and redirects, a rejected key and too-large replies fail at once. Per provider:

| Setting | FRED (`WI_FRED_...`) | SEC (`WI_SEC_...`) | Meaning |
|---|---|---|---|
| `MAX_ATTEMPTS` | 3 (1 to 10) | 4 (1 to 10) | Requests in total; 1 turns retries off |
| `BACKOFF_SECONDS` | 2 (up to 90) | 1 (up to 300) | Wait after the first failure |
| `BACKOFF_MULTIPLIER` | 2 (1 to 10) | 2 (1 to 10) | How much longer each next wait is |
| `BACKOFF_MAX_SECONDS` | 30 (up to 90) | 60 (up to 300) | Longest wait; also caps the server's `Retry-After` |
| `RETRY_TIME_LIMIT_SECONDS` | 75 (up to 90) | 600 (up to 3600) | No retry starts later than this, and its HTTP timeout is cut to the time left. FRED: for a whole sync. SEC: for each document |

If the next wait would not fit in the time limit, the call fails right away. The first request always
gets its full HTTP timeout, so a call can end a little after the limit. Keep the FRED limit well below
the 120 seconds after which the web server gives up (`frontend/nginx.conf`).

Settings -> "Source freshness" shows the last success and the latest data date per source.

## 6. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| Upload fails with `blob_key_missing` / `blob_key_invalid` | No or bad `WI_BLOB_KEY_FILE`. Create it with `generate_blob_key.py`; it must be outside `WI_BLOB_DIR` |
| Upload fails with "The file exceeds the maximum allowed size" | Raise `WI_IMPORT_MAX_FILE_BYTES` in `.env` (default 15 MiB, at most 100 MiB) and recreate the containers |
| `403` on POST from the browser | Origin not allowed or missing CSRF token: open the UI on an origin listed in `WI_ALLOWED_ORIGINS`, log in again |
| `429` on login | Too many failed attempts; wait for `Retry-After` (in-memory, resets on API restart) |
| Session expires | 30 min idle / 12 h absolute by design (`WI_SESSION_IDLE_MINUTES`, `WI_SESSION_ABSOLUTE_HOURS`) |
| Import stays "Queued for parsing" | The worker is not running: `docker compose ps`, `docker compose logs worker` |
| Net worth or holdings marked Partial | Read the "Missing inputs" list: missing opening balance, stale/missing FX or price, unreviewed suspense items. For holdings, stale prices and rates are marked in the tables instead. Import the missing statement/rates or review transactions |
| Backup: `backup_key_missing` / `backup_key_unsafe` | Pass `--key-file` or set `WI_BACKUP_KEY_FILE`; it must differ from the blob key and live outside the backup and blob dirs |
| Backup: `pg_dump_failed` / `psql_failed` | Wrong `--pg-exec` (project name, compose files) or database name/user in `--database-url` |
| Restore: `restore_target_not_empty` | The target database has tables (do not migrate it first) or the blob dir has conflicting files |
| Restore: `backup_decryption_failed` | Wrong backup key, or the archive is truncated or tampered |
| SEC sync `sec_user_agent_missing`, FRED `fred_disabled` | Configure the connector (section 5) or use the offline replay |
| Integration tests hang on Windows | Testcontainers Ryuk: set `TESTCONTAINERS_RYUK_DISABLED=true`. If Docker itself hangs, WSL may be stuck: an administrator `Restart-Service WslService -Force`, or reboot |
| Port 8000/8080 in use | Set `WI_API_PORT` / `WI_WEB_PORT` in `.env` (always bound to 127.0.0.1) |

## 7. Finding entries damaged by categorization (issue #33)

Up to and including v0.1.0, a leg of a confirmed transfer or a share purchase could be given a
category, by hand or with "accept suggestions". That moved a leg that has to stay: transfer clearing
stopped netting to zero, or the shares left the ledger while the cost lot stayed open. New
attempts are refused, but entries changed before the upgrade stay as they are.
[`backend/scripts/ledger_checks.sql`](../../backend/scripts/ledger_checks.sql) finds them. It is a
single `SELECT` and changes nothing:

```bash
docker compose -f compose.yaml -f compose.demo.yaml exec -T postgres \
  psql -U wi -d wealth_intelligence < backend/scripts/ledger_checks.sql
```

No rows means nothing was found. Otherwise `check_name` is one of:

| Check | Meaning |
|---|---|
| `transfer_clearing_not_zero` | The account's balance (`actual`) should be 0: a confirmed transfer lost one leg |
| `confirmed_transfer_leg_moved` | `source_event_id` belongs to a confirmed transfer but its active entry no longer uses transfer clearing. Also catches pairs with both legs moved, where the balance is 0 again |
| `open_lots_differ_from_ledger` | Open lots (`expected`) and the ledger (`actual`) hold different quantities of `instrument_id`. Sales kept for review because their basis is unknown, and sales of zero-cost lots, also appear here and are not damage |

`GET /api/v1/transactions/review/{source_event_id}/lineage` lists every entry of a source event,
including the original that was reversed. There is no automatic repair. An entry can be put back
with a correction (`POST /api/v1/transactions/{entry_id}/corrections`) that repeats the postings
of the original; take a backup first (section 4).
