# Calculations

Every number the app shows comes from a pure, deterministic function over an input snapshot
(no network, no model). This page lists each metric as it is implemented, with its rounding,
FX and as-of policy and its known approximations. The source module is linked for each one; the
module docstrings are the authoritative detail.

## General rules

| Rule | Implementation |
|---|---|
| Number type | `decimal.Decimal` everywhere; `float` input is rejected, NaN/Infinity rejected (`app/core/money.py`) |
| Storage precision | money `NUMERIC(24,8)`; quantities, prices and rates `NUMERIC(28,12)`. Values that do not fit exactly are rejected, not rounded |
| Intermediate precision | decimal context with 38 significant digits, `ROUND_HALF_EVEN` |
| Converted amounts | quantized once to 8 dp (`ROUND_HALF_EVEN`) |
| Derived rates (inverse, midpoint, executed rate) | 12 dp, `ROUND_HALF_EVEN` |
| Book amounts | rounded once to the book currency's minor unit (USD 2 dp); any difference is an explicit `rounding` posting, at most one minor unit per converted posting |
| Ratios (weights, returns) | 10 dp (`RATIO_QUANTUM`); savings rate 4 dp |
| Presentation | 2 dp `ROUND_HALF_EVEN`, only at the output edge. The API sends decimal strings; the UI formats strings and never converts money to `number` |
| Unknown | `null` plus a reason, never zero. A total over partly unknown items sums the known values and is labeled `partial` |
| Sign (ledger) | debit-positive, credit-negative. Assets held > 0, liabilities owed < 0, income < 0, expense > 0 |
| Versioning | each result carries its policy version (`ledger-2026.1`, `finance-v2`, `valuation-v3`, `portfolio-analytics-v3`, `fifo-2026.1`) |

### Report envelope

Finance and portfolio reports return
`{as_of, report_currency, calculation_version, status, data_coverage, missing_inputs[],
input_manifest_hash, items[], totals}` (`app/finance/envelope.py`). `status` is `partial`
whenever anything is missing, stale or unreconciled, and a partial report is never styled as
complete. `input_manifest_hash` is a SHA-256 over the calculation version, the parameters and
the ids of every posting, account, rate and price used: same inputs, same hash.

Each entry of `missing_inputs` has a `kind`, which decides its other fields
(`app/core/missing_inputs.py`). A missing exchange rate is `fx_rate` with `currency_pair` and
`date` in every report. A count that is not known is left out, never 0. Valuation runs stored
before this shape are not rewritten; they are translated when read.

## FX (ADR 007)

`app/market_data/fx.py`, `app/market_data/reference_fx.py` (the converter every report uses),
`app/finance/conversion.py`.

* `BASE/QUOTE` rate = QUOTE per 1 BASE. **USD/CRC = CRC per USD.**
* `BASE -> QUOTE`: `amount x rate`. `QUOTE -> BASE`: `amount / rate` (division by the source
  rate; an inverse is derived and labeled, never stored).
* Same currency: factor 1, no observation needed.
* **Reference** rates and **actual** executed rates are separate bases and never mixed in one
  lookup. When several sources publish a rate for the newest day, `reference` wins over
  `mid`, and `mid` over the midpoint of same-source `buy`/`sell`; ties go to the pair stored in the
  requested direction, then to the first source name.
* **As-of**: latest observation with `rate_date <= date`; only the highest revision per
  `(pair, date, source, kind)` counts. Future observations are never used (`only_future`).
* **Stale**: `as_of - rate_date > WI_FX_STALE_AFTER_DAYS` (default 5 calendar days).
* **How far back rates are read** (`load_reference_fx`, for valuations
  `load_reference_fx_by_day`): cash flow, balances and valuations use the latest rate however old,
  so a sparse series is *stale*. Performance flows and FIFO trades read
  from 30 days before the period or the first trade, so an older rate is *missing* for them.
  Missing rates name a reason: `no_observation`, `only_future_observations` or
  `no_usable_observation` (for example a buy without its sell).
* **Round trip** with one rate `r`: `BASE -> QUOTE -> BASE` stays within
  `q/2 + q/(2r)`, `q = 1e-8` (`roundtrip_tolerance`, property-tested).
* **Book vs presentation**: a posting's book amount uses the immutable rate recorded at booking.
  A report in the book currency uses that stored amount; any other report currency uses the
  reference rate on the posting date (flows) or on `as_of` (balances, valuations).
* **Ledger selections** (the fallback rate of an opening anchor, the plausibility check of a
  cross-currency transfer) take one stored rate in the same order, without the midpoint, because that
  is not one stored rate.
* **Executed conversion**: gross rate = `quote amount / base amount`; the effective rate includes
  fees. Recorded as `actual` executions, never as reference rates.

## Ledger

`app/ledger/domain.py`.

* Entry valid when it has two or more nonzero postings, each in the account's currency, and
  `sum(amount_book) == 0` exactly.
* Book conversion: `amount_book = round(amount_native x rate_used, book minor unit)`, where the
  rate is a recorded `market.fx_rate` on or before the entry date.
