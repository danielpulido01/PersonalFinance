"""Reconciliation read models and ``GET /api/v1/accounts/{id}/reconciliation``.

Amounts are decimal strings in **ledger sign** (debit-positive): asset balances held are
positive, card/liability balances owed are negative. ``unverified`` means statement balances are
missing; it is never reported as ``reconciled``.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.money import MoneyStr
from app.ingestion.enums import ImportStage, ReconciliationStatus
from app.ledger.models import Account
from app.ledger.reconciliation import (
    AccountReconciliation,
    StatementReconciliation,
    account_reconciliation,
)

router = APIRouter(prefix="/accounts", tags=["reconciliation"])

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Not found"},
}


class UnmatchedRowRead(BaseModel):
    row_number: int
    status: str = Field(description="Staged row status (rejected, invalid, valid, ...).")
    booked_date: date | None
    amount: MoneyStr | None = Field(description="Ledger sign; null when the row has no amount.")


class ReconciliationRead(BaseModel):
    status: ReconciliationStatus
    basis: str = Field(
        description="`booked` once approved (ledger rows); `statement_preview` before approval."
    )
    period_start: date | None
    period_end: date | None
    opening_balance: MoneyStr | None
    closing_balance: MoneyStr | None
    statement_movement: MoneyStr | None = Field(
        description="Sum of every statement row (null if a row has no readable amount)."
    )
    booked_movement: MoneyStr
    expected_closing: MoneyStr | None = Field(description="opening + booked movements")
    difference: MoneyStr | None = Field(description="closing - expected_closing")
    ledger_closing: MoneyStr | None = Field(
        description="Ledger balance at period_end (when the ledger is anchored)."
    )
    ledger_difference: MoneyStr | None
    unmatched_rows: list[UnmatchedRowRead]
    missing_inputs: list[str]

    @classmethod
    def of(cls, r: StatementReconciliation) -> ReconciliationRead:
        return cls(
            status=r.status,
            basis=r.basis,
            period_start=r.period_start,
            period_end=r.period_end,
            opening_balance=r.opening_balance,
            closing_balance=r.closing_balance,
            statement_movement=r.statement_movement,
            booked_movement=r.booked_movement,
            expected_closing=r.expected_closing,
            difference=r.difference,
            ledger_closing=r.ledger_closing,
            ledger_difference=r.ledger_difference,
            unmatched_rows=[
                UnmatchedRowRead(
                    row_number=u.row_number,
                    status=u.status,
                    booked_date=u.booked_date,
                    amount=u.amount,
                )
                for u in r.unmatched_rows
            ],
            missing_inputs=list(r.missing_inputs),
        )


class CheckpointRead(BaseModel):
    snapshot_id: uuid.UUID
    as_of_date: date
    kind: str = Field(description="`opening` (balance before the day) or `closing` (end of day).")
    source_file_id: uuid.UUID | None
    statement_balance: MoneyStr
    ledger_balance: MoneyStr
    difference: MoneyStr
    status: ReconciliationStatus


class StatementReconciliationRead(ReconciliationRead):
    import_id: uuid.UUID
    import_status: ImportStage


class AccountReconciliationRead(BaseModel):
    account_id: uuid.UUID
    currency: str
    status: ReconciliationStatus
    ledger_balance: MoneyStr
    last_reconciled_date: date | None
    checkpoints: list[CheckpointRead]
    statements: list[StatementReconciliationRead]
    missing_inputs: list[str]

    @classmethod
    def of(cls, r: AccountReconciliation) -> AccountReconciliationRead:
        return cls(
            account_id=r.account_id,
            currency=r.currency,
            status=r.status,
            ledger_balance=r.ledger_balance,
            last_reconciled_date=r.last_reconciled_date,
            checkpoints=[
                CheckpointRead(
                    snapshot_id=c.snapshot_id,
                    as_of_date=c.as_of_date,
                    kind=c.kind,
                    source_file_id=c.source_file_id,
                    statement_balance=c.statement_balance,
                    ledger_balance=c.ledger_balance,
                    difference=c.difference,
                    status=c.status,
                )
                for c in r.checkpoints
            ],
            statements=[
                StatementReconciliationRead(
                    **ReconciliationRead.of(s).model_dump(),
                    import_id=b.id,
                    import_status=b.status,
                )
                for b, s in r.statements
            ],
            missing_inputs=list(r.missing_inputs),
        )


@router.get(
    "/{account_id}/reconciliation", operation_id="getAccountReconciliation", responses=_ERRORS
)
def get_account_reconciliation(
    account_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession
) -> AccountReconciliationRead:
    """Statement balance checkpoints vs the ledger, and each imported statement's check."""
    with db.begin():
        account = db.scalars(
            select(Account).where(Account.workspace_id == workspace.id, Account.id == account_id)
        ).first()
        if account is None:
            raise AppError("not_found", "The account was not found.", status_code=404)
        if account.currency is None:
            raise AppError(
                "account_not_reconcilable",
                "Only single-currency cash and card accounts can be reconciled.",
                status_code=422,
            )
        return AccountReconciliationRead.of(account_reconciliation(db, workspace.id, account))
