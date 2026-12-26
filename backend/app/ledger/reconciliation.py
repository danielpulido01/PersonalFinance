"""Statement reconciliation per account and currency (blueprint section 4, step 7).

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

Opening anchor: statement balances are persisted as ``private.balance_snapshot`` rows (dated
ones; ``source_file_id`` provenance). When an approved statement is the first ledger history of
its account, its opening balance is booked once against Opening balance equity, dated the day
before ``period_start`` (idempotency key ``opening:<account>``). Later statements are checked
against the ledger instead, so an opening balance is never booked twice.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.models import Workspace
from app.ingestion.contracts import ImportResult
from app.ingestion.enums import (
    ImportStage,
    ReconciliationStatus,
    StagedRowStatus,
    can_transition,
)
from app.ingestion.models import ImportBatch, StagedRow
from app.ledger.domain import LedgerError
from app.ledger.enums import AccountType, EntryStatus
from app.ledger.models import Account, BalanceSnapshot, JournalEntry, Posting
from app.ledger.service import audit, entry_id_for_key, post_opening_balance
from app.market_data.models import FxRate

STATEMENT_BALANCES_KEY: Final = "statement_balances"
RECONCILIATION_KEY: Final = "reconciliation"
POSTED_STAGES: Final = frozenset(
    {ImportStage.POSTED, ImportStage.RECONCILED, ImportStage.DISCREPANCY}
)
#: Staged row statuses whose amount is in the ledger.
BOOKED_ROW_STATUSES: Final = frozenset({StagedRowStatus.POSTED, StagedRowStatus.SKIPPED})


def ledger_signed_balance(account_type: str, natural: Decimal) -> Decimal:
    """Natural-sign statement balance -> ledger sign (liabilities credit-negative)."""
    return -natural if account_type == AccountType.LIABILITY else natural


# --------------------------------------------------------------------------- pure arithmetic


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
    ``ledger_check_missing`` names the input that prevents it.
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


# --------------------------------------------------------------------------- persistence (parse)


def statement_balances(account: Account, result: ImportResult) -> dict[str, Any]:
    """Opening/closing statement balances (ledger sign) for ``import_batch.counters``."""
    out: dict[str, Any] = {}
    for snap in result.balance_snapshots:
        if snap.kind not in ("opening", "closing") or snap.kind in out:
            continue
        if account.currency is not None and snap.currency != account.currency:
            continue
        signed = ledger_signed_balance(account.type, snap.amount)
        out[snap.kind] = {
            "amount": format(signed, "f"),
            "as_of": snap.as_of.isoformat() if snap.as_of else None,
            "currency": snap.currency,
        }
    return out


def persist_statement_balances(
    session: Session, batch: ImportBatch, account: Account, result: ImportResult
) -> dict[str, Any]:
    """Store dated statement balances as ``balance_snapshot`` rows; return the counters entry.

    Re-parsing the same file (another profile) does not duplicate snapshots (unique per file,
    account, currency, date and kind).
    """
    balances = statement_balances(account, result)
    for kind, item in balances.items():
        if item["as_of"] is None:
            continue  # undated: kept on the batch only (balance_snapshot needs a date)
        session.execute(
            insert(BalanceSnapshot)
            .values(
                workspace_id=batch.workspace_id,
                account_id=account.id,
                as_of_date=date.fromisoformat(item["as_of"]),
                kind=kind,
                signed_amount_native=Decimal(item["amount"]),
                currency=item["currency"],
                source_file_id=batch.file_id,
                quality="reported",
            )
            .on_conflict_do_nothing()
        )
    return balances


def has_statement_balances(balances: dict[str, Any]) -> bool:
    return "opening" in balances and "closing" in balances


# --------------------------------------------------------------------------- ledger queries


def ledger_balance(
    session: Session,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    on_or_before: date | None = None,
    before: date | None = None,
) -> Decimal:
    """Native ledger balance of an account (posted + reversed entries, so corrections net)."""
    stmt = (
        select(func.coalesce(func.sum(Posting.signed_amount_native), 0))
        .join(
            JournalEntry,
            (JournalEntry.workspace_id == Posting.workspace_id)
            & (JournalEntry.id == Posting.entry_id),
        )
        .where(
            Posting.workspace_id == workspace_id,
            Posting.account_id == account_id,
            JournalEntry.status.in_([EntryStatus.POSTED, EntryStatus.REVERSED]),
        )
    )
    if on_or_before is not None:
        stmt = stmt.where(JournalEntry.effective_date <= on_or_before)
    if before is not None:
        stmt = stmt.where(JournalEntry.effective_date < before)
    return Decimal(session.scalar(stmt) or 0)


def _has_history_before(
    session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID, day: date
) -> bool:
    found = session.scalar(
        select(Posting.id)
        .join(
            JournalEntry,
            (JournalEntry.workspace_id == Posting.workspace_id)
            & (JournalEntry.id == Posting.entry_id),
        )
        .where(
            Posting.workspace_id == workspace_id,
            Posting.account_id == account_id,
            JournalEntry.status.in_([EntryStatus.POSTED, EntryStatus.REVERSED]),
            JournalEntry.effective_date < day,
        )
        .limit(1)
    )
    return found is not None


# --------------------------------------------------------------------------- batch reconciliation


@dataclass(frozen=True)
class _BatchInputs:
    opening: Decimal | None
    closing: Decimal | None
    period_start: date | None
    period_end: date | None
    rows: list[RowAmount] = field(default_factory=list)


def _batch_inputs(session: Session, batch: ImportBatch) -> _BatchInputs:
    balances = batch.counters.get(STATEMENT_BALANCES_KEY) or {}
    opening = balances.get("opening")
    closing = balances.get("closing")
    staged = session.scalars(
        select(StagedRow)
        .where(StagedRow.workspace_id == batch.workspace_id, StagedRow.batch_id == batch.id)
        .order_by(StagedRow.row_number)
    )
    rows = []
    for r in staged:
        n = r.normalized
        amount = n.get("amount")
        booked = n.get("booked_date")
        rows.append(
            RowAmount(
                row_number=r.row_number,
                status=r.status,
                booked_date=date.fromisoformat(booked) if booked else None,
                amount=Decimal(str(amount)) if amount is not None else None,
            )
        )

    def day(item: dict[str, Any] | None, counter: str) -> date | None:
        value = (item or {}).get("as_of") or batch.counters.get(counter)
        return date.fromisoformat(value) if value else None

    dates = [r.booked_date for r in rows if r.booked_date is not None]
    start = day(opening, "period_start") or (min(dates) if dates else None)
    end = day(closing, "period_end") or (max(dates) if dates else None)
    return _BatchInputs(
        opening=Decimal(opening["amount"]) if opening else None,
        closing=Decimal(closing["amount"]) if closing else None,
        period_start=start,
        period_end=end,
        rows=rows,
    )


def compute_batch_reconciliation(session: Session, batch: ImportBatch) -> StatementReconciliation:
    """Read-only reconciliation of one import batch against its statement balances."""
    inputs = _batch_inputs(session, batch)
    approved = batch.status in POSTED_STAGES
    if batch.status == ImportStage.UPLOADED:  # not parsed yet: balances unknown so far
        return replace(
            reconcile_statement(opening=None, closing=None, rows=[], approved=False),
            status=ReconciliationStatus.PENDING,
        )
    ledger_closing: Decimal | None = None
    ledger_missing: str | None = None
    if approved and batch.account_id is not None and inputs.opening is not None:
        if inputs.period_start is None or inputs.period_end is None:
            ledger_missing = "statement_period"
        elif inputs.opening != 0 and not _has_history_before(
            session, batch.workspace_id, batch.account_id, inputs.period_start
        ):
            ledger_missing = "opening_anchor"
        else:
            ledger_closing = ledger_balance(
                session, batch.workspace_id, batch.account_id, on_or_before=inputs.period_end
            )
    return reconcile_statement(
        opening=inputs.opening,
        closing=inputs.closing,
        rows=inputs.rows,
        approved=approved,
        period_start=inputs.period_start,
        period_end=inputs.period_end,
        ledger_closing=ledger_closing,
        ledger_check_missing=ledger_missing,
    )


def _anchor_rate(session: Session, preferred: uuid.UUID | None, day: date) -> uuid.UUID | None:
    """The approval's recorded rate if it may book the anchor (dated on/before ``day``)."""
    if preferred is None:
        return None
    rate = session.get(FxRate, preferred)
    return preferred if rate is not None and rate.rate_date <= day else None