* Reversal: negates the stored native and book amounts (no re-conversion), so it always balances.

## Personal finance

### Cash balance and net worth (`app/finance/networth.py`)

| Metric | Formula / rule |
|---|---|
| Account balance (per currency) | `sum(postings with effective_date <= as_of)`, posted and reversed entries both counted so corrections net out |
| Opening anchor | cash-like accounts (checking, savings, cash, card, loan, broker cash) need a booked opening balance on or before `as_of`; without it the movement sum is shown but `reporting_value = null` (`missing_opening_balance`) and the total is partial |
| Converted balance | native balance x reference rate as of `as_of` |
| Brokerage | `broker_security` carrying accounts are never added at cost. The holdings of the portfolio valuation (below) replace it, summed per account and price currency (`app/portfolio/market_values.py`). A holding without a price is listed in `missing_inputs`, never 0: the item is `market_value_unavailable` and the total partial. An account whose holdings were all sold is 0. Broker cash counts once, at its ledger balance |
| Stale price | the last price is used, the item is `stale_price` and the total partial. The holdings report is `partial` too (see Market value) |
| Suspense | included so the total matches the ledger, flagged `unreconciled` (report partial) |
| Transfer clearing | included, labeled `in_transit` |
| Debts | sum of signed liability balances (<= 0 when owed) |
| Net worth | assets + signed liabilities (can be negative) |

### Cash flow (`app/finance/cashflow.py`, `app/finance/classify.py`)

Only the classifying leg of each entry counts; the cash leg is the other side.

| Metric | Formula / rule |
|---|---|
| Operating income | `-sum(credits to operating-income accounts)`. Openings, transfers and investment proceeds are never income |
| Investment income | dividends and broker interest, reported separately |
| Realized gain/loss | separate, not cash income |
| Consumption | `consumption_gross` (expense debits) `- refunds` (expense credits). Card repayments, investment purchases and transfers are excluded |
| Fees, taxes | separate lines, never consumption |
| Eligible income | operating + investment income |
| Household savings | eligible income - consumption - fees - taxes (negative allowed) |
| Savings rate | savings / eligible income, 4 dp; `not_applicable` when eligible income <= 0 |
| Unclassified | suspense activity reported as `unclassified_inflows/outflows`; a non-zero net per (account, currency, bucket) makes consumption, savings and the report partial |
| Card timing | purchases are consumption on the purchase date; the later repayment is `card_repayments` (internal) |
| Missing FX | one posting without a rate makes its whole item `null` (conservative) and the totals partial |

### Reconciliation (`app/ingestion/reconciliation_math.py`)

* Statement check: `opening + booked statement movements = closing`.
* Ledger check: ledger balance at `period_end` = statement closing balance (only when the ledger
  is anchored before the period).
* Missing opening or closing: `unverified`, never `reconciled`; any nonzero difference:
  `discrepancy` with the amount.

### Transfers (`app/ledger/transfer_matching.py`, `app/ledger/transfers.py`)

* Candidate: an outflow and an inflow in two owner accounts, same absolute amount and currency,
  within 3 business days (Mon-Fri; holidays not excluded). A matching reference raises confidence.
* Events: bank/card statement rows and broker cash deposits/withdrawals, whichever side is imported
  first. Broker dividends, withholding tax, interest and fees are never candidates.
* A confirmed bank-broker transfer is internal for the household and still one external flow
  (contribution or withdrawal) for the portfolio.
* Cross-currency: only with both executed amounts, and a matching reference or an implied rate
  within 3 % of a recorded reference rate. The reference rate is never booked.
* Nothing is confirmed automatically; ambiguous candidates are flagged.

## Portfolio

### Position quantity and snapshot reconciliation (`app/portfolio/reconcile.py`)

`computed = opening quantity + signed executions` (no corporate actions are supported in the
MVP: an action blocks the instrument). Compared with the broker's reported end position; broker
cash ledger balance is compared with reported ending cash. Missing inputs: `unverified`.

### Market value (`app/portfolio/valuation.py`, ADR 005)

`market value = quantity x unadjusted close (latest <= as_of) x reference FX (as_of)`.
Quantity = latest broker snapshot `<= as_of` rolled forward by later posted movements. A broker
snapshot mark is used when more recent than the imported price (tie: imported price wins).
Stale after 5 calendar days (prices and FX). Missing price or FX: line value `null`, no `total`,
status `partial`. A stale price or rate is used, so the line and the `total` keep their value, and
the status is `partial` too. Runs stored under `valuation-v1` were `complete` in that case and keep
that status.

### Allocation (`app/portfolio/analytics/allocation.py`)

`weight = line value / sum of known line values` (securities and broker cash; cash is its own
line). Shorts and negative cash (margin) make the allocation unavailable. Unvalued lines are
excluded and listed; coverage is then partial. Weights are rounded independently and may not add
up to exactly 1.

### External flows (`app/portfolio/analytics/flows.py`)

