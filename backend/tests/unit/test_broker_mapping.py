"""Pure broker mapping: FIFO lots, journal patterns, reconciliation, duplicate classification.

SYNTHETIC values only.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.ingestion.broker_staging import (
    CASH_NAMESPACE,
    TRADE_NAMESPACE,
    BrokerRowIdentity,
    broker_fingerprint,
    classify_broker_rows,
)
from app.ingestion.contracts import BrokerCashEvent
from app.ingestion.enums import StagedRowStatus
from app.portfolio.broker_journal import (
    TradeAccounts,
    buy_postings,
    cash_event_postings,
    sell_postings,
)
from app.portfolio.lots import OpenLot, allocate_fifo, pro_rata
from app.portfolio.reconcile import (
    PositionInput,
    overall_status,
    reconcile_cash,
    reconcile_position,
)

D = Decimal
ACC = TradeAccounts(
    cash=uuid.uuid4(), security=uuid.uuid4(), fees=uuid.uuid4(), realized=uuid.uuid4()
)
INSTRUMENT = uuid.uuid4()


def _sum(postings: tuple[object, ...]) -> Decimal:
    return sum((p.amount for p in postings), D(0))  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- FIFO


def test_fifo_partial_lot_allocates_pro_rata_and_last_slice_takes_remainder() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    lots = [OpenLot(a, D(10), D("1002.5")), OpenLot(b, D(5), D("250.61728"))]
    first = allocate_fifo(lots, D(4))
    assert first.basis_complete and first.allocated_cost == D("401")
    rest = allocate_fifo([OpenLot(a, D(6), D("601.5")), lots[1]], D(8))
    assert [s.quantity for s in rest.slices] == [D(6), D(2)]
    assert rest.slices[0].allocated_cost == D("601.5")  # empties the lot: exact remainder
    assert rest.slices[1].allocated_cost == D("100.24691200")


def test_fifo_shortfall_and_unknown_lot_mark_incomplete_basis() -> None:
    lot = OpenLot(uuid.uuid4(), D(2), D(20))
    short = allocate_fifo([lot], D(3))
    assert short.shortfall == D(1) and not short.basis_complete
    assert short.allocated_cost is None
    unknown = allocate_fifo([OpenLot(uuid.uuid4(), D(5), None)], D(1))
    assert unknown.shortfall == 0 and unknown.allocated_cost is None
    with pytest.raises(ValueError):
        allocate_fifo([lot], D(0))


@given(
    cost=st.decimals(min_value=D("0.01"), max_value=D("100000"), places=8),
    takes=st.lists(st.integers(min_value=1, max_value=7), min_size=1, max_size=6),
)
def test_fifo_allocations_of_a_lot_add_up_to_its_cost(cost: Decimal, takes: list[int]) -> None:
    total_qty = D(sum(takes))
    lot_id = uuid.uuid4()
    remaining_qty, remaining_cost = total_qty, cost
    allocated = D(0)
    for take in takes:
        result = allocate_fifo([OpenLot(lot_id, remaining_qty, remaining_cost)], D(take))
        piece = result.allocated_cost
        assert piece is not None
        allocated += piece
        remaining_qty -= take
        remaining_cost -= piece
    assert allocated == cost and remaining_qty == 0


def test_pro_rata_sums_exactly() -> None:
    shares = pro_rata(D("1"), [D(1), D(1), D(1)])
    assert sum(shares, D(0)) == D("1") and shares[0] == D("0.33333333")
    assert pro_rata(D(5), []) == []


# --------------------------------------------------------------------------- journal patterns


def test_buy_is_an_asset_exchange_with_commission_expensed() -> None:
    postings = buy_postings(
        accounts=ACC,
        instrument_id=INSTRUMENT,
        quantity=D(10),
        proceeds=D("-1002.5"),
        currency="USD",
        commission=D(-1),
    )
    assert _sum(postings) == 0
    by_account = {p.account_id: p for p in postings if p.account_id != ACC.cash}
    assert by_account[ACC.security].amount == D("1002.5")
    assert by_account[ACC.security].quantity == D(10)
    assert by_account[ACC.fees].amount == D(1)
    assert sum((p.amount for p in postings if p.account_id == ACC.cash), D(0)) == D("-1003.5")


def test_sell_credits_carrying_value_and_books_gain_or_loss() -> None:
    gain = sell_postings(
        accounts=ACC,
        instrument_id=INSTRUMENT,
        quantity=D(-4),
        proceeds=D(440),
        carrying_value=D(401),
        currency="USD",
        commission=D(-1),
    )
    assert _sum(gain) == 0
    amounts = {(p.account_id, p.amount) for p in gain}
    assert (ACC.security, D(-401)) in amounts and (ACC.realized, D(-39)) in amounts
    loss = sell_postings(
        accounts=ACC,
        instrument_id=INSTRUMENT,
        quantity=D(-1),
        proceeds=D(90),
        carrying_value=D(100),
        currency="USD",
    )
    assert _sum(loss) == 0 and (ACC.realized, D(10)) in {(p.account_id, p.amount) for p in loss}
    with pytest.raises(ValueError):
        sell_postings(
            accounts=ACC,
            instrument_id=INSTRUMENT,
            quantity=D(1),
            proceeds=D(1),
            carrying_value=D(1),
            currency="USD",
        )


ACC_FX = TradeAccounts(
    cash=uuid.uuid4(),
    security=uuid.uuid4(),
    fees=uuid.uuid4(),
    realized=uuid.uuid4(),
    commission_cash=uuid.uuid4(),
)
EUR_RATE = uuid.uuid4()


def test_book_currency_commission_on_a_foreign_trade_carries_no_fx_rate() -> None:
    """EUR trade, USD commission, USD book: only the EUR legs carry the EUR rate."""
    postings = buy_postings(
        accounts=ACC_FX,
        instrument_id=INSTRUMENT,
        quantity=D(10),
        proceeds=D(-500),
        currency="EUR",
        commission=D(-2),
        commission_currency="USD",
        fx_rate_id=EUR_RATE,
        commission_fx_rate_id=None,
    )
    fees = [p for p in postings if p.account_id in (ACC_FX.fees, ACC_FX.commission_cash)]
    assert {(p.currency, p.fx_rate_id) for p in fees} == {("USD", None)}
    trade = [p for p in postings if p.account_id in (ACC_FX.security, ACC_FX.cash)]
    assert {(p.currency, p.fx_rate_id) for p in trade} == {("EUR", EUR_RATE)}


def test_foreign_commission_on_a_book_currency_trade_carries_its_own_rate() -> None:
    """USD trade, EUR commission, USD book: the EUR commission legs get the EUR rate."""
    postings = sell_postings(
        accounts=ACC_FX,
        instrument_id=INSTRUMENT,
        quantity=D(-4),
        proceeds=D(440),
        carrying_value=D(401),
        currency="USD",
        commission=D("-1.5"),
        commission_currency="EUR",
        fx_rate_id=None,
        commission_fx_rate_id=EUR_RATE,
    )
    fees = [p for p in postings if p.account_id in (ACC_FX.fees, ACC_FX.commission_cash)]
    assert {(p.currency, p.fx_rate_id) for p in fees} == {("EUR", EUR_RATE)}
    assert sum((p.amount for p in fees), D(0)) == 0
    others = [p for p in postings if p not in fees]
    assert {(p.currency, p.fx_rate_id) for p in others} == {("USD", None)}


def test_same_currency_commission_uses_the_trade_rate() -> None:
    postings = buy_postings(
        accounts=ACC,
        instrument_id=INSTRUMENT,
        quantity=D(1),
        proceeds=D(-100),
        currency="EUR",
        commission=D(-1),
        commission_currency="EUR",
        fx_rate_id=EUR_RATE,
    )
    assert {p.fx_rate_id for p in postings} == {EUR_RATE}


def test_cash_event_postings_balance() -> None:
    counter = uuid.uuid4()
    postings = cash_event_postings(
        cash_account=ACC.cash, counter_account=counter, amount=D("-0.60"), currency="USD"
    )
    assert _sum(postings) == 0 and postings[0].amount == D("-0.60")
    with pytest.raises(ValueError):
        cash_event_postings(
            cash_account=ACC.cash, counter_account=counter, amount=D(0), currency="USD"
        )


# --------------------------------------------------------------------------- reconciliation


def _pos(**kw: object) -> PositionInput:
    base: dict[str, object] = {
        "account_id": uuid.uuid4(),
        "instrument_id": INSTRUMENT,
        "currency": "USD",
        "as_of": date(2026, 4, 30),
        "reported": D(6),
        "opening": None,
        "executions": (D(10), D(-4)),
    }
    base.update(kw)
    return PositionInput(**base)  # type: ignore[arg-type]


def test_position_statuses() -> None:
    assert reconcile_position(_pos()).status == "matched"
    off = reconcile_position(_pos(reported=D(7)))
    assert off.status == "discrepancy" and off.difference == D(1)
    assert reconcile_position(_pos(opening=D(1), reported=D(7))).status == "matched"
    unknown = reconcile_position(_pos(executions=(D(-3),), reported=D(2), opening_unknown=True))
    assert unknown.status == "unverified" and unknown.reasons == ("opening_position_unknown",)
    assert reconcile_position(_pos(corporate_action_blocked=True)).status == "blocked"
    missing = reconcile_position(_pos(reported=None, positions_reported=False))
    assert missing.status == "unverified" and missing.reported is None
    flat = reconcile_position(_pos(reported=None))  # sold out, no row reported
    assert flat.status == "discrepancy" and flat.reported == 0


def test_cash_statuses_and_overall() -> None:
    acct = uuid.uuid4()
    ok = reconcile_cash(
        account_id=acct, currency="USD", as_of=None, reported=D(5), ledger=D(5), pending=D(0)
    )
    bad = reconcile_cash(
        account_id=acct, currency="USD", as_of=None, reported=D(64), ledger=D(5), pending=D(59)
    )
    none = reconcile_cash(
        account_id=acct, currency="USD", as_of=None, reported=None, ledger=D(5), pending=D(0)
    )
    assert ok.status == "matched" and ok.as_json()["pending"] is None
    assert bad.status == "discrepancy" and bad.reasons == (
        "balance_differs",
        "events_pending_review",
    )
    assert bad.as_json()["difference"] == "59"
    assert none.status == "unverified"
    assert overall_status([ok]) == "matched"
    assert overall_status([ok, none]) == "unverified"
    assert overall_status([ok, none, bad]) == "discrepancy"
    assert overall_status([]) == "unverified"


# --------------------------------------------------------------------------- classification


def _cash(external_id: str | None, amount: str = "5000") -> BrokerCashEvent:
    return BrokerCashEvent(
        row_number=1,
        account_alias="ibkr-0123456789abcdef",
        kind="deposit",
        booked_date=date(2026, 4, 1),
        amount=D(amount),
        currency="USD",
        description="SYNTHETIC",
        external_id=external_id,
    )


def test_fingerprint_ignores_ids_and_descriptions_but_not_amounts() -> None:
    assert broker_fingerprint(_cash("1")) == broker_fingerprint(_cash("2"))
    assert broker_fingerprint(_cash("1")) != broker_fingerprint(_cash("1", "5000.01"))


def test_classification_rules() -> None:
    alias, fp = "ibkr-0123456789abcdef", "f" * 64
    existing = uuid.uuid4()
    rows = [
        BrokerRowIdentity(1, alias, TRADE_NAMESPACE, "T1", "a" * 64),  # already imported
        BrokerRowIdentity(2, alias, CASH_NAMESPACE, "C1", fp),
        BrokerRowIdentity(3, alias, CASH_NAMESPACE, "C2", fp),  # flagged overlap of row 2
        BrokerRowIdentity(4, alias, CASH_NAMESPACE, "C3", "b" * 64),
        BrokerRowIdentity(5, alias, CASH_NAMESPACE, "C3", "b" * 64),  # repeated ID
        BrokerRowIdentity(6, alias, CASH_NAMESPACE, None, "c" * 64),  # no ID, seen before
        BrokerRowIdentity(7, alias, CASH_NAMESPACE, "C4", fp),  # same content, not flagged
    ]
    out = {
        c.row_number: c
        for c in classify_broker_rows(
            rows,
            existing_ids={(alias, TRADE_NAMESPACE, "T1"): existing},
            existing_fingerprints={(alias, "c" * 64): existing},
            overlap_rows=frozenset({2, 3}),
        )
    }
    assert out[1].status == StagedRowStatus.DUPLICATE
    assert out[1].matched_source_event_id == existing
    assert out[2].status == StagedRowStatus.VALID
    assert out[3].status == StagedRowStatus.DUPLICATE_CANDIDATE
    assert out[3].as_json() == {
        "reason": "cross_section_overlap",
        "matched_source_event_id": None,
        "matched_row_number": 2,
    }
    assert out[4].status == StagedRowStatus.VALID
    assert out[5].status == StagedRowStatus.DUPLICATE
    assert out[6].status == StagedRowStatus.DUPLICATE_CANDIDATE
    assert out[7].status == StagedRowStatus.VALID  # legitimate repeat: never auto-collapsed
    assert out[2].as_json() is None