def anchor_opening_balance(
    session: Session,
    batch: ImportBatch,
    *,
    fx_rate_id: uuid.UUID | None = None,
    actor: str = "system",
) -> uuid.UUID | None:
    """Book the statement opening balance once if it is the account's first ledger history.

    Returns the opening entry id when one was posted now, else ``None`` (already anchored by
    earlier history, zero/missing opening, or no usable FX rate - reported as a missing input).
    """
    if batch.account_id is None:
        return None
    inputs = _batch_inputs(session, batch)
    if inputs.opening is None or inputs.opening == 0 or inputs.period_start is None:
        return None
    ws = batch.workspace_id
    if _has_history_before(session, ws, batch.account_id, inputs.period_start):
        return None
    if session.get(JournalEntry, entry_id_for_key(ws, f"opening:{batch.account_id}")) is not None:
        # TODO(WI-08 follow-up): re-anchor when an older statement arrives after a newer one.
        return None
    account = session.get(Account, batch.account_id)
    workspace = session.get(Workspace, ws)
    assert account is not None and workspace is not None  # noqa: S101 - FKs
    assert account.currency is not None  # noqa: S101 - importable accounts have one
    anchor_day = inputs.period_start - timedelta(days=1)
    rate_id = None
    if account.currency != workspace.book_currency:
        rate_id = _anchor_rate(session, fx_rate_id, anchor_day)
        if rate_id is None:
            return None
    natural = -inputs.opening if account.type == AccountType.LIABILITY else inputs.opening
    try:
        entry = post_opening_balance(
            session,
            ws,
            account,
            balance=natural,
            effective_date=anchor_day,
            fx_rate_id=rate_id,
            actor=actor,
        )
    except LedgerError:
        return None
    return entry.id


