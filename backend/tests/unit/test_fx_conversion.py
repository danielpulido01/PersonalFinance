"""Pure FX lookup/conversion: pair direction, actual vs reference, as-of, stale, missing.

All rates are SYNTHETIC round values.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.core.money import MoneyError
from app.market_data.fx import (
    DEFAULT_STALE_AFTER_DAYS,
    USD_CRC,
    ConvertedAmount,
    CurrencyPair,
    Derivation,
    Freshness,
    FxMissing,
    FxObservation,
    MissingReason,
    RateBasis,
    ResolvedRate,
    convert,
    executed_conversion,
    identity_rate,
    inverse_rate,
    latest_revisions,
    lookup_rate,
    midpoint,
    resolve_rate,
    roundtrip_tolerance,
)
from app.market_data.models import PriceKind

D = Decimal
JAN = date(2026, 1, 1)
SRC = "SYNTHETIC-REF"


def obs(
    day: int,
    kind: PriceKind,
    rate: str,
    *,
    pair: CurrencyPair = USD_CRC,
    source: str = SRC,
    revision: int = 1,
) -> FxObservation:
    return FxObservation(
        pair=pair,
        rate_date=JAN + timedelta(days=day - 1),
        kind=kind,
        rate=D(rate),
        source=source,
        revision=revision,
        id=uuid.uuid4(),
    )


def resolved(result: object) -> ResolvedRate:
    assert isinstance(result, ResolvedRate), result
    return result


def converted(result: object) -> ConvertedAmount:
    assert isinstance(result, ConvertedAmount), result
    return result


# --- pairs -----------------------------------------------------------------------------------


def test_pair_parse_and_validation() -> None:
    assert CurrencyPair.parse("USD/CRC") == USD_CRC
    assert USD_CRC.inverse() == CurrencyPair("CRC", "USD")
    assert str(USD_CRC) == "USD/CRC"
    for bad in ("USDCRC", "usd/crc", "USD/USD", "US/CRC"):
        with pytest.raises(ValueError):
            CurrencyPair.parse(bad)


def test_observation_rejects_non_positive_rate() -> None:
    with pytest.raises(MoneyError):
        obs(1, PriceKind.REFERENCE, "0")
    with pytest.raises(MoneyError):
        obs(1, PriceKind.REFERENCE, "-1")


# --- conversion direction ----------------------------------------------------------------------


def test_usd_to_crc_multiplies_and_crc_to_usd_divides() -> None:
    rate = resolved(lookup_rate([obs(2, PriceKind.REFERENCE, "500")], USD_CRC, date(2026, 1, 2)))
    assert rate.rate == D("500") and not rate.inverted
    assert converted(convert(D("10.00"), "USD", "CRC", rate)).amount == D("5000.00000000")
    assert converted(convert(D("5000"), "CRC", "USD", rate)).amount == D("10.00000000")


def test_inverse_lookup_is_derived_with_reference_to_source_pair() -> None:
    rate = resolved(
        lookup_rate([obs(2, PriceKind.REFERENCE, "500")], USD_CRC.inverse(), date(2026, 1, 2))
    )
    assert rate.pair == CurrencyPair("CRC", "USD")
    assert rate.inverted is True
    assert rate.rate == D("0.002000000000")
    assert rate.source_pair == USD_CRC and rate.source_rate == D("500")
    # Conversion uses the source rate (divide), not the quantized inverse.
    assert converted(convert(D("1"), "CRC", "USD", rate)).amount == D("0.00200000")
    assert converted(convert(D("3"), "USD", "CRC", rate)).amount == D("1500.00000000")


def test_inverse_rate_quantization() -> None:
    assert inverse_rate(D("3")) == D("0.333333333333")
    with pytest.raises(MoneyError):
        inverse_rate(D("0"))


def test_same_currency_is_identity_even_without_observations() -> None:
    missing = lookup_rate([], USD_CRC, JAN)
    assert isinstance(missing, FxMissing)
    result = converted(convert(D("12.345"), "CRC", "CRC", missing))
    assert result.amount == D("12.34500000")
    assert result.rate.derivation is Derivation.IDENTITY and result.rate.rate == 1
    ident = resolve_rate([], "USD", "USD", JAN)
    assert isinstance(ident, ResolvedRate) and ident.derivation is Derivation.IDENTITY
    assert ident.freshness is Freshness.FRESH


def test_convert_rejects_rate_for_another_pair() -> None:
    other = CurrencyPair("EUR", "CRC")
    rate = resolved(lookup_rate([obs(1, PriceKind.REFERENCE, "600", pair=other)], other, JAN))
    with pytest.raises(ValueError, match="rate_pair_mismatch"):
        convert(D("1"), "USD", "CRC", rate)
    with pytest.raises(ValueError, match="rate_pair_mismatch"):
        convert(D("1"), "USD", "CRC", identity_rate(JAN))


# --- reference vs actual -----------------------------------------------------------------------


def test_actual_and_reference_are_never_mixed() -> None:
    data = [obs(5, PriceKind.REFERENCE, "505"), obs(5, PriceKind.ACTUAL, "503", source="BANK")]
    ref = resolved(lookup_rate(data, USD_CRC, date(2026, 1, 5), basis=RateBasis.REFERENCE))
    act = resolved(lookup_rate(data, USD_CRC, date(2026, 1, 5), basis=RateBasis.ACTUAL))
    assert (ref.rate, ref.basis, ref.kind) == (D("505"), RateBasis.REFERENCE, PriceKind.REFERENCE)
    assert (act.rate, act.basis, act.kind) == (D("503"), RateBasis.ACTUAL, PriceKind.ACTUAL)
    only_ref = [obs(5, PriceKind.REFERENCE, "505")]
    missing = lookup_rate(only_ref, USD_CRC, date(2026, 1, 5), basis=RateBasis.ACTUAL)
    assert isinstance(missing, FxMissing) and missing.reason is MissingReason.NO_OBSERVATION
    only_act = [obs(5, PriceKind.ACTUAL, "503")]
    assert isinstance(lookup_rate(only_act, USD_CRC, date(2026, 1, 5)), FxMissing)


def test_kind_must_match_basis() -> None:
    with pytest.raises(ValueError, match="kind_basis_mismatch"):
        lookup_rate([], USD_CRC, JAN, basis=RateBasis.ACTUAL, kind=PriceKind.SELL)


def test_reference_preference_and_midpoint() -> None:
    day = date(2026, 1, 3)
    buy_sell = [obs(3, PriceKind.BUY, "500.00"), obs(3, PriceKind.SELL, "510.01")]
    mid = resolved(lookup_rate(buy_sell, USD_CRC, day))
    assert mid.derivation is Derivation.MIDPOINT and mid.kind is None
    assert mid.rate == D("505.005000000000") == midpoint(D("500.00"), D("510.01"))
    assert len(mid.observation_ids) == 2
    with_mid = [*buy_sell, obs(3, PriceKind.MID, "504")]
    assert resolved(lookup_rate(with_mid, USD_CRC, day)).kind is PriceKind.MID
    with_ref = [*with_mid, obs(3, PriceKind.REFERENCE, "506")]
    assert resolved(lookup_rate(with_ref, USD_CRC, day)).rate == D("506")
    sell = resolved(lookup_rate(with_ref, USD_CRC, day, kind=PriceKind.SELL))
    assert sell.rate == D("510.01") and sell.derivation is Derivation.DIRECT


def test_buy_without_sell_falls_back_to_older_complete_date() -> None:
    data = [
        obs(2, PriceKind.BUY, "500"),
        obs(2, PriceKind.SELL, "510"),
        obs(4, PriceKind.BUY, "502"),
    ]
    rate = resolved(lookup_rate(data, USD_CRC, date(2026, 1, 4)))
    assert rate.rate_date == date(2026, 1, 2) and rate.rate == D("505")
    alone = lookup_rate([obs(4, PriceKind.BUY, "502")], USD_CRC, date(2026, 1, 4))
    assert isinstance(alone, FxMissing)
    assert alone.reason is MissingReason.NO_USABLE_OBSERVATION


def test_latest_revision_wins() -> None:
    data = [
        obs(2, PriceKind.REFERENCE, "500", revision=1),
        obs(2, PriceKind.REFERENCE, "501", revision=3),
        obs(2, PriceKind.REFERENCE, "499", revision=2),
    ]
    assert [o.revision for o in latest_revisions(data)] == [3]
    assert resolved(lookup_rate(data, USD_CRC, date(2026, 1, 2))).rate == D("501")


def test_ties_prefer_stored_orientation_then_source_name() -> None:
    data = [
        obs(2, PriceKind.REFERENCE, "0.002", pair=USD_CRC.inverse(), source="A"),
        obs(2, PriceKind.REFERENCE, "502", source="Z"),
        obs(2, PriceKind.REFERENCE, "501", source="B"),
    ]
    assert resolved(lookup_rate(data, USD_CRC, date(2026, 1, 2))).source == "B"
    assert resolved(lookup_rate(data, USD_CRC, date(2026, 1, 2), source="Z")).rate == D("502")


def test_kind_ranks_before_direction_and_source_name() -> None:
    """Issue #95: reference > mid > midpoint across every source of the day."""
    day = date(2026, 1, 2)
    data = [obs(2, PriceKind.BUY, "480", source="A"), obs(2, PriceKind.SELL, "482", source="A")]
    assert resolved(lookup_rate(data, USD_CRC, day)).derivation is Derivation.MIDPOINT
    data.append(obs(2, PriceKind.MID, "0.002", pair=USD_CRC.inverse(), source="C"))
    assert resolved(lookup_rate(data, USD_CRC, day)).source == "C"
    data.append(obs(2, PriceKind.MID, "490", source="B"))
    assert resolved(lookup_rate(data, USD_CRC, day)).source == "B"
    # A reference rate stored in the opposite direction still beats a direct mid.
    data.append(obs(2, PriceKind.REFERENCE, "0.0025", pair=USD_CRC.inverse(), source="Z"))
    best = resolved(lookup_rate(data, USD_CRC, day))
    assert (best.source, best.kind, best.inverted) == ("Z", PriceKind.REFERENCE, True)
    assert best.rate == D("400") and best.source_rate == D("0.0025")
    assert resolved(lookup_rate(data, USD_CRC.inverse(), day)).source == "Z"
    # The day comes first, and an executed rate is never a candidate.
    data += [obs(3, PriceKind.MID, "495", source="B"), obs(4, PriceKind.ACTUAL, "470", source="A")]
    newest = resolved(lookup_rate(data, USD_CRC, date(2026, 1, 4)))
    assert (newest.kind, newest.rate) == (PriceKind.MID, D("495"))


