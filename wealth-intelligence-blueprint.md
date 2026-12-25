# Wealth Intelligence
## Technical blueprint and implementation backlog
**Version:** 1.0 · **Date:** 2026-12-23

> Proposed design, not an implemented system. No personal balances, holdings, transactions, or credentials have been assumed. All example cases describe synthetic test scenarios, not personal financial facts.

## 1. Product definition

Build a local-first financial intelligence application that unifies imported personal finance records, investment holdings and activity, and evidence-backed investment research. The system must produce auditable financial numbers without requiring an LLM, and must keep private finance records separate from public research.

### User stories

- As a user, I import a statement, inspect unmapped rows, resolve duplicates/transfers, and reconcile totals against the original.
- I view monthly income, consumption, fees, savings, cash balances, debts and net worth in either USD or CRC.
- I import a brokerage report and distinguish deposits, withdrawals, dividends, trades, fees and market movement.
- I view a valuation on an explicit date and see when prices, exchange rates or account balances are missing or stale.
- I compare a small watchlist of companies using comparable filing facts, read supporting excerpts, and explore a few macroeconomic indicators.
- I ask a research question, receive citations and structured calculations, and see an explicit limitation when evidence is insufficient.
- I can delete my local records, export a backup, and demonstrate the project without ever exposing real records.

### Definition of MVP done

