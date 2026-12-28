"""Edge cases of the pure portfolio analytics (WI-17). SYNTHETIC data only."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.market_data.fx import USD_CRC, FxObservation
from app.market_data.models import PriceKind
from app.portfolio.analytics.allocation import (
    LEVERAGE_UNSUPPORTED,
    NO_POSITIVE_VALUE,
    SHORT_UNSUPPORTED,
    compute_allocation,
)
from app.portfolio.analytics.fifo import (
    CORPORATE_ACTION,
    QUANTITY_MISMATCH,
    TRADE_FX_MISSING,
    realized_pnl,
    run_fifo,
    unrealized_pnl,
)
from app.portfolio.analytics.flows import (
    FLOW_FX_MISSING,
    FLOW_IN_KIND,
    EntryLeg,
    EntryLegs,
    classify_flows,
    summarize_flows,
)
from app.portfolio.analytics.performance import (
    VALUATION_STALE,
    compute_performance,
    manifest_hash,
    value_point,
)
from app.portfolio.analytics.returns import (
    FLOW_UNKNOWN,
    NON_POSITIVE_DENOMINATOR,
    NON_POSITIVE_SUBPERIOD_START,
    TOO_MANY_FLOW_DATES,
    VALUATION_MISSING_AT_FLOW,
    ValuePoint,
    absolute_gain,
    modified_dietz,
    time_weighted_return,
)
from app.portfolio.valuation import (
    PRICE_STALE,
    CashInput,
    PositionInput,
    ValuationInputs,
    ValuationLine,
    value_portfolio,
)
from tests.unit.test_portfolio_analytics_golden import (
    BANK,
    CASH,
    S1_END,
    SEC,
    SYNA,
    buy,
    cash_only,
    deposit,
    price,
    s1_inputs,
    sell,
)

D = date
INCOME = uuid.UUID(int=50)
EQUITY = uuid.UUID(int=51)


def usd_crc(day: date, rate: str) -> FxObservation:
    return FxObservation(USD_CRC, day, PriceKind.REFERENCE, Decimal(rate), "SYN", id=uuid.uuid4())


def entry(day: date, *legs: EntryLeg) -> EntryLegs:
    return EntryLegs(uuid.uuid4(), day, legs)


# ---------------------------------------------------------------------------- flows


def test_internal_entries_are_not_external_flows() -> None:
    day = D(2026, 2, 1)
    dividend = entry(
        day,
        EntryLeg(CASH, "portfolio_cash", "USD", Decimal(10)),
        EntryLeg(INCOME, "income_expense", "USD", Decimal(-10)),
    )
    trade = entry(
        day,
        EntryLeg(SEC, "portfolio_security", "USD", Decimal(100)),
        EntryLeg(CASH, "portfolio_cash", "USD", Decimal(-100)),
    )
    bank_only = entry(
        day,
        EntryLeg(BANK, "balance_sheet", "USD", Decimal(5)),
        EntryLeg(INCOME, "income_expense", "USD", Decimal(-5)),
    )
    flows = classify_flows(
        [dividend, trade, bank_only, deposit(day, "300")], "USD", [], fx_stale_after_days=5
    )
    assert [(f.amount, f.direction) for f in flows] == [(Decimal(300), "contribution")]


def test_in_kind_transfer_and_missing_fx_are_unknown_flows() -> None:
    day = D(2026, 2, 1)
    in_kind = entry(
        day,
        EntryLeg(SEC, "portfolio_security", "USD", Decimal(100)),
        EntryLeg(EQUITY, "balance_sheet", "USD", Decimal(-100)),
    )
    flows = classify_flows([in_kind, deposit(day, "50")], "CRC", [], fx_stale_after_days=5)
    assert {f.reason for f in flows} == {FLOW_IN_KIND, FLOW_FX_MISSING}
    assert all(f.amount is None and f.direction == "unknown" for f in flows)
    summary = summarize_flows(flows)
    assert summary.net is None and summary.unknown == 2


def test_flow_translated_at_flow_date_rate() -> None:
    # +100 USD on Feb 10 at 505 CRC/USD (the Feb 1 rate 500 is older) -> 50 500 CRC
    fx = [usd_crc(D(2026, 2, 1), "500"), usd_crc(D(2026, 2, 10), "505")]
    (flow,) = classify_flows([deposit(D(2026, 2, 10), "100")], "CRC", fx, fx_stale_after_days=5)
    assert flow.amount == Decimal("50500.00000000") and not flow.fx_stale


def test_unknown_flow_blocks_gain_twr_and_dietz() -> None:
    r = compute_performance(s1_inputs(reporting_currency="CRC"))
    # Valuations are USD-labeled cash-only results, but flows need USD->CRC rates: missing.
    assert r.gain.reason == FLOW_UNKNOWN
    assert r.twr.reason == FLOW_UNKNOWN
    assert r.modified_dietz.reason == FLOW_UNKNOWN
    assert any(m["kind"] == "external_flow" for m in r.missing_inputs)


# ------------------------------------------------------------------------- returns


def test_dietz_denominator_guard() -> None:
    # start 100, withdrawal -150 at day 1 of 10: 100 + (-150 x 9/10) = -35 -> unavailable
    start, end = ValuePoint(D(2026, 1, 1), Decimal(100)), ValuePoint(D(2026, 1, 11), Decimal(0))
    flows = classify_flows([deposit(D(2026, 1, 2), "-150")], "USD", [], fx_stale_after_days=5)
    md = modified_dietz(start, end, flows)
    assert md.status == "unavailable" and md.reason == NON_POSITIVE_DENOMINATOR
    assert md.denominator == Decimal(-35)


def test_twr_rejects_non_positive_subperiod_start_but_skips_empty_capital() -> None:
    flows = classify_flows([deposit(D(2026, 1, 5), "100")], "USD", [], fx_stale_after_days=5)
    # Start from nothing: (0 -> pre-flow 0) carries no return, then 100 -> 110 = 0.10
    twr = time_weighted_return(
        ValuePoint(D(2026, 1, 1), Decimal(0)),
        ValuePoint(D(2026, 1, 31), Decimal(110)),
        flows,
        {D(2026, 1, 5): ValuePoint(D(2026, 1, 5), Decimal(100))},
    )
    assert twr.value == Decimal("0.1000000000")
    empty, invested = twr.subperiods
    assert empty.period_return is None and empty.cumulative_return is None  # never zero
    assert invested.cumulative_return == twr.value
    negative = time_weighted_return(
        ValuePoint(D(2026, 1, 1), Decimal(-5)),
        ValuePoint(D(2026, 1, 31), Decimal(110)),
        flows,
        {D(2026, 1, 5): ValuePoint(D(2026, 1, 5), Decimal(100))},
    )
    assert negative.status == "unavailable" and negative.reason == NON_POSITIVE_SUBPERIOD_START


def test_cumulative_return_compounds_before_rounding() -> None:
    # 3001/3 and then 1000/1. Compounding the rounded 999.3333333333 would end in ...3333333000.
    day, end = D(2026, 1, 5), D(2026, 1, 31)
    twr = time_weighted_return(
        ValuePoint(D(2026, 1, 1), Decimal(3)),
        ValuePoint(end, Decimal(1000)),
        classify_flows([deposit(day, "-3000")], "USD", [], fx_stale_after_days=5),
        {day: ValuePoint(day, Decimal(1))},
    )
    assert [p.cumulative_return for p in twr.subperiods] == [
        Decimal("999.3333333333"),
        Decimal("1000332.3333333333"),
    ]
    assert twr.subperiods[-1].cumulative_return == twr.value


def test_twr_without_flows_is_simple_return() -> None:
    twr = time_weighted_return(
        ValuePoint(D(2026, 1, 1), Decimal(200)), ValuePoint(D(2026, 1, 31), Decimal(210)), [], {}
    )
    assert twr.value == Decimal("0.0500000000") and len(twr.subperiods) == 1


def test_stale_valuation_at_flow_blocks_twr_only() -> None:
    stale_line = replace(cash_only(D(2026, 2, 10), "1600").lines[0], flags=(PRICE_STALE,))
    stale = replace(cash_only(D(2026, 2, 10), "1600"), lines=(stale_line,))
    assert value_point(stale, require_fresh=True).reason == VALUATION_STALE
    r = compute_performance(
        s1_inputs(
            flow_valuations={
                D(2026, 2, 10): stale,
                D(2026, 2, 20): cash_only(D(2026, 2, 20), "1500"),
            }
        )
    )
    assert r.twr.status == "unavailable" and r.twr.missing_dates == (D(2026, 2, 10),)
    assert r.gain.value == Decimal(230)


def test_gain_requires_both_values() -> None:
    m = absolute_gain(ValuePoint(D(2026, 1, 1), None), ValuePoint(D(2026, 2, 1), Decimal(1)), [])
    assert m.status == "unavailable" and m.reason == "start_valuation_incomplete"


def test_start_must_precede_end() -> None:
    with pytest.raises(ValueError):
        compute_performance(s1_inputs(end=D(2026, 1, 31)))


def test_manifest_hash_is_deterministic_and_input_sensitive() -> None:
    a, b = s1_inputs(), s1_inputs()
    # entry ids are random per call; same object -> same hash, different inputs -> different
    assert manifest_hash(a) == manifest_hash(a)
    assert manifest_hash(a) != manifest_hash(b)
    assert manifest_hash(a) != manifest_hash(replace(a, reporting_currency="CRC"))


# ---------------------------------------------------------------------- allocation


def _line(
    kind: str, value: str | None, *, qty: str | None = None, native: str = "1"
) -> ValuationLine:
    return ValuationLine(
        kind=kind,  # type: ignore[arg-type]
        account_id=uuid.uuid4(),
        native_currency="USD",
        native_value=Decimal(native),
        reporting_value=Decimal(value) if value is not None else None,
        flags=(),
        instrument_id=uuid.uuid4() if kind == "security" else None,
        quantity=Decimal(qty) if qty is not None else None,
    )


def test_allocation_rejects_short_and_leverage() -> None:
    short = compute_allocation([_line("security", "-50", qty="-1"), _line("cash", "100")])
    assert short.status == "unavailable" and short.reason == SHORT_UNSUPPORTED
    lev = compute_allocation(
        [_line("security", "150", qty="1"), _line("cash", "-50", native="-50")]
    )
    assert lev.status == "unavailable" and lev.reason == LEVERAGE_UNSUPPORTED
    assert lev.items == () and lev.denominator is None


def test_allocation_needs_positive_known_value() -> None:
    r = compute_allocation([_line("security", None, qty="1")])
    assert r.status == "unavailable" and r.reason == NO_POSITIVE_VALUE and r.coverage == "partial"


def test_allocation_weights_thirds_rounded() -> None:
    r = compute_allocation(
        [_line("security", "1", qty="1"), _line("security", "1", qty="1"), _line("cash", "1")]
    )
    assert [i.weight for i in r.items] == [Decimal("0.3333333333")] * 3
    assert r.securities_weight == Decimal("0.6666666667")


# ---------------------------------------------------------------------------- FIFO


def test_corporate_action_blocks_pnl() -> None:
    trades = [buy(D(2026, 1, 5), "10", "1000"), sell(D(2026, 2, 15), "5", "600")]
    fifo = run_fifo(trades, "USD", [], blocked_from={(SEC, SYNA): D(2026, 2, 1)})
    realized = realized_pnl(fifo, D(2026, 1, 1), D(2026, 2, 28))
    assert realized.status == "unavailable" and realized.reason == CORPORATE_ACTION
    pos = fifo.positions[(SEC, SYNA)]
    assert pos.blocked and pos.basis is None


def _syna_line(day: date, qty: str, value: str) -> ValuationLine:
    return ValuationLine(
        kind="security",
        account_id=SEC,
        native_currency="USD",
        native_value=Decimal(value),
        reporting_value=Decimal(value),
        flags=(),
        instrument_id=SYNA,
        quantity=Decimal(qty),
    )


def test_corporate_action_after_last_trade_blocks_open_position() -> None:
    # Review round 1: the action is the last event for the key (no trade follows it). The
    # ledger does not post unsupported actions, so the valued quantity still equals the FIFO
    # quantity; after e.g. a 2:1 split the halved price against the old basis would be a fake
    # loss. The position must be blocked and unrealized P&L N/A.
    fifo = run_fifo(
        [buy(D(2026, 1, 5), "10", "1000")], "USD", [], blocked_from={(SEC, SYNA): D(2026, 3, 1)}
    )
    pos = fifo.positions[(SEC, SYNA)]
    assert pos.blocked and pos.basis is None and pos.reason == CORPORATE_ACTION
    assert pos.quantity == Decimal(10)
    unrealized = unrealized_pnl(fifo, [_syna_line(D(2026, 3, 31), "10", "500")])
    assert unrealized.status == "unavailable" and unrealized.value is None
    assert unrealized.reason == CORPORATE_ACTION
    # Disposals before the action are still known.
    trades = [buy(D(2026, 1, 5), "10", "1000"), sell(D(2026, 2, 1), "4", "480")]
    fifo = run_fifo(trades, "USD", [], blocked_from={(SEC, SYNA): D(2026, 3, 1)})
    assert realized_pnl(fifo, D(2026, 1, 1), D(2026, 3, 31)).value == Decimal("80")
    assert fifo.positions[(SEC, SYNA)].blocked


def test_corporate_action_without_trades_is_a_blocked_position() -> None:
    fifo = run_fifo([], "USD", [], blocked_from={(SEC, SYNA): D(2026, 3, 1)})
    pos = fifo.positions[(SEC, SYNA)]
    assert pos.blocked and pos.quantity == 0 and pos.reason == CORPORATE_ACTION
    unrealized = unrealized_pnl(fifo, [_syna_line(D(2026, 3, 31), "10", "500")])
    assert unrealized.status == "unavailable" and unrealized.reason == CORPORATE_ACTION


def test_corporate_action_after_end_is_ignored() -> None:
    trades = [buy(D(2026, 1, 5), "10", "1000")]
    blocked = {(SEC, SYNA): D(2026, 3, 1)}
    fifo = run_fifo(trades, "USD", [], blocked_from=blocked, end=D(2026, 2, 28))
    pos = fifo.positions[(SEC, SYNA)]
    assert not pos.blocked and pos.basis == Decimal(1000)
    # The pure performance path applies the report end too.
    later = {(SEC, SYNA): D(2026, 3, 1)}  # after S1_END
    base = s1_inputs(trades=trades)
    r = compute_performance(replace(base, blocked_from=later))
    assert not r.fifo.positions[(SEC, SYNA)].blocked
    assert manifest_hash(replace(base, blocked_from=later)) == manifest_hash(base)
    inside = {(SEC, SYNA): S1_END}
    r = compute_performance(s1_inputs(trades=trades, blocked_from=inside))
    assert r.fifo.positions[(SEC, SYNA)].blocked


def test_too_many_flow_dates_has_a_distinct_twr_reason() -> None:
    r = compute_performance(s1_inputs(flow_valuations={}, flow_dates_over_limit=True))
    assert r.twr.status == "unavailable" and r.twr.reason == TOO_MANY_FLOW_DATES
    assert r.twr.missing_dates == ()
    plain = compute_performance(s1_inputs(flow_valuations={}))
    assert plain.twr.reason == VALUATION_MISSING_AT_FLOW


def test_missing_trade_fx_makes_pnl_unavailable() -> None:
    trades = [buy(D(2026, 1, 5), "10", "1000"), sell(D(2026, 2, 15), "5", "600")]
    fifo = run_fifo(trades, "CRC", [])
    realized = realized_pnl(fifo, D(2026, 1, 1), D(2026, 2, 28))
    assert realized.reason == TRADE_FX_MISSING and realized.value is None
    assert fifo.positions[(SEC, SYNA)].basis is None


def test_same_day_trades_replay_in_input_order() -> None:
    # buy 1 @100, buy 1 @200, sell 1 @300 the same day: FIFO takes the 100 lot -> +200
    day = D(2026, 1, 5)
    fifo = run_fifo([buy(day, "1", "100"), buy(day, "1", "200"), sell(day, "1", "300")], "USD", [])
    assert realized_pnl(fifo, D(2026, 1, 1), day).value == Decimal(200)


def test_partial_lot_allocation_has_no_rounding_drift() -> None:
    # 3 units for 100, sell 1 at a time: 100/3 = 33.33333333(3) -> 33.33333333; the rest
    # 66.66666667 / 2 = 33.333333335 -> half-even 33.33333334; the last slice takes what is
    # left, 33.33333333 -> total exactly 100
    trades = [buy(D(2026, 1, 1), "3", "100")] + [sell(D(2026, 1, d), "1", "40") for d in (2, 3, 4)]
    fifo = run_fifo(trades, "USD", [])
    costs = [d.allocated_cost for d in fifo.disposals]
    assert costs == [Decimal("33.33333333"), Decimal("33.33333334"), Decimal("33.33333333")]
    assert sum(c or 0 for c in costs) == 100


def test_fifo_holding_units_the_valuation_lacks_is_a_mismatch() -> None:
    fifo = run_fifo([buy(D(2026, 1, 5), "10", "1000")], "USD", [])
    unrealized = unrealized_pnl(fifo, [])
    assert unrealized.status == "unavailable" and unrealized.items[0].reason == QUANTITY_MISMATCH
    # Valued quantity lower than the lots: also a mismatch (no basis guess)
    lines = value_portfolio(
        ValuationInputs(
            as_of=D(2026, 1, 31),
            reporting_currency="USD",
            positions=[PositionInput(SEC, SYNA, Decimal(8))],
            cash=[CashInput(CASH, "USD", Decimal(0))],
            prices=[price(D(2026, 1, 31), "110")],
            fx=[],
        )
    ).lines
    assert unrealized_pnl(fifo, lines).items[0].reason == QUANTITY_MISMATCH


def test_invalid_trade_rejected() -> None:
    with pytest.raises(ValueError):
        run_fifo([buy(D(2026, 1, 5), "0", "100")], "USD", [])
