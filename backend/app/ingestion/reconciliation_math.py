"""Statement reconciliation arithmetic (blueprint section 4, step 7). Pure: no database access.

Sign convention: every amount here is in **ledger sign** (debit-positive): an asset balance held
is positive, a liability owed (card) is negative, a statement row's ``amount`` (> 0 = money into
the account) is its ledger movement. Statements report balances in their *natural* sign
(positive = money held for assets, owed for liabilities), converted by
:func:`ledger_signed_balance` - the same convention as account opening balances.

* **Statement check** (per import batch): ``opening + booked movements = closing``, where booked
  movements are every statement row that is in the ledger (posted rows, and duplicate rows
  skipped because the existing event is already booked). Fees, interest and all other statement
  rows count like any row. Rows that are not booked (rejected, invalid, not yet approved) are
  listed as ``unmatched_rows``.
* **Ledger check**: the ledger balance of the account at ``period_end`` (all posted entries,
  reversals included, so corrections net out) must equal the closing balance. It only applies
  when the ledger is anchored before ``period_start`` (earlier history, or the opening anchor).
* Missing opening or closing balance -> ``unverified`` (never ``reconciled``); a nonzero
  difference in either check -> ``discrepancy`` with the amount.

The database side is in :mod:`app.ingestion.reconciliation`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final

from app.ingestion.enums import ReconciliationStatus, StagedRowStatus
from app.ledger.enums import AccountType

#: Staged row statuses whose amount is in the ledger.
BOOKED_ROW_STATUSES: Final = frozenset({StagedRowStatus.POSTED, StagedRowStatus.SKIPPED})


def ledger_signed_balance(account_type: str, natural: Decimal) -> Decimal:
    """Natural-sign statement balance -> ledger sign (liabilities credit-negative)."""
    return -natural if account_type == AccountType.LIABILITY else natural


@dataclass(frozen=True)
class RowAmount:
    row_number: int
    status: str
    booked_date: date | None
    amount: Decimal | None


@dataclass(frozen=True)
class UnmatchedRow:
    row_number: int
    status: str
    booked_date: date | None
    amount: Decimal | None


@dataclass(frozen=True)
class StatementReconciliation:
    status: ReconciliationStatus
    basis: str  # "booked" (approved batch) or "statement_preview" (not yet approved)
    period_start: date | None
    period_end: date | None
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    statement_movement: Decimal | None
    booked_movement: Decimal
    expected_closing: Decimal | None
    difference: Decimal | None
    ledger_closing: Decimal | None = None
    ledger_difference: Decimal | None = None
    unmatched_rows: tuple[UnmatchedRow, ...] = ()
    missing_inputs: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        def s(v: Decimal | None) -> str | None:
            return None if v is None else format(v, "f")

        return {
            "status": self.status.value,
            "difference": s(self.difference),
            "ledger_difference": s(self.ledger_difference),
            "unmatched_rows": len(self.unmatched_rows),
            "missing_inputs": list(self.missing_inputs),
        }


def reconcile_statement(
    *,
    opening: Decimal | None,
    closing: Decimal | None,
    rows: Sequence[RowAmount],
    approved: bool,
    period_start: date | None = None,
    period_end: date | None = None,
    ledger_closing: Decimal | None = None,
    ledger_check_missing: str | None = None,
) -> StatementReconciliation:
    """Pure statement arithmetic (all values in ledger sign).

    ``approved=False`` previews the file itself: every row with an amount counts as a movement.
    ``ledger_closing`` is the ledger balance at ``period_end`` when the ledger check applies;
    ``ledger_check_missing`` names the input that prevents it; an approved statement is then
    ``unverified`` (or ``discrepancy`` if its own arithmetic fails), never ``reconciled``.
    """
    known = [r.amount for r in rows if r.amount is not None]
    statement_movement = sum(known, Decimal(0)) if len(known) == len(rows) else None
    if approved:
        booked = [r for r in rows if r.status in BOOKED_ROW_STATUSES and r.amount is not None]
        unmatched = tuple(
            UnmatchedRow(r.row_number, r.status, r.booked_date, r.amount)
            for r in rows
            if r.status not in BOOKED_ROW_STATUSES
        )
    else:
        booked = [r for r in rows if r.amount is not None]
        unmatched = tuple(
            UnmatchedRow(r.row_number, r.status, r.booked_date, r.amount)
            for r in rows
            if r.amount is None
        )
    booked_movement = sum((r.amount for r in booked if r.amount is not None), Decimal(0))
    missing = [
        name
        for name, value in (("opening_balance", opening), ("closing_balance", closing))
        if value is None
    ]
    expected = difference = ledger_difference = None
    if opening is not None:
        expected = opening + booked_movement
    if expected is not None and closing is not None:
        difference = closing - expected
    if ledger_closing is not None and closing is not None:
        ledger_difference = closing - ledger_closing
    if approved and ledger_check_missing and not missing:
        missing.append(ledger_check_missing)
    if opening is None or closing is None:
        status = ReconciliationStatus.UNVERIFIED
    elif not approved:
        status = ReconciliationStatus.PENDING
    elif difference != 0 or (ledger_difference is not None and ledger_difference != 0):
        status = ReconciliationStatus.DISCREPANCY
    elif ledger_check_missing:
        # The statement adds up, but the ledger could not be checked: never "reconciled".
        status = ReconciliationStatus.UNVERIFIED
    else:
        status = ReconciliationStatus.RECONCILED
    return StatementReconciliation(
        status=status,
        basis="booked" if approved else "statement_preview",
        period_start=period_start,
        period_end=period_end,
        opening_balance=opening,
        closing_balance=closing,
        statement_movement=statement_movement,
        booked_movement=booked_movement,
        expected_closing=expected,
        difference=difference,
        ledger_closing=ledger_closing,
        ledger_difference=ledger_difference,
        unmatched_rows=unmatched,
        missing_inputs=tuple(missing),
    )
