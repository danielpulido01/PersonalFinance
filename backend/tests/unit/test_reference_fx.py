"""The shared reference-rate converter and staleness limits. SYNTHETIC rates only."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.config import Settings
from app.market_data import reference_fx
from app.market_data.fx import DEFAULT_STALE_AFTER_DAYS, USD_CRC, FxObservation, MissingReason
from app.market_data.models import PriceKind
from app.market_data.prices import DEFAULT_PRICE_STALE_AFTER_DAYS
from app.market_data.reference_fx import FxResult, ReferenceFx
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy

DAY = date(2026, 3, 10)


def _rate(day: date, value: str) -> FxObservation:
    return FxObservation(
        USD_CRC, day, PriceKind.REFERENCE, Decimal(value), "SYNTHETIC", id=uuid.uuid4()
    )


def test_converts_both_ways_with_the_rate_of_the_day() -> None:
    first, second = _rate(DAY, "500"), _rate(DAY + timedelta(days=1), "800")
    fx = ReferenceFx([first, second])
    out = fx.convert(Decimal(3), "USD", "CRC", DAY)
    assert (out.pair, out.amount, out.rate_date) == ("USD/CRC", 1500, DAY)
    assert (out.observation_ids, out.is_stale, out.missing) == ((first.id,), False, None)
    back = fx.convert(Decimal(1000), "CRC", "USD", DAY + timedelta(days=1))
    assert (back.pair, back.amount) == ("CRC/USD", Decimal("1.25"))
    assert back.observation_ids == (second.id,)


@pytest.mark.parametrize(("limit", "stale"), [(2, True), (3, False)])
def test_stale_when_older_than_the_limit(limit: int, stale: bool) -> None:
    fx = ReferenceFx([_rate(DAY - timedelta(days=3), "500")], limit)
    result = fx.convert(Decimal(1), "USD", "CRC", DAY)
    assert (result.amount, result.is_stale) == (500, stale)


def test_missing_rate_has_a_reason_and_no_amount() -> None:
    later = ReferenceFx([_rate(DAY + timedelta(days=1), "500")])
    assert later.convert(Decimal(1), "USD", "CRC", DAY) == FxResult(
        "USD/CRC", None, missing=MissingReason.ONLY_FUTURE
    )
    none = ReferenceFx([]).convert(Decimal(1), "USD", "CRC", DAY)
    assert (none.amount, none.missing) == (None, MissingReason.NO_OBSERVATION)
    assert (none.rate_date, none.observation_ids, none.is_stale) == (None, (), False)


def test_same_currency_needs_no_rate() -> None:
    result = ReferenceFx([]).convert(Decimal("1.5"), "USD", "USD", DAY)
    assert (result.amount, result.rate_date, result.is_stale) == (Decimal("1.5"), None, False)


def test_each_pair_and_day_is_looked_up_once(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str, date]] = []
    resolve = reference_fx.resolve_rate

    def spy(obs: object, src: str, dst: str, day: date, **kw: object) -> object:
        seen.append((src, dst, day))
        return resolve(obs, src, dst, day, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(reference_fx, "resolve_rate", spy)
    fx = ReferenceFx([_rate(DAY, "500")])
    for amount in (1, 2, 3):
        fx.convert(Decimal(amount), "USD", "CRC", DAY)
    fx.convert(Decimal(1), "CRC", "USD", DAY)
    assert seen == [("USD", "CRC", DAY), ("CRC", "USD", DAY)]


def test_default_limits_match_the_setting() -> None:
    assert (
        StalenessPolicy(DEFAULT_PRICE_STALE_AFTER_DAYS, DEFAULT_STALE_AFTER_DAYS)
        == DEFAULT_STALENESS
    )
    assert Settings.model_fields["fx_stale_after_days"].default == DEFAULT_STALE_AFTER_DAYS
