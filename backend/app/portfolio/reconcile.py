"""Broker snapshot reconciliation (pure; blueprint sections 4 step 7, 5.1 and 6 "Position qty").

* Positions: ``computed = opening quantity + signed executions (+ supported corporate
  actions: none in the MVP)`` is compared with the reported end position.
* Broker cash: the ledger balance of the broker cash account is compared with the reported
  ending cash.

Every check returns an explicit status; missing inputs give ``unverified`` (never
``matched``), and an unsupported corporate action gives ``blocked``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from app.core.money import decimal_to_str

CheckStatus = Literal["matched", "discrepancy", "unverified", "blocked"]

#: Reasons attached to non-matched checks (stable codes).
REASON_QUANTITY_DIFFERS = "quantity_differs"
REASON_OPENING_UNKNOWN = "opening_position_unknown"
REASON_CORPORATE_ACTION = "unsupported_corporate_action"
REASON_POSITIONS_NOT_REPORTED = "positions_not_reported"
REASON_BALANCE_DIFFERS = "balance_differs"
REASON_PENDING_REVIEW = "events_pending_review"
REASON_CASH_NOT_REPORTED = "cash_not_reported"


@dataclass(frozen=True)
class ReconciliationItem:
    kind: Literal["position", "cash"]
    account_id: uuid.UUID
    currency: str
    as_of: date | None
    status: CheckStatus
    reported: Decimal | None
    computed: Decimal | None
    instrument_id: uuid.UUID | None = None
    reasons: tuple[str, ...] = ()
    #: Cash effect of imported events kept for review (not in the ledger yet).
    pending: Decimal | None = None

    @property
    def difference(self) -> Decimal | None:
        if self.reported is None or self.computed is None:
            return None
        return self.reported - self.computed

    def as_json(self) -> dict[str, Any]:
        def s(value: Decimal | None) -> str | None:
            return decimal_to_str(value) if value is not None else None

        diff = self.difference
        return {
            "kind": self.kind,
            "account_id": str(self.account_id),
            "instrument_id": str(self.instrument_id) if self.instrument_id else None,
            "currency": self.currency,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "status": self.status,
            "reported": s(self.reported),
            "computed": s(self.computed),
            "difference": s(diff),
            "pending": s(self.pending),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class PositionInput:
    """Everything needed to check one (account, instrument) position."""

    account_id: uuid.UUID
    instrument_id: uuid.UUID
    currency: str
    as_of: date | None
    reported: Decimal | None
    #: Quantity of the latest earlier reported snapshot (``None``: none, treated as flat).
    opening: Decimal | None
    executions: Sequence[Decimal] = field(default_factory=tuple)
    #: Sold more than the imported history holds (an unknown-basis lot was opened).
    opening_unknown: bool = False
    corporate_action_blocked: bool = False
    positions_reported: bool = True


def reconcile_position(p: PositionInput) -> ReconciliationItem:
    computed = (p.opening or Decimal(0)) + sum(p.executions, Decimal(0))
    reported = p.reported
    if reported is None and p.positions_reported:
        reported = Decimal(0)  # section present but no row: the broker reports a flat position
    status: CheckStatus
    reasons: list[str] = []
    if p.corporate_action_blocked:
        status = "blocked"
        reasons.append(REASON_CORPORATE_ACTION)
    elif not p.positions_reported:
        status = "unverified"
        reasons.append(REASON_POSITIONS_NOT_REPORTED)
    elif p.opening_unknown and computed != reported:
        status = "unverified"
        reasons.append(REASON_OPENING_UNKNOWN)
    elif computed == reported:
        status = "matched"
    else:
        status = "discrepancy"
        reasons.append(REASON_QUANTITY_DIFFERS)
    return ReconciliationItem(
        kind="position",
        account_id=p.account_id,
        instrument_id=p.instrument_id,
        currency=p.currency,
        as_of=p.as_of,
        status=status,
        reported=reported,
        computed=computed,
        reasons=tuple(reasons),
    )


def reconcile_cash(
    *,
    account_id: uuid.UUID,
    currency: str,
    as_of: date | None,
    reported: Decimal | None,
    ledger: Decimal,
    pending: Decimal,
) -> ReconciliationItem:
    status: CheckStatus
    reasons: list[str] = []
    if reported is None:
        status = "unverified"
        reasons.append(REASON_CASH_NOT_REPORTED)
    elif ledger == reported:
        status = "matched"
    else:
        status = "discrepancy"
        reasons.append(REASON_BALANCE_DIFFERS)
        if pending != 0:
            reasons.append(REASON_PENDING_REVIEW)
    return ReconciliationItem(
        kind="cash",
        account_id=account_id,
        currency=currency,
        as_of=as_of,
        status=status,
        reported=reported,
        computed=ledger,
        pending=pending if pending != 0 else None,
        reasons=tuple(reasons),
    )


def overall_status(items: Iterable[ReconciliationItem]) -> CheckStatus:
    """``discrepancy`` > ``blocked`` > ``unverified`` > ``matched`` (empty: ``unverified``)."""
    statuses = {i.status for i in items}
    order: tuple[CheckStatus, ...] = ("discrepancy", "blocked", "unverified")
    for status in order:
        if status in statuses:
            return status
    return "matched" if statuses else "unverified"
