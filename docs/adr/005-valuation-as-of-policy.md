# ADR 005: Valuation as-of policy

- Status: Accepted (WI-10, WI-16, WI-17, WI-11)
- Date: 2026-12-26

## Context

A valuation "as of" a date is only meaningful if every input (quantity, price, FX rate) is the
one known on that date. Using a later price, an adjusted close, or silently treating a missing
price as zero gives numbers that look precise and are wrong.

## Decision

Policy `valuation-v3` (`app/portfolio/valuation.py`, `app/market_data/prices.py`,
`app/market_data/fx.py`):

* **Quantity**: the latest broker position snapshot dated on or before `as_of`, rolled forward by
  posted ledger movements after it. Without a snapshot the ledger quantity is used and flagged
  `quantity_unverified`; a disagreement on the snapshot date is flagged `quantity_discrepancy`
  and the snapshot wins.
* **Price**: the latest *unadjusted* `close` dated on or before `as_of`, or the broker's
  snapshot mark when that is more recent (labeled `broker_snapshot`). Adjusted close is never
  used for holdings, and future observations are never used, even when nothing older exists.
* **FX**: the reference rate as of `as_of` (ADR 007).
* **Staleness**: an input older than the threshold (5 calendar days by default for prices and
  FX, configurable per request) is `stale`. No market calendar is assumed; the actual quote date
  is always reported. A stale input is used, and the report that uses it is `partial` (since
  `valuation-v2`; before, holdings stayed `complete` and only flagged the line).
* **Missing is never zero**: an unpriced line has `value = null` with a reason, totals sum only
  the known values and are labeled `partial`, and the coverage says what is missing.
* Every run records its policy version and an input manifest hash, and can be persisted as a
  `valuation_run` with its items.

## Consequences

* The demo shows both cases on purpose: SYNB is stale on 2026-03-31; SYNC has no price on
  2026-02-27 and is reported as missing (`tests/unit/test_valuation.py`,
  `frontend/e2e/smoke.spec.ts`).
* Exact TWR is only produced when complete, fresh valuations exist at start, end and every flow
  date; otherwise it is unavailable with a reason and Modified Dietz is offered as a labeled
  approximation (`docs/calculations/README.md`).
* A partial net worth or portfolio value can never be shown as complete in the UI.