def test_explicit_kind_or_source_ignores_a_better_kind_elsewhere() -> None:
    day = date(2026, 1, 2)
    data = [
        obs(2, PriceKind.MID, "490", source="A"),
        obs(2, PriceKind.REFERENCE, "500", source="B"),
        obs(2, PriceKind.ACTUAL, "470", source="C"),
    ]
    assert resolved(lookup_rate(data, USD_CRC, day, kind=PriceKind.MID)).rate == D("490")
    assert resolved(lookup_rate(data, USD_CRC, day, source="A")).rate == D("490")
    assert resolved(lookup_rate(data, USD_CRC, day, basis=RateBasis.ACTUAL)).rate == D("470")


# --- as-of, stale, missing ---------------------------------------------------------------------


def test_as_of_uses_latest_observation_on_or_before_date_never_future() -> None:
    data = [obs(2, PriceKind.REFERENCE, "500"), obs(10, PriceKind.REFERENCE, "520")]
    rate = resolved(lookup_rate(data, USD_CRC, date(2026, 1, 6)))
    assert rate.rate_date == date(2026, 1, 2) and rate.rate == D("500")
    assert rate.age_days == 4 and rate.freshness is Freshness.FRESH
    future = lookup_rate([obs(10, PriceKind.REFERENCE, "520")], USD_CRC, date(2026, 1, 6))
    assert isinstance(future, FxMissing) and future.reason is MissingReason.ONLY_FUTURE


