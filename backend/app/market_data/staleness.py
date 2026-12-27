"""How old a market input may be before a result that uses it is labelled stale."""

from __future__ import annotations

from dataclasses import dataclass

from app.market_data.fx import DEFAULT_STALE_AFTER_DAYS
from app.market_data.prices import DEFAULT_PRICE_STALE_AFTER_DAYS


@dataclass(frozen=True, slots=True)
class StalenessPolicy:
    """Calendar days; an input is stale when it is *older* than its limit."""

    price_days: int = DEFAULT_PRICE_STALE_AFTER_DAYS
    fx_days: int = DEFAULT_STALE_AFTER_DAYS


DEFAULT_STALENESS = StalenessPolicy()
