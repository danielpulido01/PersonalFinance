# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). All data referenced here is synthetic.

## [Unreleased]

### Added

- Design system for the frontend, documented in `DESIGN.md`: tokens, a shared chart theme,
  self-hosted Archivo, an icon set and a responsive layout for every page.
- Coverage floor on Net worth and Portfolio value: one tile per balance or holding, laid when
  known, hatched when it needs checking and bare when missing.
- `PRODUCT.md`, and the Impeccable and frontend-design skills with Impeccable's design hook.

### Changed

- Report amounts and headline percentages show two decimals, with the exact value in the tooltip.
  A nonzero value that would round to zero is shown in full.
- The transaction lineage drawer is a modal dialog: it takes focus, closes with Escape and returns
  focus to the button that opened it.
- Unknown addresses show a real "Not found" page.
- Transactions that cannot be categorized (confirmed transfers, broker activity, split entries, moves
  to another account) show why instead of a category picker. They no longer say "Needs review", and
  "Uncategorized only" leaves them out.
- `compose.yaml` passes the documented settings from `.env` to the API and the worker. Before, most
  of them had no effect in Docker. `.env.example` lists the ones that need an override file.
- A FRED sync tries again after a connection error or a broken reply, up to twice. The number of
  retries, the waits and a time limit are now settings for FRED and SEC (`WI_FRED_*`, `WI_SEC_*`; see
  the runbook).
- API: the portfolio coverage and missing inputs are typed. A missing exchange rate is now
  `kind: "fx_rate"` with `currency_pair` and `date` in the portfolio responses too (it was `fx` with
  `pair` and `as_of`), and a finance missing input only has the fields of its kind.
- Holdings that use an old price or exchange rate are now `partial`, like net worth
  (`valuation-v2`). The total, the gain and the returns are unchanged, and the Investments page says
  that the value uses old prices or rates. Stored valuation runs keep their status.
- When several sources publish an exchange rate for the same day, an official `reference` rate now
  wins over a `mid` rate, and `mid` over the midpoint of `buy` and `sell`, whatever the source name.
  Reports and the ledger use the same rate. Converted amounts can change where sources overlap
  (`finance-v2`, `valuation-v3`, `portfolio-analytics-v3`). Stored valuation runs and posted entries
  keep their rate.

## [0.1.0] - 2026-12-26

First local release of the MVP (blueprint milestones M1-M8, issues WI-01 to WI-25).

### Added

- **Foundation**: reproducible monorepo (uv, pnpm, Docker Compose bound to 127.0.0.1, CI with
  lint, types, tests, OpenAPI drift check, E2E and gitleaks) (WI-01); whole logical schema in
  Alembic `0001` with ledger invariants (WI-02); single-owner auth with Argon2id, server-side
  sessions, CSRF/Origin checks, login throttling, encrypted blob storage and log redaction
  (WI-03).
- **Ingestion**: CSV/XLSX import profiles and validation (WI-04); import staging, stable IDs,
  fingerprints and duplicate review (WI-05); upload and preview UI (WI-06); IBKR Activity Flex XML
  adapter (WI-13) and read-only Flex Web Service client (WI-14); broker activity mapped to the
  ledger with lots and snapshots (WI-15).
- **Ledger and finance**: double-entry posting, reversals and corrections (WI-07); transfers and
  account reconciliation (WI-08); category rules and transaction review (WI-09); USD/CRC
  reference and executed FX (WI-10); cash-flow and net-worth services (WI-11); Overview with the
  USD/CRC currency switch (WI-12).
- **Portfolio**: instrument prices and as-of valuations (WI-16); allocation, contribution vs gain,
  TWR / Modified Dietz and FIFO P&L (WI-17); Investments dashboard (WI-18).
- **Research**: SEC submissions and XBRL facts (WI-19); FRED observations with vintages (WI-20);
  filing index and research view (WI-21); grounded, cited, public-only answers with abstention and
  an optional model (WI-22).
- **Evaluation and release**: seeded synthetic demo dataset and API-only demo ingest, offline
  SEC/FRED replay, research benchmark v1 (31 questions), performance measurements, release
  security suite and Playwright E2E smoke (WI-23); encrypted backup/restore, purge, raw-source
  retention and settings (WI-25).
- **Documentation and demo** (WI-24): ADRs 001-007, architecture, calculations, runbook and
  completed threat model; `compose.demo.yaml`; scripted backup/restore drill on the Compose stack
  (`scripts/backup_restore_drill.sh`) with a recorded PASS log; Playwright screenshots of every
  main page with synthetic data; README with quick start, 3-minute walkthrough, results and known
  limitations.

### Fixed

- Host-driven backup/restore with `--pg-exec` (Compose database without a host port) now reads
  the Alembic revision and checks the restore target through `psql` inside the container instead
  of connecting directly (WI-24).

### Known limitations

See the README "Known limitations" section and `docs/evaluation/results.md` (3 pinned research
benchmark failures; portfolio performance p95 above its 500 ms goal).

[0.1.0]: https://github.com/danielpulido01/PersonalFinance/releases/tag/v0.1.0