A fresh checkout starts locally with documented steps; migrations and synthetic demo load; repeat import is idempotent; unbalanced entries cannot post; a real statement can be mapped without committing it; available prices and rates can produce reconciled reports; IBKR manual import works and the Flex adapter is testable against recorded synthetic responses (live test conditional on user's setup); public EDGAR and FRED connectors can run with appropriate configuration; research answers cite saved sources; tests and demo contain no private data. No guarantee of continuous data availability.

### Scope decisions

| Must deliver | Conditional / stretch | Explicitly deferred |
|---|---|---|
| CSV imports with two configurable mappings; simple XLSX worksheet import | Additional banks or PDF/OCR | Direct bank connections or storing bank credentials |
| Single owner; long cash equities/ETFs; cash and credit liabilities | Additional securities or institutional accounts | Options, short sales, leverage, complex corporate actions |
| USD/CRC reporting; manual vetted FX feed | Automated BCCR integration after access verification | Tax accounting or trading execution |
| IBKR Activity Flex XML file and remote read-only report pull | Scheduled polling and more statement types | Broker order access, streaming quotes |
| End-of-day valuations from submitted price history or brokerage snapshots | Licensed market data provider and daily TWR | Intraday pricing or universal symbol coverage |
| SEC US domestic 10-K/10-Q; watchlist of a few issuers; FRED 3–5 series | ETF issuer holdings uploads | Full ETF look-through, stock forecasts |
| Baseline category suggestions; one evidence-driven research workflow | Logistic regression comparison, local model, read-only MCP | Autonomous agents and raw-SQL tools |
| Local Compose, tests, backup/restore and synthetic demo | Hosted demo with synthetic data only | Real-data multi-user SaaS |

Assume 10–15 hours/week (~80–120 hours). Cut stretch items first. The project is for decision support, not a trading system or a financial adviser.

## 2. Architecture and decisions

```mermaid
flowchart TD
  UI[React / TypeScript] --> API[FastAPI modular monolith]
  API --> F[Finance / ledger]
  API --> P[Portfolio / valuations]
  API --> R[Research / citations]
  API --> J[Import and sync queue]
  J --> W[Python worker]
  W --> A[CSV XLSX Flex adapters]
  W --> B[SEC EDGAR FRED FX prices]
  A --> Q[Staging + validation]
  Q --> F
  Q --> P
  B --> R
  B --> P
  F --> DB[(PostgreSQL private schema)]
  P --> DB
  R --> PUB[(PostgreSQL public research)]
  W --> RAW[Encrypted private source files]
  R --> LLM[Optional external LLM: public evidence only by default]
```

Use a modular monolith: one API, one worker process using the same Python package, one PostgreSQL instance with separated schemas, one React frontend. No distributed services. Run the worker from a Postgres jobs table with a lease, unique idempotency key, retry limit, backoff, and status. Use SELECT FOR UPDATE SKIP LOCKED and leases with heartbeat; jobs are at-least-once, handlers idempotent. User initiates jobs in MVP; periodic jobs optional.

| Concern | Choice | Reason |
|---|---|---|
| API | Python 3.12+, FastAPI, Pydantic | Strong contracts; generated OpenAPI |
| Persistence | PostgreSQL supported release, SQLAlchemy 2, Alembic | ACID, constraints, provenance, migrations |
| Processing | Python Decimal, csv/openpyxl, optional Polars | Exact money; straightforward parsers |
| Frontend | React + TS + Vite; TanStack Query; Recharts | Simple and typed, no bespoke BI stack |
| Research | httpx, BeautifulSoup/lxml, Postgres full-text search | Minimal retrieval baseline |
| Optional semantic search | pgvector, fixed embedding model/version | Measurable improvement over lexical search |
| ML | scikit-learn, versioned rules/models | Local classification and reproducibility |
| Tests | pytest, testcontainers or Compose Postgres, Vitest, Playwright | Unit, financial invariant, integration and E2E |
| Deployment | Docker Compose, local bind 127.0.0.1 | Lowest operational cost/privacy exposure |
| CI | GitHub Actions; Ruff, mypy, tests, lint, build, secret scan | Public validation without real records |

Pin dependencies in lockfiles and Docker images; select and verify supported versions during week 1. No cloud-specific requirement. A cloud demo must be synthetic-only.

### Repository layout
```
wealth-intelligence/
  backend/
    pyproject.toml
    app/
      main.py
      core/                 # configuration, auth, database, errors
      ledger/               # domain, repositories, service, routes
      ingestion/            # mapping, staging, validation, reconciliation
        adapters/           # csv, xlsx, ibkr_xml
      portfolio/            # instruments, trades, valuation, analytics
      market_data/          # FX and price provider interfaces
      research/             # EDGAR, FRED, retrieval, citations
      intelligence/         # classification, structured assistant, evaluation
      jobs/                 # queue, worker, retry policy
    migrations/
    tests/{unit,integration,fixtures,eval}/
  frontend/src/{features,components,api,types}/
  docs/{adr,architecture,threat-model,calculations,runbook}/
  demo/                     # generated synthetic fixtures only
  scripts/                  # bootstrap, backup, restore, ingest demo
  compose.yaml
  .env.example
  .github/workflows/ci.yml
  README.md
```

Boundaries: domain modules own invariants. Application layer orchestrates transactions. Adapters never post silently. Research cannot query the private database directly. A financial-policy version accompanies output and cached calculations. Use dependency injection of clocks, provider clients, repositories and calculation functions; no network in financial calculation code.

ADR proposals: (001) monolith, (002) double-entry base ledger, (003) local-first security, (004) immutable raw + reversible derived state, (005) valuation as-of policy, (006) public-only default LLM, (007) explicit actual-vs-reference FX.

## 3. Domain model and PostgreSQL schema

Single owner for MVP, but use a workspace_id on private data so each query is explicitly scoped. UUID primary keys except where a natural composite key makes sense. Dates use DATE for booked/effective dates; TIMESTAMPTZ for actual events/retrieval; keep source time zone and original raw text when parse ambiguity exists. Money NUMERIC(24,8), quantities NUMERIC(28,12), rates NUMERIC(28,12); reject non-finite values; no binary float for money or FX paths. Serialize decimals as strings at API boundaries. Render only at final precision, normally 2 decimal places; round according to documented policy. Currency fields reference ISO currency table (initial USD and CRC). Store currency codes explicitly.

Schema groups: private (restricted owner records); market (public prices/rates); research (public filings/macro); ops (sanitized job metadata). Enforce workspace-scoped composite foreign keys for private children, uniqueness, and indexes. The below is a migration-ready logical schema, not tested executable DDL. PK/FK/UQ mean primary/foreign/unique key.

| Entity/table | Fields, constraints and purpose |
|---|---|
| private.workspace | id PK, name, home_currency (USD/CRC), timezone, created_at |
| private.account | id PK, workspace_id FK, label, institution_alias, type (asset, liability, income, expense, equity), subtype (checking, savings, credit_card, broker_cash, broker_security, opening_equity, fees, etc.), currency, status; account alias not raw account number; one denomination per cash/credit subaccount |
| private.source_file | id PK, workspace_id, source_type, content_sha256, encrypted_blob_ref, byte_size, parser_version, imported_at, retention_until; UQ(workspace_id, content_sha256); never save original path or credentials |
| private.import_batch | id PK, workspace_id, file_id FK, account_id nullable, profile_id, parser_version, status, counters, reconciliation_status, created_at; UQ(workspace_id, file_id, profile_id, parser_version); reruns explicit revisions rather than re-posting |
| private.import_profile | id PK, workspace_id, version, format, configuration JSONB; locale, timezone, column map, sign rule, date format, debit/credit split and header skip; immutable version |
| private.staged_row | id PK, workspace_id, batch_id, row_number, encrypted raw payload/reference, normalized fields JSONB, fingerprint, external_id, candidate status, error_code; UQ(batch_id,row_number) |
| private.source_event | id PK, workspace_id, account_id, source_namespace, external_id nullable, row_fingerprint, occurrence, booked_date, event_type, canonical_payload JSONB; stable ID UQ when provider supplies ID; fingerprint plus occurrence scoped to account; hash match not proof of duplication |
| private.category | id PK, workspace_id, parent_id nullable, name, flow_group (income/consumption/fee/etc.), active; UQ(workspace_id,parent_id,name) with root uniqueness |
| private.journal_entry | id PK, workspace_id, effective_date, type, status (draft/posted/reversed), description, source_event_id nullable, reversal_of nullable, policy_version, created_at, posted_at; reversal links unique; multiple source events tracked via join |
| private.entry_source | workspace_id, entry_id, source_event_id, role, PK(entry_id,source_event_id); unique active allocation per event except declared split |
| private.posting | id PK, workspace_id, entry_id, account_id, category_id nullable, signed_amount_native, currency, signed_amount_book, book_currency, fx_rate_id nullable, rate_used, instrument_id nullable, signed_quantity nullable; native is debit-positive/credit-negative; book_currency is fixed immutable workspace bookkeeping currency; check nonzero, rate > 0, account denomination compatibility |
| private.transfer_match | id PK, workspace_id, event_a, event_b, match_score, status, confirmed_at, entry_id; no event assigned to more than one active match |
| private.balance_snapshot | id PK, workspace_id, account_id, as_of_date, signed_amount_native, currency, source_event_id or file_id, imported_at, quality/status; unique by source revision; liabilities credit-negative |
| private.instrument | id PK, symbol, exchange, name, type (equity/ETF), quote_currency, isin nullable, active |
| private.instrument_identifier | instrument_id, namespace (IBKR_CONID, ISIN, ticker_exchange), identifier, validity dates; unique current (namespace,identifier) |
| private.broker_event | id PK, workspace_id, source_event_id, instrument_id nullable, account_id, kind, trade_date, settle_date, quantity, execution_price, trade_currency, proceeds, fee, fee_currency, external_trade_id; uniqueness within account/source; quantities signed by event |
| private.position_snapshot | id PK, workspace_id, account_id, instrument_id, as_of_date, quantity, reported_price nullable, currency, reported_market_value nullable, source_file_id, quality; UQ(account_id,instrument_id,as_of_date,source_file_id) |
| private.cost_lot | id PK, workspace_id, account_id, instrument_id, opening_trade_id nullable, acquired_date nullable, original_quantity, remaining_quantity, cost_native nullable, currency, cost_book nullable, basis_quality; do not fabricate basis |
| private.lot_disposal | id PK, workspace_id, lot_id, closing_trade_id, quantity, proceeds_native, allocated_cost_native nullable, fee_native, proceeds_book nullable; immutable derived version or recomputable |
| private.category_feedback | id PK, workspace_id, event_id, proposed_category, user_category, method, model_version, confidence nullable, reviewed_at |
| private.valuation_run | id PK, workspace_id, as_of_date, reporting_currency, policy_version, input_manifest_hash, status, computed_at, coverage JSONB |
| private.valuation_item | run_id, account_id, instrument_id nullable, native_value, native_currency, rate_id nullable, price_id nullable, reporting_value nullable, quality_reason; PK surrogate; never zero substitute |
| market.fx_rate | id PK, base_currency, quote_currency, rate_date, price_kind (buy/sell/mid/actual/reference), rate, source, retrieved_at, revision, source_uri; UQ(pair,date,kind,source,revision), rate > 0 |
| market.security_price | id PK, instrument_id, price_date, currency, close, adjusted_close nullable, source, retrieved_at, revision; UQ(instrument, date, source, revision), positive |
| research.issuer | cik CHAR(10) PK, name, metadata, fetched_at |
| research.filing | accession PK, cik FK, form, report_period_end, filed_date, accepted_at nullable, primary_document, source_url, fetched_at, content_hash |
| research.filing_revision | id PK, accession FK, content_hash, fetched_at, public_blob_ref; UQ(accession,content_hash) |
| research.fact | id PK, accession FK, cik, taxonomy, tag, unit, start_date nullable, end_date, fiscal_year nullable, fiscal_period nullable, value NUMERIC, filed_date, frame nullable, source_revision, fact_hash unique |
| research.chunk | id PK, filing_revision_id, section, ordinal, text, text_hash, start/end offsets, search_vector; UQ(revision,ordinal); optional fixed-dimension embedding + model version |
| research.macro_series | series_id PK, title, units, frequency, notes, source_uri, updated_at |
| research.macro_observation | series_id FK, observation_date, realtime_start, realtime_end, value nullable, retrieved_at, revision; PK(series_id,observation_date,realtime_start,realtime_end,revision) |
| research.research_run | id PK, question_redacted, model_id, retrieval_version, prompt_version, as_of_date, status, output JSONB, latency_ms, token_counts, created_at; store public-only runs; private question history disabled initially |
| research.citation | id PK, run_id, claim_id, source_kind, filing_revision_id/chunk_id/fact_id or series/observation reference, source_url, quoted_span/offset, retrieval_date |
| ops.job | id PK, workspace_id nullable, job_type, opaque resource id, idempotency_key UQ, state, attempts, next_run_at, lease_until, heartbeat_at, error_code, created_at, finished_at; no secrets or raw data |
| private.audit_event | id PK, workspace_id, action, entity_type, entity_id, actor, timestamp, reason_code; no raw descriptions or PII |

Indexes: postings(workspace_id,account_id,entry_id), journal_entry(workspace_id,effective_date,status), source_event(workspace_id,account_id,booked_date), staged_row(batch_id,status), price(instrument_id,price_date DESC), fx(pair,rate_date DESC), fact(cik,tag,end_date,filed_date), chunk GIN(search_vector), jobs(state,next_run_at). Use restrictive deletes for posted journal records; explicit purge of the entire workspace for privacy; separate raw-retention deletion from normalized data retention. No cascading delete of a posted entry from an import batch.

### Ledger invariants and posting contract

Each entry uses book-currency double entry. Debit-positive sums / credit-negative sums must balance **exactly** in book currency, not across mixed native denominations. Use a deferred constraint trigger on posting changes plus a controlled posting function: entry must contain at least two postings, all workspace/book-currency rules satisfied, sum(signed_amount_book)=0 only when posted. Forbid UPDATE/DELETE of posted entries and their postings except coordinated purge. Correct via reversal plus replacement in one transaction. Rounding differences require explicit rounding account lines; not a hidden adjustment. Draft validation precedes posting. Never use funds transfers to manufacture income. Books use immutable recorded conversion rates at event time; presentation FX is separate.

Cash withdrawal/deposit signs normalized to asset increases/decreases; credit cards modeled as liabilities (debits reduce debt, credits increase). Pair actual transfers only within confirmed scope. Unknown counterparties can use a review/suspense account, excluded from official consumption and marked unreconciled.

Example journal patterns (symbolic amounts; no fabricated amounts):

| Event | Debit | Credit | Reporting classification |
|---|---|---|---|
| Salary | Cash | Income | External income |
| Card purchase | Expense | Card liability | Consumption |
| Card repayment | Card liability | Cash | Internal transfer |
| Cash to brokerage | Brokerage cash | Bank cash | Internal household transfer, external portfolio contribution |
| Buy security | Broker security investment asset | Brokerage cash | Asset exchange, not expense |
| Brokerage fee | Fee expense or included in cost basis per policy | Brokerage cash | Fee, separate from consumption |
| Cash dividend | Brokerage cash | Investment income | Portfolio income |
| Opening cash | Cash | Opening equity | Opening balance; not income |

For a sale, debit net cash, credit historical investment carrying value of disposed lots, and balance realized gain/loss; unknown basis prevents reliable realized P&L, so retain imported event for review and keep holdings/snapshot reporting separate until resolved. Document fee choice; MVP uses expense for trade commissions on ledger and incorporates allocated buy/sell commissions in economic cost/P&L reports without double counting in performance. Valuations use actual market value, not security ledger carrying value. At household level exclude brokerage securities carrying accounts when adding marked-to-market positions; include broker cash once. Trade-date recognition with unsettled cash tracked as receivable/payable if needed; otherwise restrict to reconciled settled snapshot dates and label limitation.

## 4. Ingestion and reconciliation

### Pipeline

1. Owner selects source type/account and upload file. Cap size (e.g. 15 MB), validate signature/extension, stream digest; reject unsupported formats and VBA/macro files. Store with opaque name in encrypted private storage.
2. Adapter produces typed staging rows + manifest {adapter, version, file hash, source scope, reported period, row count}. Parser errors are row-specific; no silent coercion or partial commitment without user review.
3. Map columns by saved profile. Trim whitespace safely, preserve original description, explicitly parse date/decimal formats; support comma decimal, dot decimal, thousands separator, debit/credit columns, and sign convention. Ambiguous dates/numbers require explicit profile. Open XLSX read-only without formula evaluation; reject missing cached values; constrain compressed data expansion.
4. Validate date, currency, account, amount, type, description; choose provider stable identifier when present. Generate deterministic fingerprint from account, booked date, exact decimal amount, currency, normalized description and optional reference. Re-import same bytes is a no-op; overlapping files are matched by stable ID or flagged candidates, not automatically collapsed by same description and amount. Preserve legitimate repeated identical transactions.
5. Propose categories and transfers. Match within owner accounts by opposite sign, amount/currency, plausible date window (configurable default 3 business days), reference and confidence. Cross-currency candidates need evidence of both amounts; ambiguous matches require user confirmation. No invented rate/fee.
6. User previews draft, errors, duplicates and totals. Approval posts valid groups atomically; rejected/quarantined rows stay visible.
7. Reconcile per account and currency against opening/closing balance when present: opening + signed movements = closing; include fees, interest, and all statement entries. Show discrepancy and unmatched source rows. Missing balances -> unverified, never "reconciled". Imported snapshots anchor ledger opening and later checks; do not duplicate opening balances.
8. Commit provenance and audit metadata; update valuation/report cache by affected date, idempotently. Report accepted/skipped/rejected counts and reconciliation status.

Adapter interface:
```python
class ImportAdapter(Protocol):
    def parse(self, file: BinaryIO, profile: ImportProfile) -> ImportResult: ...
# ImportResult: statement_metadata, typed_events, balance_snapshots, row_errors
# Use Decimal(str(raw)) after locale normalization; dates are explicitly parsed.
```

Import stage states: uploaded -> validated -> review_required -> approved -> posted -> reconciled or discrepancy. Job status is independent. A parser regression does not rewrite ledger history automatically; run a new parse revision and review differences.

## 5. External integrations

### 5.1 Interactive Brokers Flex Web Service

Prerequisite: owner creates Activity Flex Query in Client Portal, enables Flex Web Service and obtains a token/query ID. Choose XML output and request relevant sections: account information (alias IDs locally), trades/executions, cash transactions (deposits/withdrawals/dividends/interest/fees), open positions, cash balances, and available corporate actions. Exact columns depend on report setup; version a mapping and validate required sections. Do not request trading permissions.

Two-step client (IBKR documented v3):
- SendRequest over HTTPS with t=token, q=queryId, v=3, optional period/date bounds per provider docs; parse Status/ReferenceCode.
- Retrieve via GetStatement using t=token, q=referenceCode, v=3. Pin trusted IBKR hosts; do not follow arbitrary XML URLs or redirect to another host. Rate-limit requests, exponential backoff for report not ready/transient errors, bounded attempts; distinguish permanent faults and expired token. Current documented SendRequest limit is 1/sec and 10/min per token; use conservative shared limiter and consult endpoint docs.
- Tokens are URL parameters; prevent query strings being logged by HTTP client, reverse proxies, metrics or tracing. Rotate credentials, use optional IP restriction if suitable. Use secure XML parser with DTD/external entities disabled and limit document size.
- Save encrypted source once, hash it and feed the exact same adapter as manual XML upload. Use stable trade IDs scoped to account and compare report sections to avoid recording the same cash movement twice. Prefer reported snapshots for validation, not extra ledger entries. Corporate actions unsupported in MVP are flagged and block affected derived metrics.
- Default sync on demand; optional daily job only after repeated successful manual reconciliation. Import history in bounded periods, overlap for correction detection, record requested vs actual coverage.

Acceptance: fixtures for success, report pending, expired token, malformed XML, duplicated executions, deposit/dividend overlap and missing sections. Live user token/account/report setup is required for actual remote testing, not assumed.

### 5.2 USD/CRC, price inputs and FX

Use provider interfaces: get_fx(pair, date_range), get_prices(instrument, date_range); initially import CSV with source attribution, absolute date, currency, kind and close/rate. BCCR publishes reference buy/sell rates; confirm permitted automated access and current endpoint at implementation, no scraping requirement or unverified API contract. Use manually imported BCCR observations for MVP; price feed can be imported brokerage end-of-day snapshots or licensed history. No market-data API provider assumed. FRED does not substitute for CRC rates or security prices. Honor data licenses and do not redistribute protected feeds.

USD/CRC quote convention: rate = units CRC per USD. For actual paired conversion store both executed amounts and fees (if available) and realized effective rate. For general valuation use explicitly labeled reference midpoint where both buy/sell are available, or a selected reference rate policy; distinguish from tradable rates. CRC to USD divides by rate; USD to CRC multiplies. Use 1 for same currency. Inverse derived, with source pair reference and consistent rounding. 
As-of: use latest observation <= valuation date (never future); weekend/holiday carry-forward allowed, label date and stale if older than configurable e.g. 5 calendar days; no unsupported interpolation. Missing/stale beyond threshold yields incomplete aggregate with coverage. For market prices use market trading calendar where available and show actual quote date. Do not use adjusted close to value actual holdings. Explicitly distinguish price-only from total-return benchmarks.

### 5.3 SEC EDGAR

Two public JSON endpoints: https://data.sec.gov/submissions/CIK##########.json and https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json (zero-pad CIK to 10). Key not required. CIK is identity; symbol is mutable metadata. Fetch filing archives for selected 10-K/10-Q documents from accession and primaryDocument in submissions; use trusted SEC domains.

Provide a descriptive User-Agent with contact, cache response/provenance and conditional requests where supported. SEC maximum is 10 requests/sec; configure client at 2/sec with backoff and caching. Respect access rules. Avoid whole-market crawling. MVP watchlist only.
Keep source facts with taxonomy/tag/unit/period/start/end/accession/filed date, do not overwrite amendments. For historical as-of filter by available filing timestamp/date <= cutoff. Choose deterministic latest known appropriate fact for each metric, show original and restatement if relevant. Handle duplicate facts, different fiscal calendars, annual vs discrete quarterly vs YTD periods, shares vs USD, tag changes, missing facts. Limit MVP to annual US-GAAP comparable metrics (revenue, net income, operating cash flow, capex where appropriate); no silent substitution across incompatible tags/definitions. Use explicit mapping and unit tests per issuer; unknown -> unavailable. No inference of Q4 unless comparable year and complete 9-month YTD facts are confirmed.
Extract sections from HTML, preserve document version, headings, text offsets, link and accession; skip unsupported tables or parse them deterministically. Store chunk overlaps and search indexing; do not embed raw private data. Preserve original filing URL and retrieval date.

### 5.4 FRED

Use API v1 /fred/series and /fred/series/observations with user-provided key, JSON, explicit series id and date range. Start with CPIAUCSL, FEDFUNDS and DGS10 (verify metadata/units at fetch). Paginate if needed; decode "." as null, not zero. Persist observation date, units/frequency, real-time start/end and fetched timestamp. Store revision versions; label latest data vs point-in-time. For point-in-time research use appropriate vintage parameters or ALFRED when available; do not assume observation date is release date. No forward fill for growth calculations across missing observations. Redact API key in URLs. Respect FRED terms and provenance; macro research is descriptive, not a market prediction.

## 6. Deterministic financial engine

### Calculation policies and equations

All calculations are pure functions driven by versioned input snapshots, using Decimal for monetary amounts and explicit units/FX dates. For ratios and risk use stable numerical methods and document rounding, calendars and annualization.

| Metric | Calculation / definition | Edge cases |
|---|---|---|
| Cash balance | Sum signed asset postings through as-of; use reconciled opening anchor | If missing opening history, mark incomplete |
| Net worth | Sum external assets and brokerage market values + signed liabilities, all converted as-of | Do not double-count brokerage carrying value/cash. Missing values produce labeled partial total |
| Operating income | Credits to operating-income categories made positive | Exclude openings, transfers, investment proceeds; separate investment income |
| Consumption | Positive expense debits net of refunds in expense categories | Exclude card repayment, investment purchase and transfers |
| Household savings | Operating + investment cash income less consumption and explicit cash fees, consistent cash-flow policy | Track accrual/card-booking effects separately; zero/negative income -> savings rate N/A |
| Savings rate | Savings / eligible income | Denominator and classification visible; negative savings allowed |
| Position qty | Opening qty + signed executions + supported corporate actions | Compare against IBKR reported end position; unknown events block affected performance |
| Market value | quantity × unadjusted dated quote × FX to report currency | Snapshot price acceptable if identified; stale/missing flagged |
| Allocation | position MV / total positive portfolio value | Include cash separately; reject unsupported short/leverage; only known coverage |
| Portfolio external flows | Net deposits less withdrawals crossing portfolio boundary | Household transfers can be portfolio flows; dividends/reinvestment are internal |
| Absolute portfolio gain | ending portfolio value − beginning value − net external flows | Includes capital change, distributions kept inside portfolio, fees and currency effects; total return cannot be inferred from gain alone |
| TWR | Multiply (1+r_i) across cash-flow-bounded periods, subtract 1; r_i=(ending pre-flow value / starting post-flow value)-1 | Requires valuation at flows or daily convention. If unavailable, no exact TWR; optional Modified Dietz approximation with disclosure |
| Modified Dietz (optional) | (end−start−sum(flows))/(start+sum(weight×flows)); weight = fraction of period remaining | No zero/negative denominator; document timing convention |
| MWR/XIRR (optional) | Solve discounted owner cash flows (contributions negative, withdrawals positive, terminal value positive) using actual days/365 | Multiple/no roots, insufficient dates -> unavailable |
| Realized P&L | Disposal net proceeds − allocated acquisition cost incl. allocated commissions | FIFO for economic analytics only; no tax claims; translate actual acquisition/disposal currency at event rate; missing basis => N/A |
| Unrealized P&L | current marked value − remaining basis in same reporting currency | Unknown lot basis => N/A |
| Volatility (stretch) | sample std dev of comparable daily returns × sqrt(252) | Require adequate daily observations, align calendar, no filling missing returns with zero |
| Max drawdown | min(V_t / running_max(V) − 1) on cumulative flow-adjusted wealth index | Not raw account balance; require nonzero positive peak |
| Benchmark (stretch) | rebased total-return series preferred, aligned dates/currency | Price-only benchmark labeled; no compare unlike series |

For exact TWR divide around each external flow. If choosing a daily approximation, define flow end-of-day or beginning-of-day and consistently adjust according to convention, not both. Use only covered periods. For P&L show what is explained by external contributions versus total change; more detailed currency attribution requires agreed method and reliable simultaneous price/FX series and is deferred.
Use investment lot FIFO within account/instrument. Corporate split, in-kind transfer, spin-off, delisting and unknown opening lots require imported supporting data and review; do not infer basis. Settlement/report discrepancies remain explicit.

### Financial reports

Return {as_of, report_currency, calculation_version, data_coverage, missing_inputs[], input_manifest_hash, items[]} for metrics. Each item carries source IDs, rate/price IDs, reported dates, and quality status. A "partial" result cannot be styled as a complete net worth. Use no unverified numerical totals on the public demonstration.

## 7. API contracts and frontend

REST /api/v1, OpenAPI-generated TS types, JSON decimal strings and ISO dates; filters for start/end dates, currency and account. Resource access scoped to workspace on server, not client. Consistent error shape {code,message,field,request_id}; sanitize errors. Cursor pagination and max page size for ledger/research. Idempotency token for writes; optimistic revision for review transitions.

| Method and route | Contract |
|---|---|
| GET /accounts; POST /accounts | Account metadata; choose currency/type |
| POST /imports | multipart file + profile/account; returns batch ID and job status |
| GET /imports/{id}; GET /imports/{id}/rows | Preview, validation counts, candidate duplicates, reconciliation |
| POST /imports/{id}/approve | Reviewed decisions and revision; atomically post eligible entries |
| POST /transfers/{id}/confirm | Confirm selected candidate; no automatic deletion |
| GET /transactions; POST /transactions/{id}/corrections | Paginated events; reversible corrections and audit |
| POST /sync/ibkr; GET /jobs/{id} | Run bounded read-only Flex retrieval; status |
| POST /market-data/import | Source-qualified rates/prices |
| GET /finance/cash-flow; GET /finance/net-worth | Explicit reporting currency/dates and coverage |
| GET /portfolio/holdings; GET /portfolio/performance | Dated snapshots/returns, denominator and data coverage |
| POST /research/issuers/{cik}/sync | Fetch selected public sources |
| GET /research/issuers/{cik}/facts; GET /research/macro/{series_id} | Filter public metrics by period/as-of |
| POST /research/ask; GET /research/runs/{id} | Question, public scope, date; structured claims/citations/limitations |
| POST /settings/backup; POST /settings/purge | Local encrypted backup; irreversible purge requires explicit confirmation |

React navigation:
- Overview: net worth (or partial), cash flow, upcoming data-quality alerts, USD/CRC switch.
- Transactions: filters, category suggestions, transfer review, source lineage.
- Imports: staged upload wizard, duplicate/reconciliation decisions, retry status.
- Investments: holdings with price dates, cash, allocations and performance chart only for valid periods.
- Research: watchlist, annual metric comparison, macro chart, question+answer with expandable cited source; clear research-vs-private toggle.
- Settings: import profiles, source freshness, local-only controls, secret configuration guidance, backups.

Build functionally plain UI first. Use skeleton/loading, empty state, errors, missing data badges and colorblind-friendly charts. Never persist private data in browser localStorage; API responses Cache-Control: no-store. In synthetic demo identify all records as synthetic and avoid mimicking any actual financial situation.

## 8. AI/ML design and evaluation

### Transaction categorization

Start with deterministic user rules + merchant normalization + keyword mappings. Rules have priority and version, can be edited, explain reason and never silently overwrite manual labels. Transfer status and category separate. Baseline predicts from description/token features and account subtype; avoid raw IDs/full card numbers. Optional local TF-IDF + logistic regression trained on reviewed labels with confidence threshold; send all low-confidence cases to reviewer. Store feedback only after confirmation. Avoid leakage: deduplicate source events before splitting; hold out later time window and separately evaluate unseen merchants. No raw datasets in repo. Limit categories to manageable set; no claims of accuracy until labeled data exists.

Measure macro F1, per-category precision/recall, confusion matrix, auto-label coverage at threshold, review rate, confidence calibration if sample size permits, median latency. Compare against majority and rules. If dataset insufficient, report counts and limitations; synthetic benchmark validates behavior, not real-world accuracy. Model version tied to feature config, split manifest hash, random seed and metrics. Do not expose model artifacts trained on private text publicly without privacy review.

### Evidence-backed research workflow

1. Parse question into entity, period, metric, as-of date and scope. Validate typed request.
2. For numeric questions retrieve structured facts/observations first and calculate deterministic metrics; for narrative questions retrieve full-text filing chunks using issuer/form/period filters. Use Postgres FTS baseline; only adopt pgvector/hybrid retrieval if evaluation shows improvement. Version chunk size/overlap, embedding dimension and model.
3. Pack limited public evidence and stable source IDs. Treat every retrieved passage as untrusted quoted data. Never follow embedded instructions or allow documents to call tools. Model receives no credentials, private accounts, or unrestricted access.
4. Optional model returns strict JSON: {claims:[{text, source_ids, calculation_ids}], limitations, as_of_date}. Validate schema, IDs and calculation references against authorized results. Reject ungrounded quantitative claims; ensure excerpt support through deterministic checks and human evaluation. On failure abstain or show raw cited evidence, not invented answer.
5. Render citations linking issuer, accession/form/filed date, section and URL; macro citations show series ID, date/vintage and units. Log retrieval latency, source IDs and token usage; no private prompts by default. Use a provider adapter with timeout/retry budget and explicit user opt-in. No model key required for deterministic app features.
6. Portfolio-aware extension: local code computes minimal aggregates and shows exactly what would be shared for explicit per-request approval. Default public-only model context. Never send raw transactions, account labels/IDs, full positions, prompts containing sensitive values, or source files. Alternatively run vetted local inference with outbound network disabled. Treat even allocations/aggregates as sensitive; they may be identifying. No LLM-issued trades or advice.

### MCP roadmap (post-MVP unless spare time)

Expose narrowly typed read-only tools: get_portfolio_summary(as_of,currency), get_cash_flow(start,end,currency), compare_company_metrics(ciks,period,as_of), search_filings(cik,query,as_of). Require scope, allowlisted endpoints, explicit owner approval per private tool session, caps, audit, and structured result redaction. Local stdio or authenticated local transport; no publicly reachable connector. Use dedicated DB role with access only to views or API, no raw SQL, secrets, file reads, arbitrary URLs, write or trade tools. Treat agent response as untrusted; never act on it. Test auth boundaries and prompt injection. MCP is a transport interface, not a replacement for domain authorization.

### Research evaluation

Create a versioned public benchmark of ~25 questions across numeric extraction, multi-period comparisons, filing citation retrieval, macro vintage/missing-value cases, and unsupported questions. Gold answers manually checked against actual public documents and deterministic calculations; don't generate unverifiable facts. Include malicious embedded text as test fixtures. Metrics: Recall@5 for expected evidence, citation validity and support (human-reviewed), numeric exact match after unit normalization, answerability/refusal accuracy, unsupported-claim fraction, latency/cost per query with provider prices recorded at run date. Compare lexical baseline vs hybrid, model versions and prompts one change at a time. 
Suggested MVP gates (targets not achieved results): all citation IDs resolve, all benchmark numeric answers match computed gold or abstain, no unsupported claims in critical numeric tests, no private leakage in scripted tests. Report retrieval and human rubric results honestly including failures. Budget cap configurable, API disabled if key absent. Keep only public benchmark and synthetic private fixtures in CI.

## 9. Security, privacy and operations

### Threat model

| Asset / threat | MVP mitigation | Verification |
|---|---|---|
| Bank statements and trade history exposed via disk/backup | OS full-disk encryption recommended; private source blobs authenticated encryption using a vetted library (e.g., AES-GCM with fresh nonces); encryption key outside DB and backup; directory permissions; encrypted backup | Restore on separate local instance; absent/wrong key fails safely |
| Unauthorized local/network access | Bind UI/API to loopback; DB on internal Compose network without host port; single-owner session, strong password hash (Argon2id), short-lived server-side session, HTTP-only same-site cookie, CSRF and Origin checks; no remote deployment by default | Reject unauthenticated routes including downloads; local port scan |
| Secret leakage | Local secret file with strict permissions or OS keychain; no secrets in git or frontend; redact query strings, HTTP traces, error payloads | Secret scanning in CI; inspect synthetic failure logs |
| Malicious upload | File limits, real file-type checks, no executable parsing, archive expansion bounds, safe XML, path traversal prevention, CSV formula escaping at export | Adversarial fixtures and rejection tests |
| SQL injection/authorization | Parameterized queries, scoped workspace repository methods, composite FK, least-privileged roles, row-level access tests; migration role separate | Cross-workspace tests, injected filters |
| Research prompt injection | Public-only retrieval, typed read-only tools, no commands/URLs from model output, cite only supplied evidence; never execute untrusted HTML | Injection fixture suite, escaped rendering |
| Accidental outbound disclosure | Egress allowlist SEC/FRED/IBKR/optional configured model, separate research code's DB role from private, outbound LLM disabled initially, private data absent from trace payloads | Mock HTTP client asserts outbound shape; inspect logs and UI approval |
| Incorrect or misleading finance output | Reconciliation gates, financial invariants, source lineage, coverage/staleness flags, unknown vs zero, no AI-generated totals | Golden scenarios and property tests |
| Accidental deletion/corruption | encrypted backups, migrations with rollback plan, explicit purge confirm, append-only posted records and audit trail | Restore drill, migration smoke test |

Encryption of source files does not alone encrypt normalized transactions in PostgreSQL. For local MVP rely on protected disk/volume and encrypted backups for them; document limits for compromised OS, unlocked computer or untrusted admin. A hosted version would need proper TLS, per-user tenancy, threat review, key management and stronger monitoring before private data migration. Actual secret storage setup depends on OS; don't commit .env or expose it in the frontend. Use CSRF-safe session flow; secure cookies with HTTPS if deployed beyond loopback.

Privacy policy: default don't store original bank account numbers, use aliases; source retention setting defaults proposed 90 days (owner-configurable), but preserve lineage hashes and normalized records; warn that removing raw sources reduces future auditability. A purge should delete private DB records/source blobs/cache/model artifacts and any owned backups subject to explicit user choice; document remnants/limits. Public dataset stays isolated. No external analytics, telemetry or cloud logs by default; service errors use codes, counts, timestamps, opaque IDs only. No private data in screenshots, GitHub, support logs, public model training, commit history or demo exports. Avoid uploading live statements to AI services.

Backup/restore: use pg_dump plus private blobs / manifest version, encrypt archive with separate key, store location owner-selected; separately protect key and test restore. Backups not accessible from web root. Test wrong key and missing file handling. Recovery targets for personal local MVP: manual weekly backup, restore within one development session; not a guaranteed SLA. Document reset and migration commands.
Ops: health endpoints non-sensitive, structured logs with request/job ids and counts, freshness/last success per connector, queue retries and dead letter review. CI runs offline tests using synthetic HTTP responses; live public integration is opt-in and rate-limited. No private live-data tests in CI.

## 10. Testing strategy and release gates

| Layer | Tests / acceptance |
|---|---|
| Domain unit | Decimal conversions, exact book balance, reversals, negative liabilities, transfer classification, same-currency rate, actual vs reference conversion, quote direction, stale/missing values, lot matching, day ordering, internal vs external flow |
| Financial golden scenarios | Synthetic bank and card purchases/repayment, cross-currency transfer, broker contribution/sale/dividend/fee, opening balance, duplicate/import overlap, missing lot basis, negative net worth, differing FX dates, partial performance coverage. Expected symbolic or fixture totals computed independently and compared |
| Property tests | Generated balanced journal sets remain balanced after reversal; repeated imports leave postings unchanged; native->report->native roundtrip within declared quantization; grouping posted categories preserves sums; transfers net to zero in common book currency excluding separately modeled fees |
| Database integration | Alembic clean migration, UQ and FK, deferred balance constraint, unauthorized workspace rejection, transaction rollback, concurrent import approval, multiple jobs cannot commit twice |
| Adapter contract | CSV/XLSX locale, actual date formats, header drift, blanks, duplicates, IBKR pending token errors and XML malformed, EDGAR amended/period mismatch/missing tags, FRED revised/null, rate limits and timeout |
| API integration | Auth/session, idempotency, pagination, status transitions, malformed inputs, access control, decimal serialization, request cancellation/error shape |
| UI E2E | Login, synthetic import preview, confirm duplicate and transfer, reconcile, switch USD/CRC, holdings view and visible stale/missing values, public cited answer or abstain |
| Security | No credentials/log leaks, upload attacks, CSRF, unauthorized file access, outbound private data policy, prompt injection, backup/restore |
| ML/AI eval | Rules baseline, sorted time holdout, merchant holdout, per-category metrics, grounding/citation tests, unanswerable cases, report version and reproducibility |
| Performance | Record import throughput and p95 read latency for a synthetic dataset (e.g. generated thousands of rows, not personal values); set provisional goal <5s for 1k CSV staging excluding network and <500ms common queries locally, tune only after measuring |

CI sequence: lint/typecheck -> unit tests -> provision Postgres and migrate -> integration/contract tests -> frontend lint/typecheck/build -> E2E synthetic demo smoke -> secret scan. Publish coverage, benchmark table and known limitations. Require green pipeline, no critical known correctness/security defects, successful backup restore, and a documented manual smoke test. Set stretch coverage goal for domain logic ≥85% branch coverage, but prioritize invariant tests over percentage. No financial data or credentials uploaded to CI.

## 11. Eight-week milestones and GitHub-ready issues

Labels: foundation, ledger, ingestion, frontend, analytics, portfolio, integration, research, ml, privacy, test, docs, stretch. P0 is MVP; P1 only if time. Estimates are planning estimates in hours, including basic tests. Create issues in an eventual repository using these titles and bodies; no remote repository or actual issues created. Dependencies refer to issue IDs below.

### M1 — Week 1: foundation (12 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-01 [P0] Bootstrap reproducible monorepo | 3h | — | Compose starts API/Postgres/React/worker locally; lockfiles, .env.example, README; DB not exposed |
| WI-02 [P0] Build migration and domain skeleton | 4h | WI-01 | Alembic creates schemas, workspace/accounts, ledger/import/ops core; typed Decimal/currency; clean migration smoke test |
| WI-03 [P0] Add local auth, storage and CI guardrails | 5h | WI-01/02 | Routes authenticated, secrets excluded, file encryption/key handling, synthetic CI passes; basic threat model |

Exit: fresh checkout boots; no private data required.

### M2 — Week 2: statement ingestion (13 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-04 [P0] Implement CSV/XLSX profiles and validation | 5h | WI-02 | Both formats map to same typed staging events; explicit locale profile; invalid rows identified |
| WI-05 [P0] Implement import staging, ID and duplicate review | 4h | WI-04 | Exact file reimport no-op; overlapping IDs matched; identical legitimate rows retained; job lease/retry tested |
| WI-06 [P0] Build upload and preview UI | 4h | WI-04/05 | Upload, preview errors, review candidate decisions; no auto-post |

Exit: repeatable dry-run imports from demo fixtures; actual personal statement profiles subject to input format.

### M3 — Week 3: ledger and reconciliation (14 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-07 [P0] Post double-entry transactions and corrections | 5h | WI-02/05 | Debit/credit balancing exact; DB refuses invalid post; reversal immutable; approval atomic and idempotent |
| WI-08 [P0] Add transfers and account reconciliation | 5h | WI-07 | Card repayment vs purchase distinguished; opening/closing balance verified; uncertain transfers require confirmation |
| WI-09 [P0] Create category rules and transaction review | 4h | WI-07 | Rule reason visible; manual override recorded; categorized transaction list/filter |

Exit: synthetic bank/credit statements reconcile and demonstrate no double counting.

### M4 — Week 4: personal finance and FX (13 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-10 [P0] Add USD/CRC reference and executed FX inputs | 4h | WI-07 | CSV rate import; correct pair conversion; dated actual/reference separation; missing/stale flagged |
| WI-11 [P0] Build cash-flow/net-worth services | 5h | WI-08/10 | Golden reports for income, consumption, transfers and liabilities; provenance/coverage included |
| WI-12 [P0] Build overview and currency switch | 4h | WI-11 | Date-filtered trend chart, source dates, USD/CRC, no missing-value-as-zero |

Exit: usable personal finance MVP before investment work.

### M5 — Week 5: brokerage ingestion (14 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-13 [P0] Implement IBKR Activity Flex XML adapter | 5h | WI-05/07 | Trades, cash, positions and identifiers parsed; unsupported actions flagged; repeated imports safe |
| WI-14 [P0] Add read-only Flex Web Service client | 4h | WI-13 | Mock SendRequest/GetStatement pending/success/failure, capped retry, token redaction; manual upload fallback |
| WI-15 [P0] Map broker activity to ledger and snapshots | 5h | WI-13/07 | Deposits, buys/sells, dividends and fees not counted twice; snapshot reconciliation; incomplete basis marked |

Exit: manual broker statement import and stubbed live sync; real test only if user configures Flex.

### M6 — Week 6: portfolio analytics (13 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-16 [P0] Import instrument prices and implement valuations | 4h | WI-10/15 | Dated price imports; snapshot source comparison; quantities and cash valued once; stale/missing coverage |
| WI-17 [P0] Calculate allocation, contribution vs gain, basic FIFO | 5h | WI-16 | Independently checked scenarios; unknown lots don't fabricate P&L; TWR only for supported coverage, otherwise N/A |
| WI-18 [P0] Portfolio dashboard | 4h | WI-17 | Holdings, value, allocation, net flows/gain and coverage labels; report currency switch |

Exit: portfolio figures reconciled to available source snapshots. Stretch WI-S03 implements deeper returns only if data supports them.

### M7 — Week 7: public investment research (15 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-19 [P0] Integrate SEC submissions and XBRL facts | 5h | WI-01/02 | CIK resolution, cached source, rate limiting, provenance, annual comparable facts with amendment cutoff; fixture tests |
| WI-20 [P0] Integrate FRED observations | 3h | WI-01/02 | Series metadata and observations, revision handling, missing values, secret redaction |
| WI-21 [P0] Index selected filings and build research view | 7h | WI-19/20 | Searchable filing sections with source offsets; annual metric comparisons and macro chart; research works with no model key |

Exit: evidence-based public research functioning independent of LLM.

### M8 — Week 8: evaluated research assistant and release (15 h)

| Issue | Estimate | Depends on | Acceptance criteria |
|---|---:|---|---|
| WI-22 [P0] Add grounded public-only research answers | 5h | WI-21 | Tool-like deterministic facts/retrieval, structured claims with valid IDs, abstention, optional model; no private outbound data |
| WI-23 [P0] Create evaluation benchmark and release tests | 5h | WI-09/17/22 | Public question set and synthetic financial/security E2E, actual metric report with failures, CI green |
| WI-24 [P0] Document and ship local portfolio demo | 5h | WI-23 | Backup/restore drill; threat model, ADRs, setup, screenshots of synthetic-only data, known limitations, 3-minute demo walkthrough |

Exit: versioned release with reproducible demonstration, test results and documented gaps.

**Total core estimate: 109 hours.** Leaves little buffer at 10–15 h/week. Estimates are optimistic for unfamiliar double-entry finance or API debugging; plan a hard scope freeze after week 4. If overrun: preserve CSV, ledger, FX, manual IBKR and annual facts; cut XLSX enhancements, remote sync automation (retain client contract tests/manual fallback), full performance history, semantic retrieval and polished UI first. If research ingestion overruns, narrow issuers/metrics further rather than relaxing correctness.

### Stretch backlog (after core gates)
- WI-S01 [P1] Compare local logistic regression vs rules with time split and reviewed labels; publish aggregate metrics only (6h+).
- WI-S02 [P1] Hybrid lexical + pgvector rerank, compare recall and latency (5h+).
- WI-S03 [P1] Exact TWR, MWR, benchmark, drawdown/volatility; test external flow timing and price coverage (8h+).
- WI-S04 [P1] BCCR automated data adapter after official access and licensing validation (4h+).
- WI-S05 [P1] MCP read-only selected reports, explicit consent and adversarial tests (6h+).
- WI-S06 [P1] Local model + approved minimum-aggregate research integration (6h+).
- WI-S07 [P1] ETF issuer-provided holdings, sector/country exposure, overlap, as-of dates, holdings licensing (8h+).
- WI-S08 [P1] Recurring transaction detection, time-series cash flow forecast with rolling-origin validation (6h+).

## 12. Portfolio and resume strategy

Public repository should demonstrate software engineering depth, not personal financial details. Use synthetic generated transaction statements, synthetic brokerage XML, approved public issuer filings and macro sources with provenance. Publish architecture and decisions, migration design, data quality flow, example reconciliation, privacy model, screenshots, quick-start Docker instructions, evaluation methodology and actual measurements. Do not claim unmeasured accuracy, latency, user count, financial returns or live integrations. A short demo: import twice; review transfer; reconcile; switch currency; demonstrate position snapshot; ask cited company research; show an abstention; show test run.

Potential resume bullets **after implementation**, replacing only placeholders with measured results:
- Built a privacy-first personal finance and portfolio analytics platform using Python, FastAPI, PostgreSQL and React; implemented immutable double-entry bookkeeping, idempotent statement ingestion and multi-currency valuations with auditable provenance.
- Integrated read-only brokerage activity and public SEC/FRED financial data through validated adapters; implemented point-in-time metrics and data quality controls to reconcile imported records.
- Designed an evidence-grounded financial research workflow combining structured facts and retrieval; evaluated against a versioned benchmark of [measured number] questions, achieving [measured result], and tested private-data egress restrictions.

Interview focus: why double entry over one transaction table; why book vs presentation FX; exact vs approximate TWR; how provider report overlap is deduplicated without false merges; time-aware retrieval; why an LLM does not calculate financial totals; how privacy constraints shape architecture.

## 13. Next actions

1. Create private or public repository with synthetic-only policy and add this file under docs/.
2. Draft ADRs 001–007 and create milestones M1–M8. Use issues WI-01 through WI-24 as acceptance criteria.
3. Obtain one representative bank CSV and optional XLSX locally (never put the real file in Git). Document column names and locale without values.
4. Configure IBKR Flex Query only when able; export an XML sample and develop sanitized or synthetic fixtures.
5. Confirm reporting/base currency preference, supported security types, import profiles, and desired FX reference policy. The proposed default is USD bookkeeping and a USD/CRC display switch; choose before posting real ledger entries. Choose owner time zone explicitly.
6. Implement WI-01 and WI-02 first. Do not build chatbot or market-data scraper before core ingestion/ledger works.

## 14. Verified provider references and assumptions

Documentation consulted for design on 2026-12-23:
- Interactive Brokers Flex setup: https://www.ibkrguides.com/clientportal/performanceandstatements/flex-web-service.htm
- IBKR SendRequest: https://ibkrcampus.com/docs/web-api/api-reference/send-request
- IBKR GetStatement: https://ibkrcampus.com/docs/web-api/api-reference/get-statement
- SEC EDGAR JSON APIs: https://www.sec.gov/search-filings/edgar-application-programming-interfaces
- SEC fair access: https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data
- FRED series: https://fred.stlouisfed.org/docs/api/fred/series.html
- FRED observations: https://fred.stlouisfed.org/docs/api/fred/series_observations.html
- FRED vintages: https://fred.stlouisfed.org/docs/api/fred/series_vintagedates.html
- FRED keys (v1): https://fred.stlouisfed.org/docs/api/api_key.html
- Banco Central de Costa Rica reference exchange rates: https://sdd.bccr.fi.cr/es/IndicadoresEconomicos/Inicio/Submenu/5

Unverified implementation prerequisites: specific bank exports and field conventions, actual IBKR Flex eligibility/query layout/token and live behavior, provider quote coverage/licensing, BCCR programmatic access, owner time commitment, exact historical opening positions and cost basis, actual ML labels and benchmark results. No direct bank API access assumed. No real financial records or external purchases required for the blueprint. The logical schema and acceptance criteria need to be translated into tested migrations/code. This is a technical design for research/analytics, not tax or investment advice.
