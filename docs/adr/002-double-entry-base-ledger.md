# ADR 002: Double-entry base ledger

- Status: Accepted (WI-02, WI-07, WI-08, WI-15)
- Date: 2026-12-26

## Context

A single "transactions" table cannot represent card repayments, transfers between own
accounts, cross-currency conversions, brokerage purchases or corrections without special
cases, and it cannot prove that the books balance. Reports (net worth, cash flow, savings) must
not double count a transfer or a card payment.

## Decision

* Every economic event becomes a **journal entry** (`private.journal_entry`) with two or more
  **postings** (`private.posting`), debit-positive and credit-negative, on accounts of type
  asset, liability, equity, income or expense (`app/ledger/domain.py`).
* Each workspace has one fixed **book currency** (USD by default). Each posting stores its native
  amount and its book amount. A posting in another currency must reference a recorded
  `market.fx_rate` dated on or before the entry date, and the book amount is rounded once to the
  book currency's minor unit (ADR 007).
* **Invariant**: `sum(amount_book) == 0` exactly for every posted entry. It is checked in Python
  before writing, by `private.assert_entry_balanced` after writing, and by a deferred constraint
  trigger at COMMIT. A rounding difference must be booked explicitly on a `rounding` account, at
  most one minor unit per converted posting.
* **Posted entries are immutable** (DB triggers). The only allowed change is the status-only
  transition `posted -> reversed`. Corrections are reversal plus replacement (ADR 004).
* **Idempotent posting**: an entry posted with an `idempotency_key` gets the id
  `uuid5(workspace, key)`. A retry with the same content returns the same entry; a retry with
  different content is a 409.
* Patterns: internal transfers (bank to card, bank to broker) go through `transfer` entries;
  card purchases are consumption; broker buys move cost from broker cash to broker security
  carrying accounts; dividends, interest, fees and withholding are income or expense legs
  (`app/portfolio/broker_journal.py`).

## Consequences

* Reports are sums over postings, so the balance sheet always balances and transfers net to zero
  (`tests/unit/test_ledger_domain.py` property tests, `tests/integration/test_ledger_invariants.py`).
* Security carrying accounts hold cost, not market value. Net worth therefore replaces them with
  market values from the valuation and never adds both (`app/portfolio/market_values.py`,
  `app/finance/networth.py`).
* Commissions are expensed in the ledger (MVP policy) and added to lot cost only in the
  economic FIFO analytics (`docs/calculations/README.md`).
* The owner has to understand that an "uncategorized" transaction sits on a suspense account
  until it is reviewed; cash flow reports that activity as `unclassified_*`, and the report is
  partial while it does not net to zero.
