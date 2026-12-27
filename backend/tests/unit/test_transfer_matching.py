"""Pure transfer matching rules (SYNTHETIC amounts only)."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any, cast

import pytest

from app.core.errors import AppError
from app.ledger import transfers
from app.ledger.enums import AccountSubtype, TransferKind
from app.ledger.transfer_matching import (
    TransferLeg,
    business_days_between,
    calendar_span,
    evaluate_pair,
    find_candidates,
    references_match,
)
from tests.support.api import assert_app_error

BANK = uuid.uuid4()
CARD = uuid.uuid4()
SAVINGS = uuid.uuid4()
BANK_CRC = uuid.uuid4()


def leg(
    account: uuid.UUID,
    day: date,
    amount: str,
    currency: str = "USD",
    *,
    subtype: str | None = None,
    reference: str | None = None,
    description: str | None = None,
) -> TransferLeg:
    if subtype is None:
        subtype = AccountSubtype.CREDIT_CARD if account == CARD else AccountSubtype.CHECKING
    return TransferLeg(
        event_id=uuid.uuid4(),
        account_id=account,
        account_subtype=subtype,
        booked_date=day,
        amount=Decimal(amount),
        currency=currency,
        reference=reference,
        description=description,
    )


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (date(2026, 3, 9), date(2026, 3, 9), 0),  # same Monday
        (date(2026, 3, 9), date(2026, 3, 12), 3),  # Mon -> Thu
        (date(2026, 3, 13), date(2026, 3, 16), 1),  # Fri -> Mon
        (date(2026, 3, 14), date(2026, 3, 15), 0),  # Sat -> Sun
        (date(2026, 3, 16), date(2026, 3, 13), 1),  # order does not matter
        (date(2026, 3, 2), date(2026, 3, 16), 10),  # two weeks
    ],
)
def test_business_days_between(a: date, b: date, expected: int) -> None:
    assert business_days_between(a, b) == expected


def test_calendar_span_covers_window() -> None:
    for window in range(0, 16):
        start = date(2026, 3, 13)  # Friday: worst case before a weekend
        end = start + calendar_span(window)
        assert business_days_between(start, end) >= window


def test_card_repayment_is_a_high_confidence_transfer() -> None:
    out = leg(BANK, date(2026, 3, 10), "-500.00", reference="PAY0310")
    inn = leg(CARD, date(2026, 3, 12), "500.00", reference="pay0310")
    cand = evaluate_pair(out, inn)
    assert cand is not None
    assert cand.kind is TransferKind.CARD_REPAYMENT
    assert cand.reference_match and not cand.cross_currency
    assert cand.business_days == 2
    assert Decimal("0.8") < cand.score <= 1


def test_card_purchase_is_not_a_transfer_without_reference() -> None:
    purchase = leg(CARD, date(2026, 3, 10), "-50.00", description="SYNTHETIC GROCERY")
    deposit = leg(BANK, date(2026, 3, 10), "50.00", description="SYNTHETIC REFUND")
    assert evaluate_pair(purchase, deposit) is None


def test_card_cash_advance_needs_reference_evidence() -> None:
    advance = leg(CARD, date(2026, 3, 10), "-200.00", reference="ADV0001")
    deposit = leg(BANK, date(2026, 3, 11), "200.00", description="CASH ADVANCE ADV0001")
    cand = evaluate_pair(advance, deposit)
    assert cand is not None and cand.kind is TransferKind.CARD_CASH_ADVANCE


@pytest.mark.parametrize(
    ("out_amount", "in_amount", "in_day"),
    [
        ("-100.00", "100.01", date(2026, 3, 10)),  # amount differs
        ("-100.00", "-100.00", date(2026, 3, 10)),  # same sign
        ("-100.00", "100.00", date(2026, 3, 16)),  # 4 business days > default window 3
    ],
)
def test_non_matching_pairs(out_amount: str, in_amount: str, in_day: date) -> None:
    out = leg(BANK, date(2026, 3, 10), out_amount)
    inn = leg(SAVINGS, in_day, in_amount, subtype=AccountSubtype.SAVINGS)
    assert evaluate_pair(out, inn) is None


def test_window_is_configurable() -> None:
    out = leg(BANK, date(2026, 3, 10), "-100.00")
    inn = leg(SAVINGS, date(2026, 3, 16), "100.00", subtype=AccountSubtype.SAVINGS)
    assert evaluate_pair(out, inn, window_business_days=3) is None
    cand = evaluate_pair(out, inn, window_business_days=5)
    assert cand is not None and cand.kind is TransferKind.INTERNAL_TRANSFER


def test_same_account_never_matches() -> None:
    out = leg(BANK, date(2026, 3, 10), "-100.00")
    inn = leg(BANK, date(2026, 3, 10), "100.00")
    assert evaluate_pair(out, inn) is None


def test_reference_and_closeness_raise_score() -> None:
    base = leg(BANK, date(2026, 3, 10), "-100.00", reference="R-77")
    near = evaluate_pair(base, leg(SAVINGS, date(2026, 3, 10), "100.00"))
    far = evaluate_pair(base, leg(SAVINGS, date(2026, 3, 13), "100.00"))
    ref = evaluate_pair(base, leg(SAVINGS, date(2026, 3, 13), "100.00", reference="r-77"))
    assert near and far and ref
    assert near.score > far.score
    assert ref.score > far.score


def test_references_match_inside_description() -> None:
    a = leg(BANK, date(2026, 3, 10), "-1", reference="SYN0004")
    b = leg(CARD, date(2026, 3, 10), "1", description="PAGO TARJETA syn0004")
    assert references_match(a, b)
    short = leg(BANK, date(2026, 3, 10), "-1", reference="AB")
    assert not references_match(short, leg(CARD, date(2026, 3, 10), "1", description="ABC"))


def test_short_equal_references_do_not_match() -> None:
    """Generic short references ("1", "TRF") are not evidence even when equal."""
    for ref in ("1", "TRF"):
        a = leg(BANK, date(2026, 3, 10), "-1", reference=ref)
        b = leg(CARD, date(2026, 3, 10), "1", reference=ref.lower())
        assert not references_match(a, b)
    assert references_match(
        leg(BANK, date(2026, 3, 10), "-1", reference="TRF1"),
        leg(CARD, date(2026, 3, 10), "1", reference="trf1"),
    )


def test_cross_currency_needs_evidence_beyond_amounts() -> None:
    out = leg(BANK_CRC, date(2026, 3, 12), "-300000.00", "CRC")
    inn = leg(SAVINGS, date(2026, 3, 13), "580.00", subtype=AccountSubtype.SAVINGS)
    # Both executed amounts alone, no reference and no reference rate: not proposed.
    assert evaluate_pair(out, inn) is None
    # A recorded reference rate close to the implied executed rate makes it plausible.
    cand = evaluate_pair(out, inn, reference_rate=Decimal("510.25"))
    assert cand is not None and cand.cross_currency
    assert cand.implied_rate == Decimal("517.241379310345")
    assert cand.score < Decimal("0.9")  # cross-currency is never high confidence
    # Far from the reference rate (>3%) and no reference: not proposed.
    assert evaluate_pair(out, inn, reference_rate=Decimal("600")) is None


def test_cross_currency_with_reference_only() -> None:
    out = leg(
        SAVINGS, date(2026, 3, 12), "-100.00", subtype=AccountSubtype.SAVINGS, reference="FX-01"
    )
    inn = leg(BANK_CRC, date(2026, 3, 12), "51000.00", "CRC", reference="FX-01")
    cand = evaluate_pair(out, inn)
    assert cand is not None and cand.cross_currency and cand.reference_rate is None
    assert cand.evidence()["inflow_amount"] == "51000.00"


def test_find_candidates_dedupes_pairs_and_reports_ambiguity() -> None:
    out = leg(BANK, date(2026, 3, 10), "-100.00")
    in1 = leg(CARD, date(2026, 3, 11), "100.00")
    in2 = leg(CARD, date(2026, 3, 12), "100.00")
    pool = [out, in1, in2]
    found = find_candidates(pool, pool)
    pairs = {(c.outflow.event_id, c.inflow.event_id) for c in found}
    assert pairs == {(out.event_id, in1.event_id), (out.event_id, in2.event_id)}


def test_executed_rate_needs_usd_and_crc() -> None:
    day = date(2026, 3, 10)
    out, into = leg(BANK, day, "-10", "USD"), leg(SAVINGS, day, "9", "EUR")
    unused = cast(Any, None)
    with pytest.raises(AppError) as exc:
        transfers._executed_rate(unused, unused, out, into, day)
    assert_app_error(
        exc.value,
        422,
        "unsupported_currency_pair",
        "Cross-currency transfers support USD/CRC only.",
    )
