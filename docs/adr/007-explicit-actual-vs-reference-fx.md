# ADR 007: Explicit actual vs reference FX

- Status: Accepted (WI-07, WI-10, WI-11, WI-12, WI-17)
- Date: 2026-12-26

## Context

The owner holds USD and CRC accounts. A colón expense can be valued at the rate the bank actually
applied, at a published reference rate on the transaction date, or at today's rate. Mixing these
silently makes reports inconsistent and hides currency effects.

## Decision

* **Convention**: a rate for `BASE/QUOTE` is QUOTE units per 1 BASE. `USD/CRC` is **CRC per
  USD**. Converting BASE to QUOTE multiplies; QUOTE to BASE divides by the *source* rate (no
  stored inverted rates). An inversion is labeled `inverted` with its source.
* **Two bases, never mixed** (`app/market_data/fx.py`): `reference` (published buy, sell, mid or
  reference rates, imported from CSV with source and date) and `actual` (the rate implied by an
  executed conversion, both legs known, recorded as an execution).
* **Book conversion** (ledger, ADR 002): a non-book-currency posting references one recorded
  rate on or before its date. That rate is immutable for the posting; reversals reuse the stored
  amounts.
* **Presentation conversion** (reports, `app/market_data/reference_fx.py`): a flow already in the book
  currency uses its stored book amount; everything else uses the reference rate on the posting
  date (flows) or on `as_of` (balances and valuations). The newest day
  comes first. On that day the kind decides, across every source: `reference` > `mid` > midpoint
  of same-source `buy`/`sell`. Ties go to the pair stored in the requested direction, then to the
  first source name. So a `reference` rate stored in the opposite direction beats a direct `mid`.
  The ledger selects a stored rate in the same order, without the midpoint.
* **As-of and staleness**: latest observation on or before the date, stale when older than
  `WI_FX_STALE_AFTER_DAYS` (5). Missing means `null` plus a reason, never zero and never a
  future rate.
* **Cross-currency transfers** are proposed only with both executed amounts, and the reference
  rate only gates plausibility; it is never booked.
* **Display switch**: the UI switches the report currency between USD and CRC; this never
  changes the books.

## Consequences

* A USD/CRC report and its round trip agree within the declared quantization
  (`tests/unit/test_fx_conversion.py` property tests).
* Currency effects end up in unrealized P&L and absolute gain; a separate currency attribution
  is deferred.
* Automated BCCR reference rates are deferred (WI-S04); the owner imports a rates CSV.
