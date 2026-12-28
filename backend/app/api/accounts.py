"""``/api/v1/accounts``: list the workspace's accounts and create one.

All routes sit behind the authenticated ``api_v1`` router; the workspace comes from the session
(:data:`CurrentWorkspace`), never from client input. Decimals are strings, dates ISO.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.api.params import NoNul
from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import error_responses
from app.core.money import CurrencyCode, MoneyStr
from app.core.read_model import ReadModel
from app.ledger.accounts import create_account
from app.ledger.enums import AccountStatus, AccountType
from app.ledger.opening_balances import post_opening_balance
from app.ledger.queries import accounts as ledger_accounts

router = APIRouter(prefix="/accounts", tags=["accounts"])

Label = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120), NoNul
]

_ERRORS = error_responses(404, 409)


class OpeningBalanceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: MoneyStr = Field(
        description="Natural sign: positive = money held (asset) or owed (liability)."
    )
    effective_date: date
    fx_rate_id: uuid.UUID | None = Field(
        default=None, description="Recorded rate, required when currency != book currency."
    )


class AccountCreate(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "label": "Synthetic checking USD",
                    "type": "asset",
                    "subtype": "checking",
                    "currency": "USD",
                    "opening_balance": {"amount": "1000.00", "effective_date": "2026-01-01"},
                }
            ]
        },
    )

    label: Label = Field(description="Alias only; never an account or card number.")
    institution_alias: Label | None = None
    type: AccountType
    subtype: Annotated[str, StringConstraints(min_length=1, max_length=32)]
    currency: CurrencyCode | None = None
    opening_balance: OpeningBalanceIn | None = None


class AccountRead(ReadModel):
    id: uuid.UUID
    label: str
    institution_alias: str | None
    type: AccountType
    subtype: str
    currency: str | None
    status: AccountStatus
    created_at: datetime


class AccountCreated(AccountRead):
    opening_entry_id: uuid.UUID | None = None


@router.get("", operation_id="listAccounts")
def list_accounts(
    workspace: CurrentWorkspace,
    db: DbSession,
    account_status: Annotated[AccountStatus | None, Query(alias="status")] = None,
) -> list[AccountRead]:
    with db.begin():
        accounts = ledger_accounts(db, workspace.id, status=account_status)
        return [AccountRead.model_validate(a) for a in accounts]


@router.post(
    "", operation_id="createAccount", status_code=status.HTTP_201_CREATED, responses=_ERRORS
)
def create_account_route(
    body: AccountCreate, workspace: CurrentWorkspace, db: DbSession
) -> AccountCreated:
    """Create an account; an opening balance is booked against Opening equity (not income)."""
    with db.begin():
        account = create_account(
            db,
            workspace.id,
            label=body.label,
            type=body.type,
            subtype=body.subtype,
            currency=body.currency,
            institution_alias=body.institution_alias,
            actor="owner",
        )
        opening_id = None
        if body.opening_balance is not None:
            opening_id = post_opening_balance(
                db,
                workspace.id,
                account,
                balance=body.opening_balance.amount,
                effective_date=body.opening_balance.effective_date,
                fx_rate_id=body.opening_balance.fx_rate_id,
            ).id
        db.refresh(account)
        out = AccountCreated(
            **AccountRead.model_validate(account).model_dump(), opening_entry_id=opening_id
        )
    return out
