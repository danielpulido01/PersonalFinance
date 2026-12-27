"""Propose internal transfers among imported events (blueprint section 4, step 5).

The matching rules are in :mod:`app.ledger.transfer_matching`. Event payloads are read tolerantly:
an event without a readable amount or currency is not a candidate. Confirmation
(:mod:`app.ledger.transfers`) reads them strictly.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.ingestion.models import SourceEvent
from app.ledger.enums import AccountStatus, AccountSubtype, AccountType, TransferMatchStatus
from app.ledger.models import Account, TransferMatch
from app.ledger.service import audit
from app.ledger.transfer_matching import (
    DEFAULT_WINDOW_BUSINESS_DAYS,
    TransferLeg,
    calendar_span,
    find_candidates,
)
from app.market_data.fx import USD_CRC
from app.market_data.fx_store import latest_stored_reference

#: How far back a reference rate may be for the cross-currency plausibility check.
REFERENCE_RATE_LOOKBACK_DAYS: Final = 7
#: Accounts whose statement rows can be one leg of an internal transfer.
TRANSFERABLE_SUBTYPES: Final = frozenset(
    {
        AccountSubtype.CHECKING,
        AccountSubtype.SAVINGS,
        AccountSubtype.CASH,
        AccountSubtype.CREDIT_CARD,
        AccountSubtype.BROKER_CASH,
    }
)
CASH_EVENT_TYPE: Final = "cash_transaction"
BROKER_CASH_EVENT_TYPE: Final = "broker_cash"
#: ``kind`` of the broker cash events that move money across the portfolio boundary.
BROKER_TRANSFER_KINDS: Final = frozenset({"deposit", "withdrawal"})


def _legs(session: Session, workspace_id: uuid.UUID, stmt: Any) -> list[TransferLeg]:
    rows = session.execute(stmt).all()
    legs = []
    for event, subtype in rows:
        payload = event.canonical_payload
        try:
            amount = Decimal(str(payload["amount"]))
            currency = str(payload["currency"])
        except (KeyError, ArithmeticError):
            continue
        legs.append(
            TransferLeg(
                event_id=event.id,
                account_id=event.account_id,
                account_subtype=subtype,
                booked_date=event.booked_date,
                amount=amount,
                currency=currency,
                reference=payload.get("reference"),
                description=payload.get("description"),
            )
        )
    return legs


def _eligible_events(workspace_id: uuid.UUID) -> Any:
    confirmed = (
        select(TransferMatch.event_a)
        .where(
            TransferMatch.workspace_id == workspace_id,
            TransferMatch.status == TransferMatchStatus.CONFIRMED,
        )
        .union(
            select(TransferMatch.event_b).where(
                TransferMatch.workspace_id == workspace_id,
                TransferMatch.status == TransferMatchStatus.CONFIRMED,
            )
        )
    )
    return (
        select(SourceEvent, Account.subtype)
        .join(
            Account,
            (Account.workspace_id == SourceEvent.workspace_id)
            & (Account.id == SourceEvent.account_id),
        )
        .where(
            SourceEvent.workspace_id == workspace_id,
            or_(
                SourceEvent.event_type == CASH_EVENT_TYPE,
                and_(
                    SourceEvent.event_type == BROKER_CASH_EVENT_TYPE,
                    SourceEvent.canonical_payload["kind"].astext.in_(sorted(BROKER_TRANSFER_KINDS)),
                ),
            ),
            Account.status == AccountStatus.ACTIVE,
            Account.type.in_([AccountType.ASSET, AccountType.LIABILITY]),
            Account.subtype.in_(sorted(TRANSFERABLE_SUBTYPES)),
            SourceEvent.id.not_in(confirmed),
        )
    )


def reference_usd_crc_rate(session: Session, day: date) -> Decimal | None:
    """Latest recorded reference/mid USD/CRC rate (CRC per USD) within the lookback window."""
    row = latest_stored_reference(
        session, USD_CRC, day, since=day - timedelta(days=REFERENCE_RATE_LOOKBACK_DAYS)
    )
    if row is None:
        return None
    return row.rate if row.base_currency == USD_CRC.base else Decimal(1) / row.rate


def propose_transfers(
    session: Session,
    workspace_id: uuid.UUID,
    event_ids: Iterable[uuid.UUID],
    *,
    window_business_days: int = DEFAULT_WINDOW_BUSINESS_DAYS,
    actor: str = "system",
) -> list[TransferMatch]:
    """Create ``proposed`` matches for ``event_ids`` against every eligible owner event.

    Runs in the caller's transaction. Pairs that already have a match row (any status) are not
    proposed again, so a rejected pairing stays rejected.
    """
    ids = sorted(set(event_ids))
    if not ids:
        return []
    base = _eligible_events(workspace_id)
    new_legs = _legs(session, workspace_id, base.where(SourceEvent.id.in_(ids)))
    if not new_legs:
        return []
    span = calendar_span(window_business_days)
    start = min(leg.booked_date for leg in new_legs) - span
    end = max(leg.booked_date for leg in new_legs) + span
    pool = _legs(session, workspace_id, base.where(SourceEvent.booked_date.between(start, end)))
    rates: dict[date, Decimal | None] = {}

    def rate_for(day: date) -> Decimal | None:
        if day not in rates:
            rates[day] = reference_usd_crc_rate(session, day)
        return rates[day]

    candidates = find_candidates(
        new_legs, pool, window_business_days=window_business_days, reference_rate_for=rate_for
    )
    if not candidates:
        return []
    involved = {c.outflow.event_id for c in candidates} | {c.inflow.event_id for c in candidates}
    existing = {
        (a, b)
        for a, b in session.execute(
            select(TransferMatch.event_a, TransferMatch.event_b).where(
                TransferMatch.workspace_id == workspace_id,
                or_(TransferMatch.event_a.in_(involved), TransferMatch.event_b.in_(involved)),
            )
        )
    }
    created = []
    for cand in candidates:
        pair = (cand.outflow.event_id, cand.inflow.event_id)
        if pair in existing:
            continue
        match = TransferMatch(
            workspace_id=workspace_id,
            event_a=cand.outflow.event_id,
            event_b=cand.inflow.event_id,
            match_score=cand.score,
            status=TransferMatchStatus.PROPOSED,
            evidence=cand.evidence(),
        )
        session.add(match)
        created.append(match)
    session.flush()
    for match in created:
        audit(
            session,
            workspace_id,
            "transfer_match.proposed",
            "transfer_match",
            match.id,
            actor=actor,
        )
    session.flush()
    return created
