"""Reconciliation of one account: every statement balance and every imported statement."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.enums import ReconciliationStatus
from app.ingestion.models import ImportBatch
from app.ingestion.reconciliation import POSTED_STAGES, compute_batch_reconciliation
from app.ingestion.reconciliation_math import StatementReconciliation
from app.ledger import queries
from app.ledger.models import Account, BalanceSnapshot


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
    ).all()

    def closing_day(snap: BalanceSnapshot) -> date:
        """The day whose closing ledger balance the snapshot is compared with."""
        return snap.as_of_date - timedelta(days=1 if snap.kind == "opening" else 0)

    balances = queries.balances_by_day(
        session, workspace_id, [account.id], {closing_day(s) for s in snaps}
    )
    checkpoints = []
    for snap in snaps:
        ledger = balances[closing_day(snap)].get(account.id) or Decimal(0)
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
        ledger_balance=queries.balance(session, workspace_id, account.id),
        last_reconciled_date=max(reconciled_dates) if reconciled_dates else None,
        checkpoints=tuple(checkpoints),
        statements=statements,
        missing_inputs=tuple(missing),
    )
