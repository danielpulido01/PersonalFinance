"""``/api/v1/transfers``: internal transfer candidates and owner decisions.

Candidates are proposed when imports are approved (:mod:`app.ledger.transfers`). Nothing is
confirmed automatically: ``POST /transfers/{id}/confirm`` re-points both legs through
reversal + replacement (no deletion); ``POST /transfers/{id}/reject`` dismisses a candidate.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import ErrorResponse
from app.core.money import MoneyStr, RateStr
from app.ingestion.models import SourceEvent
from app.ledger.enums import TransferKind, TransferMatchStatus
from app.ledger.models import Account, TransferMatch
from app.ledger.transfers import confirm_transfer, reject_transfer

router = APIRouter(prefix="/transfers", tags=["transfers"])

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
#: Score at or above which a same-currency candidate is labeled high confidence.
HIGH_CONFIDENCE = Decimal("0.9")
MEDIUM_CONFIDENCE = Decimal("0.7")

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Not found"},
    409: {"model": ErrorResponse, "description": "Conflict"},
}


class TransferLegRead(BaseModel):
    source_event_id: uuid.UUID
    account_id: uuid.UUID
    account_label: str
    account_subtype: str
    booked_date: date
    amount: MoneyStr = Field(description="Signed from the account's view (+ = money in).")
    currency: str
    description: str | None
    reference: str | None


class TransferRead(BaseModel):
    id: uuid.UUID
    status: TransferMatchStatus
    kind: TransferKind = Field(
        description="card_repayment / card_cash_advance / internal_transfer (never consumption)."
    )
    match_score: str = Field(description="0..1 confidence score (decimal string).")
    confidence: str = Field(description="high / medium / low")
    requires_confirmation: bool = Field(description="True while the candidate is proposed.")
    ambiguous: bool = Field(
        description="A leg also appears in another open candidate; the owner must choose."
    )
    cross_currency: bool
    business_days_apart: int | None
    reference_match: bool
    implied_rate: RateStr | None = Field(
        description="Executed CRC per USD implied by both amounts (cross-currency only)."
    )
    outflow: TransferLegRead
    inflow: TransferLegRead
    confirmed_at: datetime | None
    entry_ids: list[uuid.UUID]
    rejected_reason: str | None


def _confidence(score: Decimal) -> str:
    if score >= HIGH_CONFIDENCE:
        return "high"
    if score >= MEDIUM_CONFIDENCE:
        return "medium"
    return "low"


def _ambiguous_ids(
    db: Session, workspace_id: uuid.UUID, matches: list[TransferMatch]
) -> set[uuid.UUID]:
    open_ids = [m for m in matches if m.status == TransferMatchStatus.PROPOSED]
    if not open_ids:
        return set()
    events = {m.event_a for m in open_ids} | {m.event_b for m in open_ids}
    counts: dict[uuid.UUID, int] = {}
    for col in (TransferMatch.event_a, TransferMatch.event_b):
        for event_id, n in db.execute(
            select(col, func.count())
            .where(
                TransferMatch.workspace_id == workspace_id,
                TransferMatch.status == TransferMatchStatus.PROPOSED,
                col.in_(events),
            )
            .group_by(col)
        ):
            counts[event_id] = counts.get(event_id, 0) + n
    return {m.id for m in open_ids if counts.get(m.event_a, 0) > 1 or counts.get(m.event_b, 0) > 1}


def _reads(
    db: Session, workspace_id: uuid.UUID, matches: list[TransferMatch]
) -> list[TransferRead]:
    if not matches:
        return []
    event_ids = {m.event_a for m in matches} | {m.event_b for m in matches}
    rows = db.execute(
        select(SourceEvent, Account)
        .join(
            Account,
            (Account.workspace_id == SourceEvent.workspace_id)
            & (Account.id == SourceEvent.account_id),
        )
        .where(SourceEvent.workspace_id == workspace_id, SourceEvent.id.in_(event_ids))
    ).all()
    legs: dict[uuid.UUID, TransferLegRead] = {}
    for event, account in rows:
        p = event.canonical_payload
        legs[event.id] = TransferLegRead(
            source_event_id=event.id,
            account_id=account.id,
            account_label=account.label,
            account_subtype=account.subtype,
            booked_date=event.booked_date,
            amount=Decimal(str(p["amount"])),
            currency=str(p["currency"]),
            description=p.get("description"),
            reference=p.get("reference"),
        )
    ambiguous = _ambiguous_ids(db, workspace_id, matches)
    out = []
    for m in matches:
        ev = m.evidence
        implied = ev.get("implied_rate")
        out.append(
            TransferRead(
                id=m.id,
                status=m.status,
                kind=TransferKind(ev.get("kind", TransferKind.INTERNAL_TRANSFER)),
                match_score=format(m.match_score, "f"),
                confidence=_confidence(m.match_score),
                requires_confirmation=m.status == TransferMatchStatus.PROPOSED,
                ambiguous=m.id in ambiguous,
                cross_currency=bool(ev.get("cross_currency")),
                business_days_apart=ev.get("business_days"),
                reference_match=bool(ev.get("reference_match")),
                implied_rate=Decimal(implied) if implied else None,
                outflow=legs[m.event_a],
                inflow=legs[m.event_b],
                confirmed_at=m.confirmed_at,
                entry_ids=[uuid.UUID(x) for x in ev.get("entry_ids", [])],
                rejected_reason=ev.get("rejected_reason"),
            )
        )
    return out


@router.get("", operation_id="listTransfers")
def list_transfers(
    workspace: CurrentWorkspace,
    db: DbSession,
    match_status: Annotated[TransferMatchStatus | None, Query(alias="status")] = (
        TransferMatchStatus.PROPOSED
    ),
    account_id: Annotated[uuid.UUID | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> list[TransferRead]:
    """Transfer candidates (default: open proposals), best score first."""
    with db.begin():
        stmt = select(TransferMatch).where(TransferMatch.workspace_id == workspace.id)
        if match_status is not None:
            stmt = stmt.where(TransferMatch.status == match_status)
        if account_id is not None:
            in_account = select(SourceEvent.id).where(
                SourceEvent.workspace_id == workspace.id, SourceEvent.account_id == account_id
            )
            stmt = stmt.where(
                or_(TransferMatch.event_a.in_(in_account), TransferMatch.event_b.in_(in_account))
            )
        stmt = stmt.order_by(TransferMatch.match_score.desc(), TransferMatch.id).limit(limit)
        return _reads(db, workspace.id, list(db.scalars(stmt)))


def _one(db: Session, workspace_id: uuid.UUID, match: TransferMatch) -> TransferRead:
    return _reads(db, workspace_id, [match])[0]


@router.post("/{transfer_id}/confirm", operation_id="confirmTransfer", responses=_ERRORS)
def confirm_transfer_route(
    transfer_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession
) -> TransferRead:
    """Confirm a candidate: both legs are re-booked as an internal transfer (idempotent)."""
    with db.begin():
        result = confirm_transfer(db, workspace.id, transfer_id)
        return _one(db, workspace.id, result.match)


@router.post("/{transfer_id}/reject", operation_id="rejectTransfer", responses=_ERRORS)
def reject_transfer_route(
    transfer_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession
) -> TransferRead:
    """Dismiss a candidate; its rows stay booked as imported (idempotent)."""
    with db.begin():
        match = reject_transfer(db, workspace.id, transfer_id)
        return _one(db, workspace.id, match)
