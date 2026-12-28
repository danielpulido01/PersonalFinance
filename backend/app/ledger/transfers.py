"""Confirm or reject proposed internal transfers (blueprint section 3 and section 4, step 5).

Candidates are proposed by :mod:`app.ledger.transfer_proposals`.
Nothing is confirmed automatically: every candidate - and in particular an ambiguous one (an
event appearing in more than one proposal) - needs ``POST /transfers/{id}/confirm``.

Confirmation re-points the two imported entries (statement account vs review suspense) by
reversal + replacement (:func:`app.ledger.service.correct_entry`): each leg is replaced, on its
own booked date, by a ``transfer`` entry against the per-currency "Transfers in transit"
clearing account, which nets to zero once both legs are booked. Per-account movements and dates
do not change, so statement reconciliation is unaffected. Cross-currency legs are booked at the
**executed** rate implied by the two amounts (stored as an ``actual`` ``market.fx_rate`` with
source ``transfer:<match id>``), plus an explicit rounding line when conversion leaves one
minor unit. An event is in at most one confirmed match (partial unique indexes); confirming a
match rejects the other proposals that share one of its events.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.audit import audit
from app.core.errors import AppError
from app.core.models import Workspace
from app.core.scoped import get_scoped
from app.ingestion.models import SourceEvent
from app.ledger.accounts import transfer_clearing_account
from app.ledger.domain import DraftEntry, DraftPosting, SourceLink
from app.ledger.enums import EntryType, TransferMatchStatus
from app.ledger.models import Account, JournalEntry, TransferMatch
from app.ledger.queries import active_entry
from app.ledger.service import balance_with_rounding, correct_entry
from app.ledger.transfer_matching import TransferLeg, implied_usd_crc_rate
from app.market_data.fx import USD_CRC
from app.market_data.models import FxRate, PriceKind


@dataclass(frozen=True)
class ConfirmResult:
    match: TransferMatch
    entry_ids: tuple[uuid.UUID, ...]
    replayed: bool


def _lock_match(session: Session, workspace_id: uuid.UUID, match_id: uuid.UUID) -> TransferMatch:
    return get_scoped(
        session,
        TransferMatch,
        match_id,
        workspace_id,
        message="The transfer candidate was not found.",
        for_update=True,
    )


def _booked_entry(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> JournalEntry:
    entry = active_entry(session, workspace_id, event_id)
    if entry is None:
        raise AppError(
            "event_not_booked", "A transfer leg is not booked in the ledger.", status_code=409
        )
    return entry


def _leg_from_event(session: Session, event: SourceEvent) -> TransferLeg:
    account = session.get(Account, event.account_id)
    assert account is not None  # noqa: S101 - FK
    payload = event.canonical_payload
    return TransferLeg(
        event_id=event.id,
        account_id=event.account_id,
        account_subtype=account.subtype,
        booked_date=event.booked_date,
        amount=Decimal(str(payload["amount"])),
        currency=str(payload["currency"]),
        reference=payload.get("reference"),
        description=payload.get("description"),
    )


def _executed_rate(
    session: Session, match: TransferMatch, outflow: TransferLeg, inflow: TransferLeg, day: date
) -> uuid.UUID:
    """Record the executed USD/CRC rate implied by both legs (``actual``; never invented)."""
    rate = implied_usd_crc_rate(outflow, inflow)
    if rate is None:
        raise AppError(
            "unsupported_currency_pair",
            "Cross-currency transfers support USD/CRC only.",
            status_code=422,
        )
    source = f"transfer:{match.id}"
    existing = session.scalars(
        select(FxRate).where(FxRate.source == source, FxRate.price_kind == PriceKind.ACTUAL)
    ).first()
    if existing is not None:
        return existing.id
    row = FxRate(
        base_currency=USD_CRC.base,
        quote_currency=USD_CRC.quote,
        rate_date=day,
        price_kind=PriceKind.ACTUAL,
        rate=rate,
        source=source,
    )
    session.add(row)
    session.flush()
    return row.id


def _account_rate(entry: JournalEntry, account_id: uuid.UUID) -> uuid.UUID | None:
    for p in entry.postings:
        if p.account_id == account_id:
            return p.fx_rate_id
    return None


def confirm_transfer(
    session: Session, workspace_id: uuid.UUID, match_id: uuid.UUID, *, actor: str = "owner"
) -> ConfirmResult:
    """Confirm a proposed match and re-point both legs (see module docstring). Idempotent."""
    match = _lock_match(session, workspace_id, match_id)
    if match.status == TransferMatchStatus.CONFIRMED:
        ids = tuple(uuid.UUID(x) for x in match.evidence.get("entry_ids", []))
        return ConfirmResult(match, ids, replayed=True)
    if match.status != TransferMatchStatus.PROPOSED:
        raise AppError(
            "transfer_match_rejected", "This transfer candidate was rejected.", status_code=409
        )
    taken = session.scalar(
        select(func.count())
        .select_from(TransferMatch)
        .where(
            TransferMatch.workspace_id == workspace_id,
            TransferMatch.status == TransferMatchStatus.CONFIRMED,
            or_(
                TransferMatch.event_a.in_([match.event_a, match.event_b]),
                TransferMatch.event_b.in_([match.event_a, match.event_b]),
            ),
        )
    )
    if taken:
        raise AppError(
            "event_already_matched",
            "A leg already belongs to a confirmed transfer.",
            status_code=409,
        )
    workspace = session.get(Workspace, workspace_id)
    out_event = session.get(SourceEvent, match.event_a)
    in_event = session.get(SourceEvent, match.event_b)
    assert workspace is not None and out_event is not None and in_event is not None  # noqa: S101
    outflow, inflow = _leg_from_event(session, out_event), _leg_from_event(session, in_event)
    entries = {
        leg.event_id: _booked_entry(session, workspace_id, leg.event_id)
        for leg in (outflow, inflow)
    }
    first, second = sorted((outflow, inflow), key=lambda leg: (leg.booked_date, leg.amount >= 0))
    book = workspace.book_currency
    rates: dict[str, uuid.UUID | None] = {book: None}
    if outflow.currency != inflow.currency:
        executed = _executed_rate(session, match, outflow, inflow, first.booked_date)
        for ccy in (outflow.currency, inflow.currency):
            if ccy != book:
                rates[ccy] = executed
    elif first.currency != book:
        # Same non-book currency (e.g. CRC -> CRC with USD books): both legs, including the
        # second leg's own account posting, are valued at the first leg's recorded rate rather
        # than the rate recorded at the second leg's event time. Nothing changed hands between
        # currencies, so there is no FX gain/loss to book; one rate keeps the transit postings
        # netting to zero in book currency too. Native amounts are untouched; only the second
        # leg's book value may differ from its original suspense booking.
        rates[first.currency] = _account_rate(entries[first.event_id], first.account_id)
    clearing = transfer_clearing_account(session, workspace_id, first.currency)
    transit_rate = rates.get(first.currency)
    entry_ids: list[uuid.UUID] = []
    for index, leg in enumerate((first, second), start=1):
        transit_amount = -first.amount if index == 1 else first.amount
        draft = DraftEntry(
            effective_date=leg.booked_date,
            type=EntryType.TRANSFER,
            description=f"Internal transfer ({match.evidence.get('kind', 'transfer')})",
            postings=(
                DraftPosting(leg.account_id, leg.amount, leg.currency, rates.get(leg.currency)),
                DraftPosting(clearing.id, transit_amount, first.currency, transit_rate),
            ),
            sources=(SourceLink(leg.event_id),),
        )
        draft = balance_with_rounding(session, workspace_id, draft)
        result = correct_entry(
            session,
            workspace_id,
            entries[leg.event_id].id,
            idempotency_key=f"transfer:{match.id}:leg:{index}",
            reason_code="transfer_confirmed",
            replacement=draft,
            actor=actor,
        )
        assert result.replacement is not None  # noqa: S101 - replacement given
        entry_ids.append(result.replacement.id)
    confirmed_at = session.scalar(select(func.now()))  # query first: autoflush must not see
    match.status = TransferMatchStatus.CONFIRMED  # a confirmed status without confirmed_at
    match.confirmed_at = confirmed_at
    match.entry_id = entry_ids[-1]
    match.evidence = {
        **match.evidence,
        "entry_ids": [str(e) for e in entry_ids],
        "fx_rate_id": str(transit_rate) if transit_rate else None,
    }
    session.flush()
    superseded = session.scalars(
        select(TransferMatch)
        .where(
            TransferMatch.workspace_id == workspace_id,
            TransferMatch.status == TransferMatchStatus.PROPOSED,
            TransferMatch.id != match.id,
            or_(
                TransferMatch.event_a.in_([match.event_a, match.event_b]),
                TransferMatch.event_b.in_([match.event_a, match.event_b]),
            ),
        )
        .with_for_update()
    )
    for other in superseded:
        other.status = TransferMatchStatus.REJECTED
        other.evidence = {**other.evidence, "rejected_reason": "superseded"}
        audit(
            session,
            workspace_id,
            "transfer_match.rejected",
            "transfer_match",
            other.id,
            actor="system",
            reason_code="superseded",
        )
    audit(
        session, workspace_id, "transfer_match.confirmed", "transfer_match", match.id, actor=actor
    )
    session.flush()
    return ConfirmResult(match, tuple(entry_ids), replayed=False)


def reject_transfer(
    session: Session, workspace_id: uuid.UUID, match_id: uuid.UUID, *, actor: str = "owner"
) -> TransferMatch:
    """Reject a proposed match (idempotent). Confirmed transfers are undone by corrections."""
    match = _lock_match(session, workspace_id, match_id)
    if match.status == TransferMatchStatus.REJECTED:
        return match
    if match.status == TransferMatchStatus.CONFIRMED:
        # TODO(WI-09): undo a confirmed transfer through the transaction corrections flow.
        raise AppError(
            "transfer_already_confirmed",
            "A confirmed transfer cannot be rejected here.",
            status_code=409,
        )
    match.status = TransferMatchStatus.REJECTED
    match.evidence = {**match.evidence, "rejected_reason": "owner"}
    audit(
        session,
        workspace_id,
        "transfer_match.rejected",
        "transfer_match",
        match.id,
        actor=actor,
        reason_code="owner",
    )
    session.flush()
    return match


# --------------------------------------------------------------------------- reading candidates


@dataclass(frozen=True)
class LegDetail:
    """One side of a transfer: the imported event and its account."""

    source_event_id: uuid.UUID
    account_id: uuid.UUID
    account_label: str
    account_subtype: str
    booked_date: date
    amount: Decimal
    currency: str
    description: str | None
    reference: str | None


@dataclass(frozen=True)
class TransferDetail:
    match: TransferMatch
    outflow: LegDetail
    inflow: LegDetail
    #: An event of this open candidate is also in another open candidate.
    ambiguous: bool


def transfers(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    status: TransferMatchStatus | None = None,
    account_id: uuid.UUID | None = None,
    limit: int,
) -> list[TransferDetail]:
    """Transfer candidates with both legs, best score first."""
    stmt = select(TransferMatch).where(TransferMatch.workspace_id == workspace_id)
    if status is not None:
        stmt = stmt.where(TransferMatch.status == status)
    if account_id is not None:
        in_account = select(SourceEvent.id).where(
            SourceEvent.workspace_id == workspace_id, SourceEvent.account_id == account_id
        )
        stmt = stmt.where(
            or_(TransferMatch.event_a.in_(in_account), TransferMatch.event_b.in_(in_account))
        )
    matches = session.scalars(
        stmt.order_by(TransferMatch.match_score.desc(), TransferMatch.id).limit(limit)
    ).all()
    return _details(session, workspace_id, matches)


def transfer_detail(
    session: Session, workspace_id: uuid.UUID, match: TransferMatch
) -> TransferDetail:
    return _details(session, workspace_id, [match])[0]


def _details(
    session: Session, workspace_id: uuid.UUID, matches: Sequence[TransferMatch]
) -> list[TransferDetail]:
    if not matches:
        return []
    event_ids = {m.event_a for m in matches} | {m.event_b for m in matches}
    rows = session.execute(
        select(SourceEvent, Account)
        .join(
            Account,
            (Account.workspace_id == SourceEvent.workspace_id)
            & (Account.id == SourceEvent.account_id),
        )
        .where(SourceEvent.workspace_id == workspace_id, SourceEvent.id.in_(event_ids))
    )
    legs = {event.id: _leg_detail(event, account) for event, account in rows}
    ambiguous = _ambiguous_ids(session, workspace_id, matches)
    return [
        TransferDetail(m, legs[m.event_a], legs[m.event_b], ambiguous=m.id in ambiguous)
        for m in matches
    ]


def _leg_detail(event: SourceEvent, account: Account) -> LegDetail:
    p = event.canonical_payload
    return LegDetail(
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


def _ambiguous_ids(
    session: Session, workspace_id: uuid.UUID, matches: Sequence[TransferMatch]
) -> set[uuid.UUID]:
    open_ids = [m for m in matches if m.status == TransferMatchStatus.PROPOSED]
    if not open_ids:
        return set()
    events = {m.event_a for m in open_ids} | {m.event_b for m in open_ids}
    counts: dict[uuid.UUID, int] = {}
    for col in (TransferMatch.event_a, TransferMatch.event_b):
        for event_id, n in session.execute(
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
