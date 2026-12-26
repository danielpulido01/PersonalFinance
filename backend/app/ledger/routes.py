"""``/api/v1/accounts`` and ``/api/v1/transactions`` (ledger read + corrections).

All routes sit behind the authenticated ``api_v1`` router; the workspace comes from the session
(:data:`CurrentWorkspace`), never from client input. Decimals are strings, dates ISO.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from datetime import date, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import Select, and_, exists, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, aliased, selectinload

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.money import CurrencyCode, MoneyStr, QuantityStr, RateStr
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountStatus, AccountType, EntryStatus, EntryType
from app.ledger.models import Account, JournalEntry, Posting
from app.ledger.service import (
    correct_entry,
    create_account,
    post_opening_balance,
)

accounts_router = APIRouter(prefix="/accounts", tags=["accounts"])
transactions_router = APIRouter(prefix="/transactions", tags=["transactions"])

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
ReasonCode = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,64}$")]
IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9_.:\-]+$",
        description="Client-generated key; retries with the same key return the same result.",
    ),
]

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Not found"},
    409: {"model": ErrorResponse, "description": "Conflict"},
}


def _ledger_violation() -> AppError:
    return AppError(
        "ledger_invariant_violation",
        "The database rejected the entry because it breaks a ledger rule.",
        status_code=422,
    )


# --------------------------------------------------------------------------- accounts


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


class AccountRead(BaseModel):
    id: uuid.UUID
    label: str
    institution_alias: str | None
    type: AccountType
    subtype: str
    currency: str | None
    status: AccountStatus
    created_at: datetime

    @classmethod
    def of(cls, a: Account) -> AccountRead:
        return cls(
            id=a.id,
            label=a.label,
            institution_alias=a.institution_alias,
            type=a.type,
            subtype=a.subtype,
            currency=a.currency,
            status=a.status,
            created_at=a.created_at,
        )


class AccountCreated(AccountRead):
    opening_entry_id: uuid.UUID | None = None


@accounts_router.get("", operation_id="listAccounts")
def list_accounts(
    workspace: CurrentWorkspace,
    db: DbSession,
    account_status: Annotated[AccountStatus | None, Query(alias="status")] = None,
) -> list[AccountRead]:
    stmt = workspace.scope(select(Account), Account).order_by(Account.type, Account.label)
    if account_status is not None:
        stmt = stmt.where(Account.status == account_status)
    with db.begin():
        return [AccountRead.of(a) for a in db.scalars(stmt)]


@accounts_router.post(
    "", operation_id="createAccount", status_code=status.HTTP_201_CREATED, responses=_ERRORS
)
def create_account_route(
    body: AccountCreate, workspace: CurrentWorkspace, db: DbSession
) -> AccountCreated:
    """Create an account; an opening balance is booked against Opening equity (not income)."""
    try:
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
                **AccountRead.of(account).model_dump(), opening_entry_id=opening_id
            )
    except DBAPIError:
        raise _ledger_violation() from None
    return out


# --------------------------------------------------------------------------- transactions


class PostingRead(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    category_id: uuid.UUID | None
    signed_amount_native: MoneyStr
    currency: str
    signed_amount_book: MoneyStr
    book_currency: str
    rate_used: RateStr
    fx_rate_id: uuid.UUID | None
    instrument_id: uuid.UUID | None
    signed_quantity: QuantityStr | None


class EntryRead(BaseModel):
    id: uuid.UUID
    effective_date: date
    type: str
    status: EntryStatus
    description: str | None
    reversal_of: uuid.UUID | None
    reversed_by: uuid.UUID | None = None
    policy_version: str
    posted_at: datetime | None
    postings: list[PostingRead]

    @classmethod
    def of(cls, e: JournalEntry, reversed_by: uuid.UUID | None = None) -> EntryRead:
        return cls(
            id=e.id,
            effective_date=e.effective_date,
            type=e.type,
            status=e.status,
            description=e.description,
            reversal_of=e.reversal_of,
            reversed_by=reversed_by,
            policy_version=e.policy_version,
            posted_at=e.posted_at,
            postings=[
                PostingRead(
                    id=p.id,
                    account_id=p.account_id,
                    category_id=p.category_id,
                    signed_amount_native=p.signed_amount_native,
                    currency=p.currency,
                    signed_amount_book=p.signed_amount_book,
                    book_currency=p.book_currency,
                    rate_used=p.rate_used,
                    fx_rate_id=p.fx_rate_id,
                    instrument_id=p.instrument_id,
                    signed_quantity=p.signed_quantity,
                )
                for p in e.postings
            ],
        )


class EntryPage(BaseModel):
    items: list[EntryRead]
    next_cursor: str | None = Field(description="Opaque; pass as `cursor` for the next page.")


def _encode_cursor(e: JournalEntry) -> str:
    raw = json.dumps({"d": e.effective_date.isoformat(), "id": str(e.id)}).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[date, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        return date.fromisoformat(data["d"]), uuid.UUID(data["id"])
    except (binascii.Error, ValueError, KeyError, TypeError):
        raise AppError(
            "invalid_cursor", "The pagination cursor is invalid.", status_code=422, field="cursor"
        ) from None


def _reversed_by(db: Session, ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    if not ids:
        return {}
    rows = db.execute(
        select(JournalEntry.reversal_of, JournalEntry.id).where(JournalEntry.reversal_of.in_(ids))
    )
    return {orig: rev for orig, rev in rows if orig is not None}


@transactions_router.get("", operation_id="listTransactions")
def list_transactions(
    workspace: CurrentWorkspace,
    db: DbSession,
    start_date: date | None = None,
    end_date: date | None = None,
    account_id: uuid.UUID | None = None,
    currency: Annotated[CurrencyCode | None, Query()] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> EntryPage:
    """Posted and reversed journal entries, newest first (``effective_date``, then id)."""
    if start_date and end_date and start_date > end_date:
        raise AppError(
            "invalid_date_range", "start_date must not be after end_date.", status_code=422
        )
    stmt: Select[Any] = workspace.scope(select(JournalEntry), JournalEntry).where(
        JournalEntry.status != EntryStatus.DRAFT
    )
    if start_date:
        stmt = stmt.where(JournalEntry.effective_date >= start_date)
    if end_date:
        stmt = stmt.where(JournalEntry.effective_date <= end_date)
    if account_id or currency:
        p = aliased(Posting)
        conds = [p.entry_id == JournalEntry.id, p.workspace_id == workspace.id]
        if account_id:
            conds.append(p.account_id == account_id)
        if currency:
            conds.append(p.currency == currency)
        stmt = stmt.where(exists().where(and_(*conds)))
    if cursor:
        c_date, c_id = _decode_cursor(cursor)
        stmt = stmt.where(
            or_(
                JournalEntry.effective_date < c_date,
                and_(JournalEntry.effective_date == c_date, JournalEntry.id < c_id),
            )
        )
    stmt = (
        stmt.order_by(JournalEntry.effective_date.desc(), JournalEntry.id.desc())
        .limit(limit + 1)
        .options(selectinload(JournalEntry.postings))
    )
    with db.begin():
        rows: list[JournalEntry] = list(db.scalars(stmt))
        page, more = rows[:limit], len(rows) > limit
        rev = _reversed_by(db, [e.id for e in page])
        items = [EntryRead.of(e, rev.get(e.id)) for e in page]
    return EntryPage(items=items, next_cursor=_encode_cursor(page[-1]) if more else None)


class PostingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: uuid.UUID
    amount: MoneyStr = Field(description="Signed native amount: debit positive, credit negative.")
    currency: CurrencyCode
    fx_rate_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    instrument_id: uuid.UUID | None = None
    quantity: QuantityStr | None = None


class ReplacementIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    effective_date: date
    type: Annotated[str, StringConstraints(pattern=r"^[a-z_]{1,32}$")] = EntryType.STANDARD
    description: Annotated[str, StringConstraints(max_length=500)] | None = None
    postings: list[PostingIn] = Field(min_length=2, max_length=200)

    def to_draft(self) -> DraftEntry:
        return DraftEntry(
            effective_date=self.effective_date,
            type=self.type,
            description=self.description,
            postings=tuple(
                DraftPosting(
                    account_id=p.account_id,
                    amount=p.amount,
                    currency=p.currency,
                    fx_rate_id=p.fx_rate_id,
                    category_id=p.category_id,
                    instrument_id=p.instrument_id,
                    quantity=p.quantity,
                )
                for p in self.postings
            ),
        )


class CorrectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason_code: ReasonCode = Field(description="Short slug, e.g. `wrong_amount` (no free text).")
    reversal_date: date | None = Field(
        default=None, description="Defaults to the original entry's effective date."
    )
    replacement: ReplacementIn | None = Field(
        default=None, description="Omit to void the entry (reversal only)."
    )


class CorrectionRead(BaseModel):
    original_id: uuid.UUID
    reversal: EntryRead
    replacement: EntryRead | None
    replayed: bool = Field(description="True when this key was already applied.")


@transactions_router.post(
    "/{entry_id}/corrections",
    operation_id="correctTransaction",
    status_code=status.HTTP_201_CREATED,
    responses={**_ERRORS, 200: {"model": CorrectionRead, "description": "Idempotent replay"}},
)
def correct_transaction(
    entry_id: uuid.UUID,
    body: CorrectionCreate,
    idempotency_key: IdempotencyKey,
    workspace: CurrentWorkspace,
    db: DbSession,
    response: Response,
) -> CorrectionRead:
    """Reverse a posted entry and optionally post its replacement, in one transaction."""
    try:
        with db.begin():
            result = correct_entry(
                db,
                workspace.id,
                entry_id,
                idempotency_key=idempotency_key,
                reason_code=body.reason_code,
                replacement=body.replacement.to_draft() if body.replacement else None,
                reversal_date=body.reversal_date,
                actor="owner",
            )
            replacement = result.replacement
            out = CorrectionRead(
                original_id=result.original.id,
                reversal=EntryRead.of(result.reversal),
                replacement=EntryRead.of(replacement) if replacement is not None else None,
                replayed=not result.created,
            )
    except DBAPIError:
        raise _ledger_violation() from None
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return out