def test_staleness_threshold_default_and_configurable() -> None:
    data = [obs(1, PriceKind.REFERENCE, "500")]
    edge = resolved(lookup_rate(data, USD_CRC, JAN + timedelta(days=DEFAULT_STALE_AFTER_DAYS)))
    assert edge.age_days == 5 and not edge.is_stale
    stale = resolved(lookup_rate(data, USD_CRC, JAN + timedelta(days=6)))
    assert stale.is_stale and stale.freshness is Freshness.STALE and stale.rate == D("500")
    strict = resolved(lookup_rate(data, USD_CRC, JAN + timedelta(days=1), stale_after_days=0))
    assert strict.is_stale
    with pytest.raises(ValueError):
        lookup_rate(data, USD_CRC, JAN, stale_after_days=-1)


def test_missing_is_explicit_and_never_zero() -> None:
    missing = lookup_rate([], USD_CRC, JAN)
    assert isinstance(missing, FxMissing)
    assert missing.reason is MissingReason.NO_OBSERVATION and missing.basis is RateBasis.REFERENCE
    result = convert(D("100"), "USD", "CRC", missing)
    assert result is missing  # propagated, no amount produced


# --- executed conversions ----------------------------------------------------------------------


def test_executed_sale_of_usd_with_crc_fee() -> None:
    ex = executed_conversion(
        sold_amount=D("100"),
        sold_currency="USD",
        bought_amount=D("50000"),
        bought_currency="CRC",
        fee_amount=D("500"),
        fee_currency="CRC",
        trade_date=date(2026, 1, 5),
    )
    assert ex.gross_rate == D("500.000000000000")
    assert ex.effective_rate == D("495.000000000000")
    assert ex.basis is RateBasis.ACTUAL
    gross = ex.as_observation("SYNTHETIC-BANK", include_fees=False)
    assert gross.kind is PriceKind.ACTUAL and gross.rate == ex.gross_rate
    assert ex.as_observation("SYNTHETIC-BANK", include_fees=True).rate == ex.effective_rate


