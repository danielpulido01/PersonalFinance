# Wealth Intelligence

Local-first personal finance, portfolio and public investment research. Private data stays on
your machine: the stack binds to `127.0.0.1` only and PostgreSQL is never published to the host.
All fixtures and demo data in this repository are **synthetic**.

- Spec: [docs/blueprint.md](docs/blueprint.md)
- Contributor/agent conventions: [CLAUDE.md](CLAUDE.md)

## Layout

```
backend/    FastAPI API + worker (one Python package `app`, uv project, Alembic in migrations/)
frontend/   React + TypeScript (Vite, TanStack Query, React Router)
scripts/    repo-level scripts (compose smoke test; later: bootstrap, backup, restore)
docs/       blueprint, ADRs, runbooks
compose.yaml, .env.example, .github/workflows/ci.yml
```

## Quick start (Docker Compose)

Requirements: Docker Desktop / Docker Engine with Compose v2.

```bash
cp .env.example .env          # then change WI_POSTGRES_PASSWORD (URL-safe characters)
docker compose up --build -d
curl http://127.0.0.1:8000/api/v1/health    # {"status":"ok","version":"0.1.0"}
# Web UI: http://127.0.0.1:8080  (proxies /api to the API container)
docker compose down           # stop (keeps the database volume)
docker compose down -v        # stop AND delete the database volume (irreversible)
```

Services: `postgres` (17-alpine, internal network, named volume `pgdata`, no host port),
`migrate` (one-shot `alembic upgrade head`; `api` and `worker` wait for it), `api` (uvicorn), `worker` (`python -m app.jobs.worker`, same image as `api`), `frontend` (nginx serving
the built SPA). Without a `.env`, Compose falls back to local-only placeholder credentials.

End-to-end check (what CI runs): `bash scripts/compose_smoke.sh`.

## Development without Docker

