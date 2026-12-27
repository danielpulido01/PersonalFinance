"""Which events can be two legs of one transfer (blueprint section 4, step 5). Pure.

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

The events come from :mod:`app.ledger.transfer_proposals`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final

from app.ledger.enums import AccountSubtype, TransferKind
from app.market_data.fx import USD_CRC, executed_conversion

DEFAULT_WINDOW_BUSINESS_DAYS: Final = 3
#: Max relative distance between an implied executed rate and a recorded reference rate.
CROSS_CURRENCY_TOLERANCE: Final = Decimal("0.03")
_SCORE_QUANTUM: Final = Decimal("0.0001")
_MIN_REFERENCE_LEN: Final = 4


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
