# ADR 001: Modular monolith with a Postgres job queue

- Status: Accepted (WI-01, WI-02, WI-03)
- Date: 2026-12-26

## Context

One person runs the app on one computer and spends 10-15 hours a week on it. The domain
(ledger, imports, portfolio, research) needs strong transactional guarantees between modules:
approving an import posts journal entries, lots and snapshots atomically. Running separate
services would add network failure modes, a message broker and distributed transactions with no
benefit at this scale.

## Decision

* **One Python package** (`backend/app`) serves both the FastAPI API (`app.main:create_app`) and
  the worker (`python -m app.jobs.worker`). Same image, different command (`compose.yaml`).
* **One PostgreSQL database** with separate schemas: `private` (owner data), `market` (FX and
  prices), `research` (public SEC/FRED data), `ops` (jobs). The whole logical schema is created by
  Alembic revision `0001` (WI-02).
* **Modules own their invariants**: `app/ledger`, `app/ingestion`, `app/portfolio`,
  `app/market_data`, `app/finance`, `app/research`, `app/intelligence`, `app/backup`. Routes live
  in `app/api/*` and orchestrate one unit of work each; domain functions never commit.
* **Background work** runs from the `ops.job` table (`app/jobs/queue.py`): unique idempotency key,
  `SELECT ... FOR UPDATE SKIP LOCKED` claims, leases with heartbeat, the attempt number as a
  fencing token, exponential backoff, `dead_letter` after `max_attempts`. Jobs are at-least-once,
  so handlers are idempotent. The owner starts jobs in the MVP; nothing is periodic.
* **One React SPA** (`frontend/`) talks to `/api/v1` only, with types generated from the API's
  OpenAPI document.

## Consequences

* Import approval, posting and reconciliation share one database transaction: a failure rolls
  everything back (`tests/integration/test_import_staging.py`, `test_ledger_posting.py`).
* Concurrent workers cannot run the same job twice (`tests/integration/test_jobs_queue.py`).
* Module boundaries are enforced by import-linter, not by process isolation. The contracts in
  `backend/pyproject.toml` set the layer order; CI fails on an import against it. The only
  exceptions are the job handlers that the worker registers. The most important boundary,
  "research never touches private data", also has a dedicated test
  (`tests/unit/test_research_boundary.py`, see ADR 006).
* Scaling beyond one machine is out of scope; a hosted, multi-user version would need a new
  review (see the threat model).
