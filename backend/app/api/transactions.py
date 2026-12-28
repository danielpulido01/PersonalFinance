"""``/api/v1/transactions``: posted journal entries and their corrections.

All routes sit behind the authenticated ``api_v1`` router; the workspace comes from the session
(:data:`CurrentWorkspace`), never from client input. Decimals are strings, dates ISO.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.api.params import NoNul
from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, error_responses
from app.core.money import CurrencyCode, MoneyStr, QuantityStr, RateStr
from app.core.pagination import DateIdCursor, Page, decode_cursor, encode_cursor, split_page
from app.core.read_model import ReadModel
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import EntryStatus, EntryType
from app.ledger.models import JournalEntry
from app.ledger.queries import journal_entries
from app.ledger.service import correct_entry

router = APIRouter(prefix="/transactions", tags=["transactions"])

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200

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

_ERRORS = error_responses(404, 409)


class PostingRead(ReadModel):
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
            postings=[PostingRead.model_validate(p) for p in e.postings],
        )


class EntryPage(Page[EntryRead]):
    pass


@router.get("", operation_id="listTransactions")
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
    after = decode_cursor(cursor, DateIdCursor) if cursor else None
    with db.begin():
        found = journal_entries(
            db,
            workspace.id,
            start=start_date,
            end=end_date,
            account_id=account_id,
            currency=currency,
            after=(after.d, after.id) if after else None,
            limit=limit + 1,
        )
        page, last = split_page(found, limit)
        items = [EntryRead.of(f.entry, f.reversed_by) for f in page]
    next_cursor = (
        encode_cursor(DateIdCursor(d=last.entry.effective_date, id=last.entry.id)) if last else None
    )
    return EntryPage(items=items, next_cursor=next_cursor)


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
    description: Annotated[str, StringConstraints(max_length=500), NoNul] | None = None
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


@router.post(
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
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return out
