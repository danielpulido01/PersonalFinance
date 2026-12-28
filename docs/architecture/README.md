# Architecture

Wealth Intelligence is a **modular monolith** (ADR 001): one FastAPI API and one worker that share
the Python package `backend/app`, one PostgreSQL 17 database with four schemas, and one React SPA.
Everything runs on the owner's computer through Docker Compose, bound to `127.0.0.1`.

## Containers and trust boundaries

```mermaid
flowchart LR
  subgraph Host["Owner's computer (loopback only)"]
    Browser["Browser<br/>React SPA"]
    subgraph Compose["Docker Compose"]
      FE["frontend<br/>nginx, 127.0.0.1:8080"]
      API["api<br/>FastAPI, 127.0.0.1:8000"]
      W["worker<br/>python -m app.jobs.worker"]
      M["migrate<br/>alembic upgrade head (one-shot)"]
      PG[("postgres 17<br/>internal network, no host port")]
    end
    Blobs[["Encrypted private blobs<br/>WI_BLOB_DIR"]]
    Pub[["Public filing documents<br/>WI_PUBLIC_BLOB_DIR"]]
    Keys[["Key files<br/>blob key, backup key, Flex token"]]
    Backups[["Encrypted backups<br/>WI_BACKUP_DIR"]]
  end
  SEC["SEC EDGAR"]
  FRED["FRED"]
  IBKR["IBKR Flex Web Service"]
  LLM["Optional model provider<br/>(off by default)"]

  Browser -->|/ and /api| FE
  FE -->|proxy /api| API
  API --> PG
  W --> PG
  M --> PG
  API --> Blobs
  W --> Blobs
  API --> Pub
  Keys -.read.-> API
  Keys -.read.-> W
  W --> Backups
  API -->|research sync, UA + rate limit| SEC
  API -->|research sync, owner key| FRED
  W -->|read-only Flex sync, pinned hosts| IBKR
  API -.public evidence only.-> LLM
```

The demo, CI and the research benchmark set `WI_PUBLIC_REPLAY_DIR`, so the SEC/FRED arrows are
answered from recorded synthetic files (`app/research/replay.py`) and nothing leaves the machine.
In the base Compose stack the worker is only on the internal `db` network; live IBKR sync needs
an egress network (TODO in `compose.yaml`).

## Module map (`backend/app`)

| Module | Owns | Key entry points |
|---|---|---|
| `core` | settings (`WI_*`), DB engine/session, error envelope, request-id middleware, JSON logging with redaction, Decimal money helpers, encrypted blob store, workspace scoping | `config.Settings`, `money`, `storage.BlobStore`, `workspaces.WorkspaceContext` |
| `auth` | single owner, Argon2id, server-side sessions, CSRF/Origin, login throttling | `service`, `deps.CurrentWorkspace` |
| `ingestion` | file validation, CSV/XLSX profiles, IBKR Activity Flex XML adapter, staging, fingerprints and duplicate classes, approval, Flex Web Service client and sync | `staging.parse_import_job`, `approval.approve_import`, `dedup`, `adapters/*` |
| `sources` | tables of uploaded files, import profiles, batches, staged rows and source events, and the import stages; `ingestion` writes them, and the modules above it read them | `models`, `enums` |
| `ledger` | double-entry domain, posting/reversal/corrections, transfers, statement reconciliation | `domain.DraftEntry`, `service.post_entry`, `transfers`, `reconciliation` |
| `tabular` | reading tabular files, shared by bank and market data imports: CSV records with limits, header lookup, cell parsers, error codes | `reader.read_csv_records`, `reader.RowReader`, `parsing` |
| `market_data` | USD/CRC reference and executed FX, instrument prices, as-of lookups | `fx.lookup_rate`/`convert`, `prices.lookup_price` |
| `portfolio` | instruments, broker journal patterns, lots, snapshot reconciliation, valuation, analytics (allocation, flows, gain, TWR / Modified Dietz, FIFO P&L) | `valuation.value_portfolio`, `analytics.performance.compute_performance` |
| `finance` | cash-flow and net-worth reports with the shared report envelope | `cashflow`, `networth`, `envelope` |
| `intelligence` | categorization: seed tree, merchant normalization, rules + keywords, review, evaluation | `categorization.engine` |
| `research` | SEC submissions + XBRL facts, filing index (Postgres FTS), FRED with vintages, grounded assistant, offline replay | `edgar`, `filings`, `fred`, `assistant.service` |
| `jobs` | Postgres job queue (`ops.job`), worker loop, handler registry | `queue`, `worker`, `worker.default_registry` |
| `backup` | encrypted backup/restore, purge, raw-source retention, CLI | `archive`, `cli`, `purge`, `retention` |
| `demo` | seeded synthetic dataset generator and API-only demo ingest | `generator`, `ingest.ingest_demo` |
| `api` | HTTP routes under `/api/v1` (one module per feature) | `router.api_v1` |