def test_executed_purchase_of_usd_fee_in_each_currency() -> None:
    crc_fee = executed_conversion(
        sold_amount=D("51000"),
        sold_currency="CRC",
        bought_amount=D("100"),
        bought_currency="USD",
        fee_amount=D("1000"),
        fee_currency="CRC",
        trade_date=JAN,
    )
    assert crc_fee.gross_rate == D("510") and crc_fee.effective_rate == D("520")
    usd_fee = executed_conversion(
        sold_amount=D("51000"),
        sold_currency="CRC",
        bought_amount=D("100"),
        bought_currency="USD",
        fee_amount=D("2"),
        fee_currency="USD",
        trade_date=JAN,
    )
    assert usd_fee.effective_rate == D("520.408163265306")
    no_fee = executed_conversion(
        sold_amount=D("100"),
        sold_currency="USD",
        bought_amount=D("50500.5"),
        bought_currency="CRC",
        trade_date=JAN,
    )
    assert no_fee.gross_rate == no_fee.effective_rate == D("505.005")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"sold_amount": D("0")}, "amount_not_positive"),
        ({"fee_amount": D("-1"), "fee_currency": "CRC"}, "fee_negative"),
        ({"sold_currency": "EUR"}, "currencies_do_not_match_pair"),
        ({"fee_amount": D("1"), "fee_currency": "EUR"}, "fee_currency_not_in_conversion"),
        ({"fee_amount": D("50000"), "fee_currency": "CRC"}, "fee_exceeds_amount"),
    ],
)
def test_executed_conversion_validation(kwargs: dict[str, object], message: str) -> None:
    args: dict[str, object] = {
        "sold_amount": D("100"),
        "sold_currency": "USD",
        "bought_amount": D("50000"),
        "bought_currency": "CRC",
        "trade_date": JAN,
        **kwargs,
    }
    with pytest.raises(ValueError, match=message):
        executed_conversion(**args)  # type: ignore[arg-type]


