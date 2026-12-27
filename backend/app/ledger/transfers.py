"""Internal transfer matching and confirmation (blueprint section 3 and section 4, step 5).

Candidates (``private.transfer_match`` rows with status ``proposed``) pair an **outflow** event
(``event_a``, amount < 0) with an **inflow** event (``event_b``, amount > 0) in two different
owner cash/card accounts. An event is a bank/card statement row or a broker cash **deposit or
withdrawal**; other broker cash (dividends, withholding tax, interest, fees) is income or expense
and is never a candidate. Rules:

* opposite sign, same absolute amount and currency, booked within a configurable window of
  business days (Mon-Fri; default 3, ``Settings.transfer_match_window_business_days``);
* a matching reference (same reference on both rows, or one row's reference inside the other
  row's description) raises the confidence score;
* **cross-currency** pairs (USD <-> CRC) are proposed only with evidence of both executed
  amounts (the two statement rows themselves) *and* either a matching reference or an implied
  executed rate within :data:`CROSS_CURRENCY_TOLERANCE` of a recorded reference rate. The
  reference rate only gates plausibility; it is never booked. No rate or fee is invented;
* card **purchases** (card outflows) are consumption, never transfer candidates, unless a
  matching reference proves a cash advance into an owner account. A payment *into* the card
  from a bank account is a card repayment (internal transfer, not consumption).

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
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.models import Workspace
from app.ingestion.models import SourceEvent
from app.ledger.domain import DraftEntry, DraftPosting, SourceLink
from app.ledger.enums import (
    AccountStatus,
    AccountSubtype,
    AccountType,
    EntrySourceRole,
    EntryStatus,
    EntryType,
    TransferKind,
    TransferMatchStatus,
)
from app.ledger.models import Account, EntrySource, JournalEntry, TransferMatch
from app.ledger.service import (
    audit,
    balance_with_rounding,
    correct_entry,
    transfer_clearing_account,
)
from app.market_data.fx import USD_CRC, executed_conversion
from app.market_data.models import FxRate, PriceKind

DEFAULT_WINDOW_BUSINESS_DAYS: Final = 3
#: Max relative distance between an implied executed rate and a recorded reference rate.
CROSS_CURRENCY_TOLERANCE: Final = Decimal("0.03")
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
_SCORE_QUANTUM: Final = Decimal("0.0001")
_MIN_REFERENCE_LEN: Final = 4


def _err(code: str, message: str, status: int) -> AppError:
    return AppError(code, message, status_code=status)


# --------------------------------------------------------------------------- pure matching


@dataclass(frozen=True)
class TransferLeg:
    """One statement event as the matcher sees it. ``amount`` > 0 is money into the account."""

    event_id: uuid.UUID
    account_id: uuid.UUID
    account_subtype: str
    booked_date: date
    amount: Decimal
    currency: str
    reference: str | None = None
    description: str | None = None

    @property
    def is_card(self) -> bool:
        return self.account_subtype == AccountSubtype.CREDIT_CARD


@dataclass(frozen=True)
class Candidate:
    outflow: TransferLeg
    inflow: TransferLeg
    score: Decimal
    kind: TransferKind
    business_days: int
    reference_match: bool
    cross_currency: bool
    implied_rate: Decimal | None = None
    reference_rate: Decimal | None = None

    def evidence(self) -> dict[str, Any]:
        def s(value: Decimal | None) -> str | None:
            return None if value is None else format(value, "f")

        return {
            "kind": self.kind.value,
            "business_days": self.business_days,
            "reference_match": self.reference_match,
            "cross_currency": self.cross_currency,
            "outflow_amount": s(self.outflow.amount),
            "outflow_currency": self.outflow.currency,
            "inflow_amount": s(self.inflow.amount),
            "inflow_currency": self.inflow.currency,
            "implied_rate": s(self.implied_rate),
            "reference_rate": s(self.reference_rate),
        }


def business_days_between(a: date, b: date) -> int:
    """Weekdays (Mon-Fri) in ``(min(a, b), max(a, b)]``: Friday -> Monday is 1 business day."""
    start, end = (a, b) if a <= b else (b, a)
    days = (end - start).days
    weeks, rest = divmod(days, 7)
    count = weeks * 5
    for i in range(1, rest + 1):
        if (start + timedelta(days=weeks * 7 + i)).weekday() < 5:
            count += 1
    return count


def calendar_span(window_business_days: int) -> timedelta:
    """Calendar days that always cover ``window_business_days`` business days (with weekends)."""
    return timedelta(days=window_business_days + 2 * (window_business_days // 5 + 1))


def _norm(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def references_match(a: TransferLeg, b: TransferLeg) -> bool:
    """Same reference, or one row's reference quoted in the other's description.

    References shorter than ``_MIN_REFERENCE_LEN`` (e.g. "1", "TRF") are too generic to count.
    """
    ra, rb = _norm(a.reference), _norm(b.reference)
    if len(ra) >= _MIN_REFERENCE_LEN and ra == rb:
        return True
    for ref, other in ((ra, b), (rb, a)):
        if len(ref) >= _MIN_REFERENCE_LEN and ref in _norm(other.description):
            return True
    return False


def transfer_kind(outflow: TransferLeg, inflow: TransferLeg) -> TransferKind:
    if inflow.is_card and not outflow.is_card:
        return TransferKind.CARD_REPAYMENT
    if outflow.is_card and not inflow.is_card:
        return TransferKind.CARD_CASH_ADVANCE
    return TransferKind.INTERNAL_TRANSFER


def implied_usd_crc_rate(outflow: TransferLeg, inflow: TransferLeg) -> Decimal | None:
    """CRC per USD implied by the two executed amounts (``None`` unless the pair is USD/CRC)."""
    if {outflow.currency, inflow.currency} != {USD_CRC.base, USD_CRC.quote}:
        return None
    conversion = executed_conversion(
        sold_amount=-outflow.amount,
        sold_currency=outflow.currency,
        bought_amount=inflow.amount,
        bought_currency=inflow.currency,
        trade_date=min(outflow.booked_date, inflow.booked_date),
    )
    return conversion.gross_rate


def evaluate_pair(
    outflow: TransferLeg,
    inflow: TransferLeg,
    *,
    window_business_days: int = DEFAULT_WINDOW_BUSINESS_DAYS,
    reference_rate: Decimal | None = None,
) -> Candidate | None:
    """Score one (outflow, inflow) pair, or ``None`` when it is not a plausible transfer.

    ``reference_rate`` (CRC per USD) is only used to judge cross-currency plausibility.
    """
    if outflow.account_id == inflow.account_id or outflow.event_id == inflow.event_id:
        return None
    if not (outflow.amount < 0 < inflow.amount):
        return None
    bdays = business_days_between(outflow.booked_date, inflow.booked_date)
    if bdays > window_business_days:
        return None
    ref = references_match(outflow, inflow)
    kind = transfer_kind(outflow, inflow)
    if kind is TransferKind.CARD_CASH_ADVANCE and not ref:
        return None  # card outflows are purchases (consumption) unless a reference proves it
    date_factor = Decimal(1) - Decimal(bdays) / Decimal(window_business_days + 1)
    if outflow.currency == inflow.currency:
        if -outflow.amount != inflow.amount:
            return None
        score = Decimal("0.55") + Decimal("0.25") * date_factor + (Decimal("0.20") if ref else 0)
        return Candidate(outflow, inflow, _q(score), kind, bdays, ref, cross_currency=False)
    implied = implied_usd_crc_rate(outflow, inflow)
    if implied is None:
        return None
    plausible = (
        reference_rate is not None
        and reference_rate > 0
        and abs(implied / reference_rate - 1) <= CROSS_CURRENCY_TOLERANCE
    )
    if not (ref or plausible):
        return None
    score = (
        Decimal("0.35")
        + Decimal("0.15") * date_factor
        + (Decimal("0.25") if ref else 0)
        + (Decimal("0.15") if plausible else 0)
    )
    return Candidate(
        outflow,
        inflow,
        _q(score),
        kind,
        bdays,
        ref,
        cross_currency=True,
        implied_rate=implied,
        reference_rate=reference_rate,
    )


def _q(value: Decimal) -> Decimal:
    return value.quantize(_SCORE_QUANTUM)


def find_candidates(
    new_legs: Sequence[TransferLeg],
    pool: Sequence[TransferLeg],
    *,
    window_business_days: int = DEFAULT_WINDOW_BUSINESS_DAYS,
    reference_rate_for: Any = None,
) -> list[Candidate]:
    """All plausible pairs between ``new_legs`` and ``pool`` (which may include them), once each.

    ``reference_rate_for(day)`` returns a CRC-per-USD reference rate or ``None``.
    """
    seen: set[frozenset[uuid.UUID]] = set()
    out: list[Candidate] = []
    for leg in new_legs:
        for other in pool:
            key = frozenset((leg.event_id, other.event_id))
            if len(key) < 2 or key in seen:
                continue
            outflow, inflow = (leg, other) if leg.amount < 0 else (other, leg)
            rate = None
            if outflow.currency != inflow.currency and reference_rate_for is not None:
                rate = reference_rate_for(min(outflow.booked_date, inflow.booked_date))
            cand = evaluate_pair(
                outflow, inflow, window_business_days=window_business_days, reference_rate=rate
            )
            if cand is not None:
                seen.add(key)
                out.append(cand)
    return out


# --------------------------------------------------------------------------- DB: proposals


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
    row = session.execute(
        select(FxRate.base_currency, FxRate.rate)
        .where(
            or_(
                (FxRate.base_currency == "USD") & (FxRate.quote_currency == "CRC"),
                (FxRate.base_currency == "CRC") & (FxRate.quote_currency == "USD"),
            ),
            FxRate.price_kind.in_([PriceKind.REFERENCE, PriceKind.MID]),
            FxRate.rate_date <= day,
            FxRate.rate_date >= day - timedelta(days=REFERENCE_RATE_LOOKBACK_DAYS),
        )
        .order_by(FxRate.rate_date.desc(), FxRate.revision.desc(), FxRate.id)
        .limit(1)
    ).first()
    if row is None:
        return None
    base, rate = row
    return rate if base == "USD" else Decimal(1) / rate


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


# --------------------------------------------------------------------------- DB: decisions


@dataclass(frozen=True)
class ConfirmResult:
    match: TransferMatch
    entry_ids: tuple[uuid.UUID, ...]
    replayed: bool


def _lock_match(session: Session, workspace_id: uuid.UUID, match_id: uuid.UUID) -> TransferMatch:
    match = session.scalars(
        select(TransferMatch)
        .where(TransferMatch.workspace_id == workspace_id, TransferMatch.id == match_id)
        .with_for_update()
    ).first()
    if match is None:
        raise _err("not_found", "The transfer candidate was not found.", 404)
    return match


def _active_entry(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> JournalEntry:
    entry = session.scalars(
        select(JournalEntry)
        .join(
            EntrySource,
            (EntrySource.workspace_id == JournalEntry.workspace_id)
            & (EntrySource.entry_id == JournalEntry.id),
        )
        .where(
            EntrySource.workspace_id == workspace_id,
            EntrySource.source_event_id == event_id,
            EntrySource.active.is_(True),
            EntrySource.role != EntrySourceRole.SPLIT,
            JournalEntry.status == EntryStatus.POSTED,
        )
    ).first()
    if entry is None:
        raise _err("event_not_booked", "A transfer leg is not booked in the ledger.", 409)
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
        raise _err(
            "unsupported_currency_pair", "Cross-currency transfers support USD/CRC only.", 422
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
        raise _err("transfer_match_rejected", "This transfer candidate was rejected.", 409)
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
        raise _err("event_already_matched", "A leg already belongs to a confirmed transfer.", 409)
    workspace = session.get(Workspace, workspace_id)
    out_event = session.get(SourceEvent, match.event_a)
    in_event = session.get(SourceEvent, match.event_b)
    assert workspace is not None and out_event is not None and in_event is not None  # noqa: S101
    outflow, inflow = _leg_from_event(session, out_event), _leg_from_event(session, in_event)
    entries = {
        leg.event_id: _active_entry(session, workspace_id, leg.event_id)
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
        raise _err(
            "transfer_already_confirmed", "A confirmed transfer cannot be rejected here.", 409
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
