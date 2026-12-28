"""``/api/v1/transfers``: internal transfer candidates and owner decisions.

Candidates are proposed when imports are approved (:mod:`app.ledger.transfer_proposals`). Nothing is
confirmed automatically: ``POST /transfers/{id}/confirm`` re-points both legs through
reversal + replacement (no deletion); ``POST /transfers/{id}/reject`` dismisses a candidate.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import error_responses
from app.core.money import MoneyStr, RateStr
from app.core.read_model import ReadModel
from app.ledger.enums import TransferKind, TransferMatchStatus
from app.ledger.transfers import (
    TransferDetail,
    confirm_transfer,
    reject_transfer,
    transfer_detail,
    transfers,
)

router = APIRouter(prefix="/transfers", tags=["transfers"])

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
#: Score at or above which a same-currency candidate is labeled high confidence.
HIGH_CONFIDENCE = Decimal("0.9")
MEDIUM_CONFIDENCE = Decimal("0.7")

_ERRORS = error_responses(404, 409)


class TransferLegRead(ReadModel):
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


def _read(found: TransferDetail) -> TransferRead:
    m = found.match
    ev = m.evidence
    implied = ev.get("implied_rate")
    return TransferRead(
        id=m.id,
        status=m.status,
        kind=TransferKind(ev.get("kind", TransferKind.INTERNAL_TRANSFER)),
        match_score=format(m.match_score, "f"),
        confidence=_confidence(m.match_score),
        requires_confirmation=m.status == TransferMatchStatus.PROPOSED,
        ambiguous=found.ambiguous,
        cross_currency=bool(ev.get("cross_currency")),
        business_days_apart=ev.get("business_days"),
        reference_match=bool(ev.get("reference_match")),
        implied_rate=Decimal(implied) if implied else None,
        outflow=TransferLegRead.model_validate(found.outflow),
        inflow=TransferLegRead.model_validate(found.inflow),
        confirmed_at=m.confirmed_at,
        entry_ids=[uuid.UUID(x) for x in ev.get("entry_ids", [])],
        rejected_reason=ev.get("rejected_reason"),
    )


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
        found = transfers(db, workspace.id, status=match_status, account_id=account_id, limit=limit)
        return [_read(t) for t in found]


@router.post("/{transfer_id}/confirm", operation_id="confirmTransfer", responses=_ERRORS)
def confirm_transfer_route(
    transfer_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession
) -> TransferRead:
    """Confirm a candidate: both legs are re-booked as an internal transfer (idempotent)."""
    with db.begin():
        result = confirm_transfer(db, workspace.id, transfer_id)
        return _read(transfer_detail(db, workspace.id, result.match))


@router.post("/{transfer_id}/reject", operation_id="rejectTransfer", responses=_ERRORS)
def reject_transfer_route(
    transfer_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession
) -> TransferRead:
    """Dismiss a candidate; its rows stay booked as imported (idempotent)."""
    with db.begin():
        match = reject_transfer(db, workspace.id, transfer_id)
        return _read(transfer_detail(db, workspace.id, match))