The portfolio boundary is the set of broker cash and security accounts. An entry whose other legs
are only income/expense (dividends, fees, withholding, realized P&L) or other portfolio accounts
(trades, FX inside the broker) is **internal**. An entry with a leg on a balance-sheet account
outside the portfolio (bank, transfer clearing, opening equity) is an **external flow**: amount =
net of its broker cash legs, at the reference rate of the flow date. A security leg in an
external entry (in-kind transfer) has unknown value: the flow is unsupported and `null`.

A correction does not change contributions, withdrawals or the flow count: an entry and its
reversal on the same date cancel and are not flows. A reversal dated later, or of an entry before
the period, stays a dated flow (returns need it) but counts in the direction of the entry it
reverses, so undoing a deposit lowers contributions instead of adding a withdrawal.

### Gain and returns (`app/portfolio/analytics/returns.py`)

Timing convention: **flows happen at the end of their day**. A valuation as of `d` is the
post-flow value; the pre-flow value is `V(d) - F(d)`.

| Metric | Formula | Available when |
|---|---|---|
| Absolute gain | `V(end) - V(start) - sum(external flows in (start, end])` | every line valued at start and end (stale or not), all flow amounts known |
| Exact TWR | `prod(1 + r_i) - 1`, `r_i = (V(d_i) - F(d_i)) / V(d_{i-1}) - 1`, last sub-period ends at `V(end)` | every line valued with fresh inputs at start, end and every flow date, at most a bounded number of flow dates |
| Modified Dietz (approximation, always labeled) | `(V_end - V_start - sum F_i) / (V_start + sum w_i F_i)`, `w_i = (end - d_i) / (end - start)` in calendar days | denominator > 0 |

No interpolation and no daily approximation: if exact TWR cannot be computed it is unavailable
with a reason. Each sub-period also reports the cumulative return up to its end, compounded before
rounding; a sub-period without invested capital has neither return and is skipped in the TWR.
MWR/XIRR, volatility, drawdown and benchmarks are deferred (WI-S03).

### FIFO lots and P&L (`app/portfolio/lots.py`, `app/portfolio/analytics/fifo.py`)

* FIFO within account and instrument, oldest lot first; economic analytics only (no tax claims).
* Lot cost: gross cost + buy commission (the ledger expenses commissions; analytics allocate
  them). Net proceeds: gross proceeds - sell commission.
* Partial disposals take cost pro rata by quantity (8 dp, `ROUND_HALF_EVEN`); the slice that
  empties a lot takes exactly the remaining cost, so allocations add up to the lot cost.
* Every amount translated at the reference rate of its trade date (acquisition rate for cost,
  disposal rate for proceeds), so unrealized P&L includes currency effects.
* **Realized P&L** = net proceeds - allocated cost. **Unrealized P&L** = current market value -
  remaining basis, both in the report currency; the valued quantity must equal the FIFO quantity.
* Unknown basis (selling more than the imported lots, missing trade-date FX, a corporate action)
  makes the affected figure `null` (N/A) with a reason. Basis is never inferred.

## Categorization and research

* Categorization (`app/intelligence/categorization`): owner rules first (priority order), then
  built-in keywords (`keywords-v1`) over the normalized merchant; suggestions only, applied after
  review. Only bank and card rows can be categorized: broker activity is booked by its kind, and
  confirmed transfer legs stay on transfer clearing. Broker fees, dividends, interest and
  withholding tax cannot be changed by hand either: the broker's report states the kind, and the
  lock keeps tax and income figures reliable. Evaluation: synthetic time-ordered holdout and
  merchant holdout, per-category metrics.
* Research (`app/research/assistant/calculations.py`): differences, growth rates and ratios over
  cited XBRL facts or FRED observations, computed with `Decimal`, units normalized
  (e.g. millions). The model never computes a number.
* Percent change (`app/research/percent_change.py`, shared by the assistant and the macro API's
  `yoy_pct_change`): `(later - earlier) / |earlier| x 100`. The absolute base makes the sign follow
  the direction of the move when the base is negative, e.g. a yield spread: -2 to -1 is +50 %, -1 to
  -2 is -100 %. A zero or missing base gives `null`, never zero.

## Known approximations and gaps

* Transfer windows and staleness use calendar/business days without bank holidays or a market
  calendar.
* Exact TWR needs a valuation at every flow date; otherwise only the labeled Modified Dietz
  approximation is available. Currency attribution of P&L is not separated.
* Commissions are expensed in the ledger but capitalized in FIFO analytics: ledger realized P&L
  and analytics realized P&L can differ by the commissions.
* Corporate actions (splits, spin-offs, in-kind transfers) are not supported; they block the
  affected instrument instead of being guessed.
* Net worth and the holdings report can pick a different FX rate in one rare case: when the newest
  stored rate is unusable (a buy without its sell), net worth goes back to any older rate and labels
  it stale, while the valuation only looks 31 days further back and may report the rate missing.
* The status of the performance report does not look at the age of the rates of single flows and FIFO
  trades. A flow with a stale rate is only marked (`fx_stale`).
