"""Independently checked golden scenarios for portfolio analytics (WI-17). SYNTHETIC data only.

Every expected value below was computed by hand (the arithmetic is in the comments) before the
code ran; the tests only compare. Conventions: flows at end of day, returns as fractions
rounded to 10 dp, money to 8 dp, FIFO within account/instrument, trade-date reference FX.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.market_data.fx import USD_CRC, FxObservation
from app.market_data.models import PriceKind
from app.market_data.prices import PriceObservation
from app.portfolio.analytics.fifo import (
    OPENING_LOT_UNKNOWN,
    TradeInput,
    realized_pnl,
    run_fifo,
    unrealized_pnl,
)
from app.portfolio.analytics.flows import EntryLeg, EntryLegs
from app.portfolio.analytics.performance import PerformanceInputs, compute_performance
from app.portfolio.analytics.returns import (
    VALUATION_MISSING_AT_FLOW,
    ValuePoint,
    absolute_gain,
    modified_dietz,
    time_weighted_return,
)
from app.portfolio.valuation import (
    CashInput,
    PositionInput,
    SnapshotRef,
    ValuationInputs,
    ValuationResult,
    value_portfolio,
)

SEC = uuid.UUID(int=1)  # broker security account
CASH = uuid.UUID(int=2)  # broker cash account (USD)
BANK = uuid.UUID(int=3)  # household checking (outside the portfolio)
SYNA = uuid.UUID(int=10)
D = date


def usd_crc(day: date, rate: str) -> FxObservation:
    return FxObservation(
        USD_CRC, day, PriceKind.REFERENCE, Decimal(rate), "SYNTHETIC-BCCR", id=uuid.uuid4()
    )


def price(day: date, close: str) -> PriceObservation:
    return PriceObservation(SYNA, day, "USD", Decimal(close), "SYNTHETIC-EOD", id=uuid.uuid4())


def cash_only(day: date, balance: str) -> ValuationResult:
    """A USD portfolio that is only broker cash: its value is exactly ``balance``."""
    return value_portfolio(
        ValuationInputs(
            as_of=day,
            reporting_currency="USD",
            positions=[],
            cash=[CashInput(CASH, "USD", Decimal(balance))],
            prices=[],
            fx=[],
        )
    )


def deposit(day: date, amount: str) -> EntryLegs:
    a = Decimal(amount)
    return EntryLegs(
        uuid.uuid4(),
        day,
        (EntryLeg(CASH, "portfolio_cash", "USD", a), EntryLeg(BANK, "balance_sheet", "USD", -a)),
    )


def buy(day: date, qty: str, gross: str, comm: str = "0", ccy: str = "USD") -> TradeInput:
    return TradeInput(
        uuid.uuid4(), SEC, SYNA, day, "buy", Decimal(qty), Decimal(gross), ccy, Decimal(comm)
    )


def sell(day: date, qty: str, gross: str, comm: str = "0", ccy: str = "USD") -> TradeInput:
    return TradeInput(
        uuid.uuid4(), SEC, SYNA, day, "sell", Decimal(qty), Decimal(gross), ccy, Decimal(comm)
    )


# ------------------------------------------------------------------ scenario 1: multiple flows
#
# start 2026-01-31: V = 1000
# 2026-02-10 deposit +500, valuation that day (post-flow) 1600 -> pre-flow 1100
#     r1 = 1100 / 1000 - 1 = 0.10
# 2026-02-20 withdrawal -200, valuation (post-flow) 1500 -> pre-flow 1700
#     r2 = 1700 / 1600 - 1 = 0.0625
# end 2026-02-28: V = 1530
#     r3 = 1530 / 1500 - 1 = 0.02
# TWR  = 1.10 x 1.0625 x 1.02 - 1 = 1.16875 x 1.02 - 1 = 1.192125 - 1 = 0.192125
# net external flows = 500 - 200 = 300; gain = 1530 - 1000 - 300 = 230
# Modified Dietz: 28 calendar days; weights 18/28 (Feb 10 -> Feb 28) and 8/28 (Feb 20 -> 28)
#     denominator = 1000 + 500 x 18/28 - 200 x 8/28 = 1000 + 7400/28 = 1264.285714285714...
#     MD = 230 / 1264.2857142857... = 6440 / 35400 = 0.181920903954... -> 0.1819209040
S1_START, S1_F1, S1_F2, S1_END = D(2026, 1, 31), D(2026, 2, 10), D(2026, 2, 20), D(2026, 2, 28)


def s1_inputs(**overrides: object) -> PerformanceInputs:
    base: dict[str, object] = {
        "start": S1_START,
        "end": S1_END,
        "reporting_currency": "USD",
        "start_valuation": cash_only(S1_START, "1000"),
        "end_valuation": cash_only(S1_END, "1530"),
        "flow_valuations": {S1_F1: cash_only(S1_F1, "1600"), S1_F2: cash_only(S1_F2, "1500")},
        "entries": [deposit(S1_F1, "500"), deposit(S1_F2, "-200")],
        "trades": [],
        "fx": [],
    }
    base.update(overrides)
    return PerformanceInputs(**base)  # type: ignore[arg-type]


def test_s1_multiple_flows_exact_twr_gain_and_modified_dietz() -> None:
    r = compute_performance(s1_inputs())
    assert r.flow_summary.net == Decimal("300")
    assert r.flow_summary.contributions == Decimal("500")
    assert r.flow_summary.withdrawals == Decimal("-200")
    assert r.gain.status == "available" and r.gain.value == Decimal("230")
    assert r.twr.status == "available"
    assert r.twr.value == Decimal("0.1921250000")
    assert [s.period_return for s in r.twr.subperiods] == [
        Decimal("0.1000000000"),
        Decimal("0.0625000000"),
        Decimal("0.0200000000"),
    ]
    assert r.modified_dietz.status == "available"
    assert r.modified_dietz.value == Decimal("0.1819209040")
    assert r.modified_dietz.denominator == Decimal("1264.28571429")
    assert r.modified_dietz.is_approximation and "Approximation" in r.modified_dietz.disclosure
    # Cash-only portfolio: allocation is 100 % cash; no trades -> P&L is (trivially) zero.
    assert r.allocation.cash_weight == Decimal("1.0000000000")
    assert r.status == "complete"


def test_s1_missing_valuation_at_a_flow_makes_twr_unavailable() -> None:
    # Drop the 2026-02-20 valuation: the second sub-period cannot be bounded -> no exact TWR.
    r = compute_performance(s1_inputs(flow_valuations={S1_F1: cash_only(S1_F1, "1600")}))
    assert r.twr.status == "unavailable" and r.twr.value is None
    assert r.twr.reason == VALUATION_MISSING_AT_FLOW
    assert r.twr.missing_dates == (S1_F2,)
    # Gain and the (labeled) approximation do not need intra-period valuations.
    assert r.gain.value == Decimal("230")
    assert r.modified_dietz.value == Decimal("0.1819209040")
    assert r.status == "partial"


def test_s1_flow_on_end_date_uses_end_value_as_post_flow() -> None:
    # start V=1000, deposit +100 on the end date, end V=1210 (post-flow) -> pre-flow 1110
    # TWR = 1110/1000 - 1 = 0.11; gain = 1210 - 1000 - 100 = 110
    start, end = ValuePoint(S1_START, Decimal(1000)), ValuePoint(S1_END, Decimal(1210))
    flows = compute_performance(
        s1_inputs(entries=[deposit(S1_END, "100")], end_valuation=cash_only(S1_END, "1210"))
    ).flows
    twr = time_weighted_return(start, end, flows, {})
    assert twr.value == Decimal("0.1100000000")
    assert absolute_gain(start, end, flows).value == Decimal("110")
    # MD: the end-of-day flow has weight 0 -> 110 / 1000 = 0.11
    assert modified_dietz(start, end, flows).value == Decimal("0.1100000000")


# ------------------------------------------------- scenario 2: FIFO with allocated commissions
#
# 2026-01-05 buy 10 for 1000 + commission 5 -> lot A: 10 units, cost 1005
# 2026-01-10 buy 10 for 1200 + commission 5 -> lot B: 10 units, cost 1205
# 2026-02-15 sell 15 for 1800 - commission 6 -> net proceeds 1794
#     FIFO: all of lot A (1005) + 5/10 of lot B (1205 x 0.5 = 602.50) = 1607.50
#     realized = 1794 - 1607.50 = 186.50
# remaining: lot B 5 units, basis 602.50; end price 130 -> market value 650
#     unrealized = 650 - 602.50 = 47.50
def _position_valuation(day: date, qty: str, close: str, **kw: object) -> ValuationResult:
    snapshot = kw.pop("snapshot", None)
    return value_portfolio(
        ValuationInputs(
            as_of=day,
            reporting_currency=str(kw.pop("ccy", "USD")),
            positions=[
                PositionInput(
                    SEC,
                    SYNA,
                    Decimal(qty),
                    snapshot=snapshot,  # type: ignore[arg-type]
                    ledger_quantity_at_snapshot=Decimal(qty) if snapshot else None,
                    symbol="SYNA",
                )
            ],
            cash=[],
            prices=[price(day, close)],
            fx=kw.pop("fx", []),  # type: ignore[arg-type]
        )
    )


def test_s2_fifo_commissions_realized_and_unrealized() -> None:
    trades = [
        buy(D(2026, 1, 5), "10", "1000", "5"),
        buy(D(2026, 1, 10), "10", "1200", "5"),
        sell(D(2026, 2, 15), "15", "1800", "6"),
    ]
    fifo = run_fifo(trades, "USD", [])
    realized = realized_pnl(fifo, D(2026, 1, 31), D(2026, 2, 28))
    (disposal,) = realized.disposals
    assert disposal.net_proceeds == Decimal("1794")
    assert disposal.allocated_cost == Decimal("1607.50000000")
    assert realized.status == "available" and realized.value == Decimal("186.50000000")
    pos = fifo.positions[(SEC, SYNA)]
    assert pos.quantity == Decimal("5") and pos.basis == Decimal("602.50000000")
    unrealized = unrealized_pnl(fifo, _position_valuation(D(2026, 2, 28), "5", "130").lines)
    assert unrealized.status == "available"
    assert unrealized.value == Decimal("47.50000000")
    # A disposal outside (start, end] is not realized in the period.
    assert realized_pnl(fifo, D(2026, 2, 15), D(2026, 2, 28)).disposals == ()


# --------------------------------------------------------- scenario 3: unknown lots, no P&L
#
# History holds one buy (10 units, cost 1005) but the account sells 15: 5 units come from an
# opening lot that is not in the imported history. Realized P&L for that sale is N/A (no
# fabricated basis); the known part is not presented as the total. The broker snapshot then
# reports 12 units while FIFO holds 0 -> 12 units have no basis -> unrealized N/A.
def test_s3_unknown_lots_do_not_fabricate_pnl() -> None:
    fifo = run_fifo(
        [buy(D(2026, 1, 5), "10", "1000", "5"), sell(D(2026, 2, 15), "15", "1800", "6")],
        "USD",
        [],
    )
    realized = realized_pnl(fifo, D(2026, 1, 31), D(2026, 2, 28))
    assert realized.status == "unavailable" and realized.value is None
    assert realized.reason == OPENING_LOT_UNKNOWN
    (disposal,) = realized.disposals
    assert disposal.realized is None and disposal.allocated_cost is None
    assert disposal.slices[-1].lot_trade_id is None and disposal.slices[-1].quantity == 5
    assert realized.known_value == 0  # nothing known; value stays None

    snap = SnapshotRef(uuid.uuid4(), D(2026, 2, 28), Decimal(12), "USD")
    lines = _position_valuation(D(2026, 2, 28), "12", "130", snapshot=snap).lines
    unrealized = unrealized_pnl(fifo, lines)
    assert unrealized.status == "unavailable" and unrealized.value is None
    (item,) = unrealized.items
    assert item.market_value == Decimal("1560.00000000") and item.unrealized is None
    assert item.reason == OPENING_LOT_UNKNOWN


# ------------------------------------------------------------- scenario 4: multi-currency
#
# Report currency CRC, trades in USD, USD/CRC reference rates (CRC per USD):
#   2026-01-05 rate 500: buy 10 for 1000 + 5 commission -> cost 1005 USD x 500 = 502 500 CRC
#   2026-02-15 rate 520: sell 4 for 480 - 2 commission -> net 478 USD x 520 = 248 560 CRC
#       allocated cost = 4/10 x 502 500 = 201 000 CRC; realized = 248 560 - 201 000 = 47 560
#   remaining 6 units, basis 502 500 - 201 000 = 301 500 CRC (acquisition-date rate)
#   2026-02-28 rate 510, price 125 USD: MV = 6 x 125 = 750 USD x 510 = 382 500 CRC
#       unrealized = 382 500 - 301 500 = 81 000 CRC (includes the currency effect)
def test_s4_multi_currency_event_time_translation() -> None:
    fx = [usd_crc(D(2026, 1, 5), "500"), usd_crc(D(2026, 2, 15), "520")]
    end_fx = [usd_crc(D(2026, 2, 28), "510")]
    trades = [buy(D(2026, 1, 5), "10", "1000", "5"), sell(D(2026, 2, 15), "4", "480", "2")]
    fifo = run_fifo(trades, "CRC", fx)
    realized = realized_pnl(fifo, D(2026, 1, 31), D(2026, 2, 28))
    assert realized.disposals[0].net_proceeds == Decimal("248560.00000000")
    assert realized.disposals[0].allocated_cost == Decimal("201000.00000000")
    assert realized.value == Decimal("47560.00000000")
    end = _position_valuation(D(2026, 2, 28), "6", "125", ccy="CRC", fx=end_fx)
    assert end.lines[0].reporting_value == Decimal("382500.00000000")
    unrealized = unrealized_pnl(fifo, end.lines)
    assert unrealized.items[0].basis == Decimal("301500.00000000")
    assert unrealized.value == Decimal("81000.00000000")


def test_s4_commission_in_another_currency_uses_its_own_rate() -> None:
    # Buy 10 for 1000 USD at 500 CRC/USD with a 2 600 CRC commission (report USD):
    # cost = 1000 + 2600 / 500 = 1000 + 5.2 = 1005.20 USD
    t = TradeInput(
        uuid.uuid4(),
        SEC,
        SYNA,
        D(2026, 1, 5),
        "buy",
        Decimal(10),
        Decimal(1000),
        "USD",
        Decimal(2600),
        "CRC",
    )
    fifo = run_fifo([t], "USD", [usd_crc(D(2026, 1, 5), "500")])
    assert fifo.positions[(SEC, SYNA)].basis == Decimal("1005.20000000")


# ------------------------------------------------------------- stale start and end valuations
#
# Both valuations have a value for every line, from a price and a USD/CRC rate that are too old.
#   V(start) = 10 x 100 x 500 = 500 000 CRC; V(end) = 10 x 120 x 500 = 600 000 CRC
#   gain = 100 000; Modified Dietz = 100 000 / 500 000 = 0.2
#   unrealized = 600 000 - 10 x 90 x 500 = 150 000
# Exact TWR needs fresh valuations, so it stays unavailable.
@pytest.mark.parametrize("stale_price", [True, False])
@pytest.mark.parametrize("stale_rate", [True, False])
def test_stale_valuations_are_partial_and_keep_the_figures(
    stale_price: bool, stale_rate: bool
) -> None:
    start, end = D(2026, 1, 31), D(2026, 2, 28)
    buy_day = D(2026, 1, 5)

    def valuation(day: date, close: str) -> ValuationResult:
        old = day - timedelta(days=10)
        return value_portfolio(
            ValuationInputs(
                as_of=day,
                reporting_currency="CRC",
                positions=[PositionInput(SEC, SYNA, Decimal(10), symbol="SYNA")],
                cash=[],
                prices=[price(old if stale_price else day, close)],
                fx=[usd_crc(old if stale_rate else day, "500")],
            )
        )

    first, last = valuation(start, "100"), valuation(end, "120")
    r = compute_performance(
        PerformanceInputs(
            start=start,
            end=end,
            reporting_currency="CRC",
            start_valuation=first,
            end_valuation=last,
            flow_valuations={},
            entries=[],
            trades=[buy(buy_day, "10", "900")],
            fx=[usd_crc(buy_day, "500")],
        )
    )
    stale = stale_price or stale_rate
    assert (r.start_point.value, r.end_point.value) == (Decimal(500000), Decimal(600000))
    assert (r.start_point.reason, r.end_point.reason) == (None, None)
    assert r.gain.status == "available" and r.gain.value == Decimal(100000)
    assert r.modified_dietz.value == Decimal("0.2")
    assert r.unrealized.value == Decimal(150000)
    assert r.allocation.coverage == "complete"
    assert r.allocation.denominator == Decimal(600000)
    assert r.twr.value == (None if stale else Decimal("0.2"))
    assert r.twr.reason == ("start_valuation_incomplete" if stale else None)

    # The same status as the holdings report gives for that valuation.
    expected = "partial" if stale else "complete"
    assert (first.status, last.status) == (expected, expected)
    assert (r.coverage().start_valuation, r.coverage().end_valuation) == (expected, expected)


# ------------------------------------------------------------- scenario 5: partial coverage
#
# End valuation: broker cash 250 USD, SYNA 5 x 150 = 750 USD, SYNB has no price.
#   allocation over the known part: denominator 1000 -> cash 0.25, SYNA 0.75; SYNB excluded
#   end value unknown -> gain and TWR unavailable (never computed from the known subtotal)
def test_s5_partial_coverage() -> None:
    synb = uuid.UUID(int=11)
    end_day = D(2026, 2, 28)
    end = value_portfolio(
        ValuationInputs(
            as_of=end_day,
            reporting_currency="USD",
            positions=[
                PositionInput(SEC, SYNA, Decimal(5), symbol="SYNA"),
                PositionInput(SEC, synb, Decimal(3), symbol="SYNB", quote_currency="USD"),
            ],
            cash=[CashInput(CASH, "USD", Decimal(250))],
            prices=[price(end_day, "150")],
            fx=[],
        )
    )
    r = compute_performance(
        PerformanceInputs(
            start=D(2026, 1, 31),
            end=end_day,
            reporting_currency="USD",
            start_valuation=cash_only(D(2026, 1, 31), "1000"),
            end_valuation=end,
            flow_valuations={},
            entries=[],
            trades=[buy(D(2026, 1, 5), "5", "700")],
            fx=[],
        )
    )
    alloc = r.allocation
    assert alloc.status == "available" and alloc.coverage == "partial"
    assert alloc.denominator == Decimal("1000.00000000")
    weights = {(i.kind, i.symbol): i.weight for i in alloc.items}
    assert weights == {("security", "SYNA"): Decimal("0.75"), ("cash", None): Decimal("0.25")}
    assert [e.instrument_id for e in alloc.excluded] == [synb]
    assert r.end_point.value is None
    assert r.gain.status == "unavailable" and r.gain.reason == "end_valuation_incomplete"
    assert r.twr.status == "unavailable" and r.twr.reason == "end_valuation_incomplete"
    assert r.modified_dietz.status == "unavailable"
    # SYNA: 750 - 700 = 50 known; SYNB has no lots and no price -> the total stays N/A.
    assert r.unrealized.status == "unavailable" and r.unrealized.known_value == Decimal(50)
    assert r.status == "partial"
    assert any(m.kind == "price" for m in r.missing_inputs)