def reconcile_import(
    session: Session,
    workspace_id: uuid.UUID,
    batch: ImportBatch,
    *,
    fx_rate_id: uuid.UUID | None = None,
    actor: str = "system",
) -> StatementReconciliation:
    """Anchor the opening balance if needed, reconcile, and store the outcome on the batch.

    ``posted -> reconciled | discrepancy``; an unverified batch stays ``posted``.
    """
    assert batch.workspace_id == workspace_id  # noqa: S101
    anchor = None
    if batch.status in POSTED_STAGES:
        anchor = anchor_opening_balance(session, batch, fx_rate_id=fx_rate_id, actor=actor)
        session.flush()
    result = compute_batch_reconciliation(session, batch)
    batch.reconciliation_status = result.status
    summary = result.summary()
    if anchor is not None:
        summary["opening_anchor_entry_id"] = str(anchor)
    elif (batch.counters.get(RECONCILIATION_KEY) or {}).get("opening_anchor_entry_id"):
        summary["opening_anchor_entry_id"] = batch.counters[RECONCILIATION_KEY][
            "opening_anchor_entry_id"
        ]
    batch.counters = {**batch.counters, RECONCILIATION_KEY: summary}
    target = {
        ReconciliationStatus.RECONCILED: ImportStage.RECONCILED,
        ReconciliationStatus.DISCREPANCY: ImportStage.DISCREPANCY,
    }.get(result.status)
    if target is not None and batch.status != target and can_transition(batch.status, target):
        batch.status = target
    audit(
        session,
        workspace_id,
        "import_batch.reconciled",
        "import_batch",
        batch.id,
        actor=actor,
        reason_code=result.status.value,
    )
    session.flush()
    return result


