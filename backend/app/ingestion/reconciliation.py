"""Reconcile an import batch with its statement balances and with the ledger.

The arithmetic and the sign convention are in :mod:`app.ingestion.reconciliation_math`.

Opening anchor: statement balances are persisted as ``private.balance_snapshot`` rows (dated
ones; ``source_file_id`` provenance). When an approved statement is the first ledger history of
its account, its opening balance is booked once against Opening balance equity, dated the day
before ``period_start`` (idempotency key ``opening:<account>``). Later statements are checked
against the ledger instead, so an opening balance is never booked twice. When an *older*
statement is approved after a newer one (backfill), the existing anchor already contains the older
statement's movements; it is re-anchored by correction (reversal of the old anchor + the older
statement's opening as replacement), never left in place to double count. A statement whose
ledger check cannot run (missing anchor, e.g. no FX rate) is ``unverified``, never
``reconciled``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.models import Workspace
from app.ingestion.contracts import ImportResult
from app.ingestion.enums import ImportStage, ReconciliationStatus, can_transition
from app.ingestion.models import ImportBatch, StagedRow
from app.ingestion.reconciliation_math import (
    RowAmount,
    StatementReconciliation,
    ledger_signed_balance,
    reconcile_statement,
)
from app.ledger import queries
from app.ledger.common import audit
from app.ledger.domain import LedgerError
from app.ledger.enums import AccountType, EntryStatus, EntryType
from app.ledger.models import Account, BalanceSnapshot, JournalEntry, Posting
from app.ledger.opening_balances import opening_balance_draft, post_opening_balance
from app.ledger.service import correct_entry, entry_id_for_key
from app.market_data.fx import CurrencyPair
from app.market_data.fx_store import latest_stored_reference
from app.market_data.models import FxRate

STATEMENT_BALANCES_KEY: Final = "statement_balances"
RECONCILIATION_KEY: Final = "reconciliation"
POSTED_STAGES: Final = frozenset(
    {ImportStage.POSTED, ImportStage.RECONCILED, ImportStage.DISCREPANCY}
)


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
        elif inputs.opening != 0 and not queries.has_history_before(
            session, batch.workspace_id, batch.account_id, inputs.period_start
        ):
            ledger_missing = "opening_anchor"
        else:
            ledger_closing = queries.balance(
                session, batch.workspace_id, batch.account_id, through=inputs.period_end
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


def _anchor_rate(
    session: Session, preferred: uuid.UUID | None, currency: str, book: str, day: date
) -> uuid.UUID | None:
    """FX rate (``currency`` <-> book) that may book an anchor dated ``day``.

    The approval's recorded rate when it is for this pair and dated on/before ``day``; otherwise
    the latest recorded reference rate, or else mid rate, on or before ``day`` (either
    orientation). ``None`` when no such rate is recorded.
    """
    pair = {currency, book}
    if preferred is not None:
        rate = session.get(FxRate, preferred)
        if (
            rate is not None
            and rate.rate_date <= day
            and {rate.base_currency, rate.quote_currency} == pair
        ):
            return preferred
    latest = latest_stored_reference(session, CurrencyPair(currency, book), day)
    return latest.id if latest is not None else None


def current_opening_anchor(
    session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID
) -> JournalEntry | None:
    """The live (posted, not reversed) opening-balance entry of an account, if any."""
    return session.scalars(
        select(JournalEntry)
        .join(
            Posting,
            (Posting.workspace_id == JournalEntry.workspace_id)
            & (Posting.entry_id == JournalEntry.id),
        )
        .where(
            JournalEntry.workspace_id == workspace_id,
            JournalEntry.type == EntryType.OPENING_BALANCE,
            JournalEntry.status == EntryStatus.POSTED,
            Posting.account_id == account_id,
        )
        .order_by(JournalEntry.effective_date, JournalEntry.id)
        .limit(1)
    ).first()


@dataclass(frozen=True)
class AnchorOutcome:
    """What :func:`anchor_opening_balance` did; ``issue`` names why no anchor was booked."""

    entry_id: uuid.UUID | None = None
    replaced_entry_id: uuid.UUID | None = None
    issue: str | None = None


def anchor_opening_balance(
    session: Session,
    batch: ImportBatch,
    *,
    fx_rate_id: uuid.UUID | None = None,
    actor: str = "system",
) -> AnchorOutcome:
    """Anchor the statement opening balance when no ledger history precedes the statement.

    * No history before ``period_start`` and no opening anchor: book the opening balance against
      Opening equity, dated the day before ``period_start``.
    * No history before ``period_start`` but an opening anchor dated on/after it (an *older*
      statement imported after a newer one): the newer statement's anchor already contains this
      statement's movements, which are now booked too. Re-anchor by correction - reverse the old
      anchor and book this statement's opening instead - so nothing is counted twice.
    * Earlier history exists: nothing to do; the ledger check verifies the opening.

    The re-anchor is skipped (``issue`` set, the batch stays unverified) when the opening is
    missing or no FX rate is recorded for a non-book-currency account.
    """
    if batch.account_id is None:
        return AnchorOutcome()
    inputs = _batch_inputs(session, batch)
    if inputs.period_start is None:
        return AnchorOutcome()
    ws = batch.workspace_id
    if queries.has_history_before(session, ws, batch.account_id, inputs.period_start):
        return AnchorOutcome()
    stale = current_opening_anchor(session, ws, batch.account_id)
    if inputs.opening is None:
        return AnchorOutcome(issue="opening_balance" if stale is not None else None)
    if inputs.opening == 0 and stale is None:
        return AnchorOutcome()
    account = session.get(Account, batch.account_id)
    workspace = session.get(Workspace, ws)
    assert account is not None and workspace is not None  # noqa: S101 - FKs
    assert account.currency is not None  # noqa: S101 - importable accounts have one
    anchor_day = inputs.period_start - timedelta(days=1)
    rate_id = None
    if inputs.opening != 0 and account.currency != workspace.book_currency:
        rate_id = _anchor_rate(
            session, fx_rate_id, account.currency, workspace.book_currency, anchor_day
        )
        if rate_id is None:
            return AnchorOutcome(issue="opening_anchor_fx_rate")
    natural = -inputs.opening if account.type == AccountType.LIABILITY else inputs.opening
    try:
        if stale is None:
            key = f"opening:{account.id}"
            if session.get(JournalEntry, entry_id_for_key(ws, key)) is not None:
                key = f"opening:{account.id}:{batch.id}"  # the first anchor was re-anchored away
            entry = post_opening_balance(
                session,
                ws,
                account,
                balance=natural,
                effective_date=anchor_day,
                fx_rate_id=rate_id,
                actor=actor,
                idempotency_key=key,
            )
            return AnchorOutcome(entry_id=entry.id)
        replacement = None
        if inputs.opening != 0:
            replacement = opening_balance_draft(
                session,
                ws,
                account,
                balance=natural,
                effective_date=anchor_day,
                fx_rate_id=rate_id,
            )
        result = correct_entry(
            session,
            ws,
            stale.id,
            idempotency_key=f"reanchor:{account.id}:{batch.id}",
            reason_code="statement_reanchor",
            replacement=replacement,
            actor=actor,
        )
    except LedgerError:
        return AnchorOutcome(issue="opening_anchor")
    return AnchorOutcome(
        entry_id=result.replacement.id if result.replacement is not None else None,
        replaced_entry_id=stale.id,
    )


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
    anchor = AnchorOutcome()
    if batch.status in POSTED_STAGES:
        anchor = anchor_opening_balance(session, batch, fx_rate_id=fx_rate_id, actor=actor)
        session.flush()
    result = compute_batch_reconciliation(session, batch)
    batch.reconciliation_status = result.status
    summary = result.summary()
    previous = batch.counters.get(RECONCILIATION_KEY) or {}
    for name, value in (
        ("opening_anchor_entry_id", anchor.entry_id),
        ("replaced_opening_anchor_entry_id", anchor.replaced_entry_id),
    ):
        if value is not None:
            summary[name] = str(value)
        elif previous.get(name):
            summary[name] = previous[name]
    if anchor.issue is not None:
        summary["opening_anchor_issue"] = anchor.issue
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