Frontend (`frontend/src`): `features/{auth,overview,transactions,imports,investments,research,settings}`,
`components/` (the app shell: layout, navigation), `shared/` (code that several features use:
`format/`, `ui/` with the currency switch, URL state, error texts), `api/` (fetch client with CSRF,
shared queries, the generated client in `generated/` and `schema.d.ts`). Decimal strings are
formatted by `shared/format/money.ts` and never converted to `number` for arithmetic.

## Database schemas

| Schema | Contents | Who reads it |
|---|---|---|
| `private` | owner account, sessions, workspace, accounts, journal entries and postings, source files, staged rows, source events, transfer matches, reconciliation checkpoints, categories and rules, instruments, broker events, lots, snapshots, valuation runs, audit events | API and worker; never research code |
| `market` | `fx_rate`, `fx_execution`, `instrument_price` (public reference data) | finance, portfolio |
| `research` | issuers, watchlist, filings, chunks, XBRL facts, macro series and vintages, research runs and citations | research |
| `ops` | `job` queue | worker, API |

Revision `0001` creates the whole logical schema and installs the ledger invariants (balanced
posted entries, immutable posted rows); later revisions add what features needed
(`backend/migrations/versions`).

## Data flow: statement import

```mermaid
sequenceDiagram
  autonumber
  participant UI as SPA (Imports)
  participant API
  participant Q as ops.job
  participant W as Worker
  participant DB as PostgreSQL
  participant B as Blob store
  UI->>API: POST /imports (file, account, profile) + CSRF
  API->>API: size, real type, safe XML / archive checks
  API->>B: encrypt + store (opaque id)
  API->>DB: source_file (UQ workspace+sha256), import batch
  API->>Q: enqueue import.parse (idempotency key)
  W->>Q: claim (FOR UPDATE SKIP LOCKED, lease)
  W->>B: decrypt
  W->>DB: staged rows: valid / invalid / duplicate / duplicate_candidate
  UI->>API: GET /imports/{id}/rows (preview)
  UI->>API: POST /imports/{id}/approve (row decisions, revision)
  API->>DB: one transaction: source events, balanced journal entries, transfer proposals, reconciliation checkpoints
  UI->>API: POST /transfers/{id}/confirm
  API->>DB: reversal + replacement (suspense -> transfer)
```

Broker files (`POST /imports/ibkr-flex` or the read-only Flex sync job) follow the same
staging -> review -> approval path; approval also writes broker events, FIFO lots and position /
cash snapshots, then reconciles them against the broker's reported positions and cash.

## Data flow: reports and research

```mermaid
flowchart LR
  L[(postings)] --> S[FinanceSnapshot / valuation inputs]
  FX[(market.fx_rate)] --> S
  PR[(market.instrument_price)] --> S
  SN[(position snapshots)] --> S
  S --> F["pure functions<br/>cash flow, net worth, valuation, performance"]
  F --> E["report envelope<br/>as_of, currency, version, coverage, missing_inputs, manifest hash"]
  E --> UI[Overview / Investments]

  Q[question] --> P[parser]
  P --> EV["evidence<br/>XBRL facts, FRED vintages, FTS chunks"]
  EV --> C[deterministic calculations]
  C --> T["template answer + citations<br/>or abstention"]
  EV -.optional, public only.-> LLM[model] -.validated JSON.-> T
```

Reports never read ORM objects inside the calculation: repositories load plain snapshots, the
pure functions compute, and the envelope records exactly which inputs were used
(`docs/calculations/README.md`).

## Cross-cutting conventions

* API: `/api/v1`, errors `{code, message, field, request_id}`, `X-Request-ID` on every response,
  `Cache-Control: no-store`, decimals as strings, dates ISO-8601.
* Every private query is scoped by the server-side workspace (`CurrentWorkspace.id`),
  backed by composite workspace foreign keys.
* Logs: JSON, request/job ids, codes and counts only; secrets redacted.
* Versioned policies travel with results: `ledger-2026.1`, `finance-v1`, `valuation-v1`,
  `portfolio-analytics-v2`, `fifo-2026.1`, `keywords-v1`, retrieval `r1:x1-c1500-o200`.