# --------------------------------------------------------------------------- account view


@dataclass(frozen=True)
class Checkpoint:
    snapshot_id: uuid.UUID
    as_of_date: date
    kind: str
    source_file_id: uuid.UUID | None
    statement_balance: Decimal
    ledger_balance: Decimal
    difference: Decimal
    status: ReconciliationStatus


@dataclass(frozen=True)
class AccountReconciliation:
    account_id: uuid.UUID
    currency: str
    status: ReconciliationStatus
    ledger_balance: Decimal
    last_reconciled_date: date | None
    checkpoints: tuple[Checkpoint, ...]
    statements: tuple[tuple[ImportBatch, StatementReconciliation], ...]
    missing_inputs: tuple[str, ...]


def account_reconciliation(
    session: Session, workspace_id: uuid.UUID, account: Account
) -> AccountReconciliation:
    """Read-only: every statement balance checkpoint vs the ledger, plus each statement check.

    An opening snapshot dated D is compared with the ledger balance *before* D, a closing
    snapshot with the balance at the end of D.
    """
    assert account.currency is not None  # noqa: S101 - caller checks
    snaps = session.scalars(
        select(BalanceSnapshot)
        .where(
            BalanceSnapshot.workspace_id == workspace_id,
            BalanceSnapshot.account_id == account.id,
            BalanceSnapshot.currency == account.currency,
            BalanceSnapshot.kind.in_(["opening", "closing"]),
        )
        .order_by(BalanceSnapshot.as_of_date, BalanceSnapshot.kind.desc(), BalanceSnapshot.id)
    )
    checkpoints = []
    for snap in snaps:
        if snap.kind == "opening":
            ledger = ledger_balance(session, workspace_id, account.id, before=snap.as_of_date)
        else:
            ledger = ledger_balance(session, workspace_id, account.id, on_or_before=snap.as_of_date)
        diff = snap.signed_amount_native - ledger
        checkpoints.append(
            Checkpoint(
                snapshot_id=snap.id,
                as_of_date=snap.as_of_date,
                kind=snap.kind,
                source_file_id=snap.source_file_id,
                statement_balance=snap.signed_amount_native,
                ledger_balance=ledger,
                difference=diff,
                status=ReconciliationStatus.RECONCILED
                if diff == 0
                else ReconciliationStatus.DISCREPANCY,
            )
        )
    batches = session.scalars(
        select(ImportBatch)
        .where(
            ImportBatch.workspace_id == workspace_id,
            ImportBatch.account_id == account.id,
            ImportBatch.status.in_(sorted(POSTED_STAGES)),
        )
        .order_by(ImportBatch.created_at, ImportBatch.id)
    )
    statements = tuple((b, compute_batch_reconciliation(session, b)) for b in batches)
    statuses = [c.status for c in checkpoints] + [s.status for _, s in statements]
    missing: list[str] = []
    if not checkpoints:
        missing.append("statement_balances")
    if ReconciliationStatus.DISCREPANCY in statuses:
        status = ReconciliationStatus.DISCREPANCY
    elif not checkpoints or ReconciliationStatus.UNVERIFIED in statuses:
        status = ReconciliationStatus.UNVERIFIED
    else:
        status = ReconciliationStatus.RECONCILED
    reconciled_dates = [
        c.as_of_date
        for c in checkpoints
        if c.kind == "closing" and c.status == ReconciliationStatus.RECONCILED
    ]
    return AccountReconciliation(
        account_id=account.id,
        currency=account.currency,
        status=status,
        ledger_balance=ledger_balance(session, workspace_id, account.id),
        last_reconciled_date=max(reconciled_dates) if reconciled_dates else None,
        checkpoints=tuple(checkpoints),
        statements=statements,
        missing_inputs=tuple(missing),
    )