# --- properties ------------------------------------------------------------------------------

rates = st.decimals(min_value=D("0.000001"), max_value=D("100000"), places=6)
amounts = st.decimals(min_value=D("-1000000000"), max_value=D("1000000000"), places=8)


@given(rate=rates, amount=amounts)
def test_roundtrip_usd_crc_usd_within_declared_quantization(rate: Decimal, amount: Decimal) -> None:
    resolved_rate = resolved(lookup_rate([obs(1, PriceKind.REFERENCE, str(rate))], USD_CRC, JAN))
    crc = converted(convert(amount, "USD", "CRC", resolved_rate))
    back = converted(convert(crc.amount, "CRC", "USD", resolved_rate))
    assert abs(back.amount - amount) <= roundtrip_tolerance(rate, base_first=True)
    assert crc.amount.as_tuple().exponent == -8


@given(rate=rates, amount=amounts)
def test_roundtrip_crc_usd_crc_within_declared_quantization(rate: Decimal, amount: Decimal) -> None:
    resolved_rate = resolved(lookup_rate([obs(1, PriceKind.REFERENCE, str(rate))], USD_CRC, JAN))
    usd = converted(convert(amount, "CRC", "USD", resolved_rate))
    back = converted(convert(usd.amount, "USD", "CRC", resolved_rate))
    assert abs(back.amount - amount) <= roundtrip_tolerance(rate, base_first=False)


@given(rate=rates, amount=amounts)
def test_inverse_orientation_converts_identically(rate: Decimal, amount: Decimal) -> None:
    data = [obs(1, PriceKind.REFERENCE, str(rate))]
    direct = resolved(lookup_rate(data, USD_CRC, JAN))
    inverse = resolved(lookup_rate(data, USD_CRC.inverse(), JAN))
    for src, dst in (("USD", "CRC"), ("CRC", "USD")):
        assert converted(convert(amount, src, dst, direct)).amount == (
            converted(convert(amount, src, dst, inverse)).amount
        )


@given(buy=rates, spread=st.decimals(min_value=D("0"), max_value=D("100"), places=6))
def test_midpoint_lies_between_buy_and_sell(buy: Decimal, spread: Decimal) -> None:
    sell = buy + spread
    mid = midpoint(buy, sell)
    assert buy <= mid <= sell


@given(
    days_back=st.integers(min_value=0, max_value=60),
    threshold=st.integers(min_value=0, max_value=30),
)
def test_lookup_never_uses_future_and_labels_age(days_back: int, threshold: int) -> None:
    as_of = date(2026, 3, 1)
    data = [
        FxObservation(USD_CRC, as_of - timedelta(days=days_back), PriceKind.REFERENCE, D(500), SRC),
        FxObservation(USD_CRC, as_of + timedelta(days=1), PriceKind.REFERENCE, D(600), SRC),
    ]
    rate = resolved(lookup_rate(data, USD_CRC, as_of, stale_after_days=threshold))
    assert rate.rate_date is not None and rate.rate_date <= as_of
    assert rate.age_days == days_back
    assert rate.is_stale is (days_back > threshold)
