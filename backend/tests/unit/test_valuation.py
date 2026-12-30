"""Pure valuation policy (``valuation-v3``). SYNTHETIC quantities, prices and rates only."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

from app.core.missing_inputs import MissingFxRate, MissingPrice
from app.market_data.fx import USD_CRC, FxObservation
from app.market_data.models import PriceKind
from app.market_data.prices import PriceObservation
from app.portfolio.valuation import (
    BROKER_SNAPSHOT_SOURCE,
    CASH_DISCREPANCY,
    FX_MISSING,
    FX_STALE,
    PRICE_MISSING,
    PRICE_ONLY_FUTURE,
    PRICE_STALE,
    QUANTITY_DISCREPANCY,
    QUANTITY_UNVERIFIED,
    SNAPSHOT_VALUE_DISCREPANCY,
    CashInput,
    CashSnapshotRef,
    PositionInput,
    SnapshotRef,
    ValuationInputs,
    value_portfolio,
)

AS_OF = date(2026, 3, 31)
ACCOUNT = uuid.UUID(int=1)
CASH_USD = uuid.UUID(int=2)
CASH_CRC = uuid.UUID(int=3)
SYNA = uuid.UUID(int=10)
SYNB = uuid.UUID(int=11)


def price(instrument: uuid.UUID, day: date, close: str, ccy: str = "USD") -> PriceObservation:
    return PriceObservation(instrument, day, ccy, Decimal(close), "SYNTHETIC-EOD", id=uuid.uuid4())


def usd_crc(day: date, rate: str) -> FxObservation:
    return FxObservation(
        USD_CRC, day, PriceKind.REFERENCE, Decimal(rate), "SYNTHETIC-BCCR", id=uuid.uuid4()
    )


def inputs(**kw: object) -> ValuationInputs:
    base: dict[str, object] = {
        "as_of": AS_OF,
        "reporting_currency": "USD",
        "positions": [],
        "cash": [],
        "prices": [],
        "fx": [],
    }
    base.update(kw)
    return ValuationInputs(**base)  # type: ignore[arg-type]


def position(qty: str = "10", **kw: object) -> PositionInput:
    args: dict[str, object] = {
        "account_id": ACCOUNT,
        "instrument_id": SYNA,
        "ledger_quantity": Decimal(qty),
        "quote_currency": "USD",
    }
    args.update(kw)
    return PositionInput(**args)  # type: ignore[arg-type]


def test_market_value_is_quantity_times_unadjusted_close() -> None:
    result = value_portfolio(
        inputs(
            positions=[position("10")],
            prices=[price(SYNA, date(2026, 3, 30), "50.125"), price(SYNA, date(2026, 4, 2), "99")],
        )
    )
    (line,) = result.lines
    assert line.reporting_value == Decimal("501.25")
    assert line.price is not None and line.price.price_date == date(2026, 3, 30)
    assert line.flags == (QUANTITY_UNVERIFIED,)
    assert result.status == "complete" and result.total == Decimal("501.25")


def test_stale_price_is_valued_and_flagged() -> None:
    result = value_portfolio(
        inputs(positions=[position()], prices=[price(SYNA, date(2026, 3, 1), "50")])
    )
    (line,) = result.lines
    assert line.reporting_value == Decimal("500")
    assert PRICE_STALE in line.flags and line.status == "stale"
    assert line.quality_reason == PRICE_STALE
    assert result.coverage().lines_stale == 1
    assert result.status == result.coverage().status == "partial"
    # An old price is still a value: only the status says that the total is not up to date.
    assert result.total == result.known_total == Decimal("500")
    assert result.missing_inputs == ()


def test_missing_price_is_never_zero() -> None:
    result = value_portfolio(
        inputs(
            positions=[position(), position("5", instrument_id=SYNB)],
            prices=[price(SYNA, date(2026, 3, 31), "50"), price(SYNB, date(2026, 4, 5), "9")],
        )
    )
    missing = next(x for x in result.lines if x.instrument_id == SYNB)
    assert missing.reporting_value is None and missing.native_value is None
    assert missing.quality_reason == PRICE_ONLY_FUTURE
    assert result.status == "partial"
    assert result.total is None
    assert result.known_total == Decimal("500")
    assert result.missing_inputs == (
        MissingPrice(kind="price", instrument_id=SYNB, reason="only_future_observations"),
    )
    none_at_all = value_portfolio(inputs(positions=[position()]))
    assert none_at_all.lines[0].quality_reason == PRICE_MISSING


def test_missing_fx_gives_partial_result_with_missing_input() -> None:
    result = value_portfolio(
        inputs(
            reporting_currency="CRC",
            positions=[position()],
            prices=[price(SYNA, AS_OF, "50")],
        )
    )
    (line,) = result.lines
    assert line.native_value == Decimal("500") and line.reporting_value is None
    assert line.quality_reason == FX_MISSING
    assert result.status == "partial"
    assert result.missing_inputs == (
        MissingFxRate(kind="fx_rate", currency_pair="USD/CRC", date=AS_OF, reason="no_observation"),
    )


def test_multi_currency_holdings_and_cash_convert_to_report_currency() -> None:
    fx = [usd_crc(date(2026, 3, 30), "500")]
    result = value_portfolio(
        inputs(
            reporting_currency="CRC",
            positions=[position("2"), position("100", instrument_id=SYNB, quote_currency="CRC")],
            prices=[price(SYNA, AS_OF, "10"), price(SYNB, AS_OF, "250", "CRC")],
            cash=[
                CashInput(CASH_USD, "USD", Decimal("100")),
                CashInput(CASH_CRC, "CRC", Decimal("5000")),
            ],
            fx=fx,
        )
    )
    values = {(x.kind, x.instrument_id or x.account_id): x.reporting_value for x in result.lines}
    assert values == {
        ("security", SYNA): Decimal("10000"),  # 2 x 10 USD x 500
        ("security", SYNB): Decimal("25000"),  # CRC, identity
        ("cash", CASH_USD): Decimal("50000"),
        ("cash", CASH_CRC): Decimal("5000"),
    }
    assert result.total == Decimal("90000")
    usd_line = next(x for x in result.lines if x.instrument_id == SYNA)
    assert usd_line.fx is not None and usd_line.fx.rate_date == date(2026, 3, 30)
    assert usd_line.fx.rate_id == fx[0].id
    to_usd = value_portfolio(inputs(cash=[CashInput(CASH_CRC, "CRC", Decimal("5000"))], fx=fx))
    assert to_usd.lines[0].reporting_value == Decimal("10")  # CRC -> USD divides


def test_stale_fx_is_flagged() -> None:
    result = value_portfolio(
        inputs(
            reporting_currency="CRC",
            cash=[CashInput(CASH_USD, "USD", Decimal("1"))],
            fx=[usd_crc(date(2026, 3, 1), "500")],
        )
    )
    assert result.lines[0].reporting_value == Decimal("500")
    assert FX_STALE in result.lines[0].flags
    assert result.status == "partial"
    assert result.total == Decimal("500")


def test_a_price_or_rate_at_the_age_limit_is_not_stale() -> None:
    day = date(2026, 3, 26)  # exactly 5 calendar days old
    result = value_portfolio(
        inputs(
            reporting_currency="CRC",
            positions=[position()],
            prices=[price(SYNA, day, "50")],
            fx=[usd_crc(day, "500")],
        )
    )
    assert result.status == "complete"
    assert result.total == Decimal("250000")


def test_a_missing_price_next_to_a_stale_one_leaves_no_total() -> None:
    result = value_portfolio(
        inputs(
            positions=[position(), position("5", instrument_id=SYNB)],
            prices=[price(SYNA, date(2026, 3, 1), "50")],
        )
    )
    assert result.status == "partial"
    assert result.total is None
    assert result.known_total == Decimal("500")
    coverage = result.coverage()
    assert (coverage.lines_missing, coverage.lines_stale) == (1, 1)


def snap(day: date, qty: str, **kw: object) -> SnapshotRef:
    return SnapshotRef(uuid.uuid4(), day, Decimal(qty), "USD", **kw)  # type: ignore[arg-type]


def test_snapshot_anchors_quantity_and_ledger_rolls_forward() -> None:
    p = position(
        "8",
        snapshot=snap(date(2026, 3, 20), "12"),
        ledger_quantity_at_snapshot=Decimal("10"),
    )
    # ledger: 10 at the snapshot date, 8 at as_of (sold 2 after); broker reported 12.
    assert p.quantity == Decimal("10") and p.quantity_source == "snapshot_rollforward"
    result = value_portfolio(inputs(positions=[p], prices=[price(SYNA, AS_OF, "5")]))
    (line,) = result.lines
    assert line.reporting_value == Decimal("50")
    assert QUANTITY_DISCREPANCY in line.flags
    assert line.quantity_check is not None and line.quantity_check.difference == Decimal("2")


def test_newer_snapshot_price_is_used_and_identified() -> None:
    p = position(
        "10",
        snapshot=snap(
            AS_OF, "10", reported_price=Decimal("51"), reported_market_value=Decimal("510")
        ),
        ledger_quantity_at_snapshot=Decimal("10"),
    )
    result = value_portfolio(inputs(positions=[p], prices=[price(SYNA, date(2026, 3, 27), "49")]))
    (line,) = result.lines
    assert line.price is not None
    assert (line.price.source, line.price.price_id) == (BROKER_SNAPSHOT_SOURCE, None)
    assert line.reporting_value == Decimal("510")
    assert line.value_check is not None and line.value_check.status == "unverified"
    # Same date: the imported price wins; the snapshot is only compared.
    tie = value_portfolio(inputs(positions=[p], prices=[price(SYNA, AS_OF, "51")]))
    assert tie.lines[0].price is not None and tie.lines[0].price.source == "SYNTHETIC-EOD"
    assert tie.lines[0].value_check is not None and tie.lines[0].value_check.status == "matched"


def test_snapshot_value_discrepancy_is_flagged() -> None:
    p = position(
        "10",
        snapshot=snap(
            AS_OF, "10", reported_price=Decimal("51"), reported_market_value=Decimal("530")
        ),
        ledger_quantity_at_snapshot=Decimal("10"),
    )
    result = value_portfolio(inputs(positions=[p], prices=[price(SYNA, AS_OF, "51")]))
    (line,) = result.lines
    assert SNAPSHOT_VALUE_DISCREPANCY in line.flags
    assert line.value_check is not None and line.value_check.difference == Decimal("20")
    assert result.coverage().discrepancies[0].flag == SNAPSHOT_VALUE_DISCREPANCY


def test_cash_is_valued_once_at_ledger_balance_and_compared_with_snapshot() -> None:
    cash = CashInput(
        CASH_USD,
        "USD",
        Decimal("300"),
        snapshot=CashSnapshotRef(uuid.uuid4(), date(2026, 3, 30), Decimal("310"), Decimal("300")),
    )
    result = value_portfolio(inputs(cash=[cash]))
    (line,) = result.lines
    assert (line.kind, line.reporting_value) == ("cash", Decimal("300"))
    assert line.flags == (CASH_DISCREPANCY,)


def test_zero_positions_are_not_valued() -> None:
    result = value_portfolio(inputs(positions=[position("0")]))
    assert result.lines == () and result.status == "complete" and result.total == Decimal(0)


def test_manifest_hash_is_deterministic_and_input_sensitive() -> None:
    base = inputs(positions=[position()], prices=[price(SYNA, AS_OF, "5")])
    assert value_portfolio(base).input_manifest_hash == value_portfolio(base).input_manifest_hash
    changed = replace(base, positions=[position("11")])
    assert value_portfolio(changed).input_manifest_hash != value_portfolio(base).input_manifest_hash
    other_day = replace(base, as_of=date(2026, 4, 1))
    assert (
        value_portfolio(other_day).input_manifest_hash != value_portfolio(base).input_manifest_hash
    )
