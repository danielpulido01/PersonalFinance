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

## Privacy

Never commit `.env`, real statements, account numbers, balances, tokens or API keys. Logs carry
codes, counts, timestamps and opaque ids only (no query strings or bodies).