Backend (Python 3.12 via uv; on this project's Windows hosts uv is invoked as `python -m uv`):

```bash
cd backend
python -m uv sync
python -m uv run alembic upgrade head     # uses WI_DATABASE_URL
python -m uv run uvicorn app.main:create_app --factory --reload --port 8000
python -m uv run python -m app.jobs.worker
```

Database schema: `backend/migrations` (Alembic). Revision `0001` creates the whole logical schema
of blueprint section 3 (`private`, `market`, `research`, `ops`), seeds currencies USD/CRC and
installs the ledger invariants (balanced posted entries, immutable posted records). ORM models
live in each domain module (`app/*/models.py`) and are registered in `app/models.py`.

Settings read the repo-root `.env` (resolved from the package, so it works from `backend/`), then
a `.env` in the current directory, then process environment variables (highest priority).

Frontend (Node 22+, pnpm 10):

```bash
cd frontend
pnpm install
pnpm dev        # http://127.0.0.1:5173, proxies /api to http://127.0.0.1:8000
```

## Checks

```bash
# backend/
python -m uv run ruff check .
python -m uv run ruff format --check .
python -m uv run mypy app
python -m uv run pytest                     # unit + integration (Docker required for the latter)
python -m uv run pytest -m "not integration" # unit only

# frontend/
pnpm install --frozen-lockfile && pnpm lint && pnpm typecheck && pnpm test --run && pnpm build
```

Integration tests (`@pytest.mark.integration`) start one session-scoped `postgres:17-alpine`
container via testcontainers on a random host port. Without Docker they are skipped locally;
CI sets `WI_REQUIRE_DOCKER=1` so they fail instead. If the testcontainers Ryuk reaper misbehaves
on Windows, set `TESTCONTAINERS_RYUK_DISABLED=true` (the fixture stops its container itself).

## API types

```bash
cd backend && python -m uv run python scripts/export_openapi.py   # -> frontend/src/api/openapi.json
cd frontend && pnpm gen:api                                        # -> frontend/src/api/schema.d.ts
```

Commit both files whenever an API contract changes; CI fails if `openapi.json` is stale.

## API conventions

- All routes live under `/api/v1` (`app.api.router.api_v1`); feature modules include their
  router there.
- Errors always have the shape `{code, message, field, request_id}`; messages are sanitized.
- Every response carries `X-Request-ID`; API responses are `Cache-Control: no-store`.
- Decimals are JSON strings, dates ISO-8601. The frontend never converts money to `number`.
- Configuration is environment-driven with the `WI_` prefix (`app/core/config.py`).

## Backup, restore, purge and retention

Backups are a `pg_dump` (custom format) plus the private encrypted source blobs and a manifest
(format/app version, Alembic revision, size + SHA-256 of every file), packed into a tar and
encrypted with a **separate backup key** (AES-256-GCM, chunked STREAM construction: wrong key,
tampering, truncation and reordering all fail). The blob key is never inside a backup; keep both
keys apart from the archives (e.g. offline). Archives land in `WI_BACKUP_DIR`
(`wi-backup-<UTC time>-<id>.wibk`, owner-only permissions).

```bash
cd backend
python -m uv run python scripts/generate_blob_key.py /abs/path/wi-secrets/backup.key  # once
# Compose stack (the DB has no host port, so run pg tools inside its container):
python -m uv run python scripts/backup.py --pg-exec "docker compose exec -T postgres" \
    --key-file /abs/path/wi-secrets/backup.key --output-dir /abs/path/backups
python -m uv run python -m app.backup.cli verify /abs/path/backups/wi-backup-....wibk
# Restore drill: into a FRESH, EMPTY database (do not migrate it first) + empty blob dir.
docker compose exec -T postgres createdb -U wi wi_restore
python -m uv run python scripts/restore.py /abs/path/backups/wi-backup-....wibk \
    --pg-exec "docker compose exec -T postgres" \
    --database-url postgresql+psycopg://wi:...@postgres:5432/wi_restore --blob-dir /abs/path/restored-blobs
# then: alembic upgrade head against the restored database
```

Restore decrypts into a private temp directory, verifies the manifest and every hash, checks the
schema revision is known and the target is empty, and only then runs `pg_restore
--single-transaction` and writes blobs: a wrong key or a missing/tampered/truncated archive
changes nothing. Settings → "Create encrypted backup" (`POST /api/v1/settings/backup`) queues a
`settings.backup` job; the worker needs `pg_dump` >= 17 locally or `WI_BACKUP_PG_EXEC`
(the stock backend image has no PostgreSQL client yet, so in Compose prefer the host script).
Target: manual weekly backup, a restore drill per development session; no SLA.

**Purge** (Settings, `POST /api/v1/settings/purge`) needs the exact phrase
`DELETE ALL PRIVATE DATA` plus the owner password. In one transaction (using the
`app.allow_purge` bypass of the ledger immutability triggers) it deletes every row of the
`private` schema (owner, sessions, workspace, ledger, imports, portfolio, audit) and the
workspace's `ops.job` rows, then the private blobs, `WI_PRIVATE_CACHE_DIR`,
`WI_MODEL_ARTIFACT_DIR` and, only if requested, the archives in `WI_BACKUP_DIR`. Public
`research`/`market` data is kept. Remnants it cannot remove: backups elsewhere, deleted tuples in
PostgreSQL files/WAL until vacuumed (`VACUUM FULL` or drop the volume), unlinked-not-shredded
files on SSD/snapshots, the key files, and copies outside the app.

**Raw-source retention**: each import's `source_file.retention_until` = import date +
`WI_RAW_RETENTION_DAYS` (default 90; 0 keeps forever). The `retention.raw_sources` job (Settings →
"Run retention now", `POST /api/v1/settings/retention/run`) deletes expired blobs, keeps the
content hash, staged rows, events and entries, and records `source_file.raw_expired` audit events.
Deleting raw sources reduces future auditability (they can no longer be re-parsed or inspected).
Re-uploading the same bytes stores them again.

## Privacy

Never commit `.env`, real statements, account numbers, balances, tokens or API keys. Logs carry
codes, counts, timestamps and opaque ids only (no query strings or bodies).
