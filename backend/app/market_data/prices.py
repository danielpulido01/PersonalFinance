"""Pure as-of lookup of instrument end-of-day prices (blueprint 5.2 and 6 "Market value").

No I/O: callers pass the observations they loaded, so a valuation is reproducible from its
input manifest.

Policy
------
* **Unadjusted close only.** Holdings are valued with ``close``; ``adjusted_close`` is stored
  for research/benchmarks but never used to value an actual holding.
* **As-of:** the latest observation with ``price_date <= as_of``. Future prices are never used,
  even when nothing older exists (:attr:`PriceMissingReason.ONLY_FUTURE`).
* **Staleness:** ``age_days = as_of - price_date`` in calendar days; ``stale`` when
  ``age_days > stale_after_days`` (default :data:`DEFAULT_PRICE_STALE_AFTER_DAYS` = 5; weekend
  and holiday carry-forward stays fresh). No market calendar is assumed; the actual quote date
  is always reported.
* **Revisions:** only the highest revision of each ``(instrument, date, source)`` is used.
* Ties on the chosen date across sources: source name ascending (deterministic).
* **Missing** is an explicit :class:`PriceMissing`, never a zero price.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final

DEFAULT_PRICE_STALE_AFTER_DAYS: Final = 5


class PriceMissingReason(StrEnum):
    NO_OBSERVATION = "no_observation"
    ONLY_FUTURE = "only_future_observations"


@dataclass(frozen=True, slots=True)
class PriceObservation:
    """One stored end-of-day price (``market.security_price`` row)."""

    instrument_id: uuid.UUID
    price_date: date
    currency: str
    close: Decimal
    source: str
    revision: int = 1
    adjusted_close: Decimal | None = None
    id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        if self.close <= 0:
            raise ValueError("close_not_positive")
        if self.adjusted_close is not None and self.adjusted_close <= 0:
            raise ValueError("adjusted_close_not_positive")
        if self.revision < 1:
            raise ValueError("revision_not_positive")

    @property
    def key(self) -> tuple[uuid.UUID, date, str]:
        return (self.instrument_id, self.price_date, self.source)


@dataclass(frozen=True, slots=True)
class ResolvedPrice:
    observation: PriceObservation
    as_of: date
    stale_after_days: int

    @property
    def close(self) -> Decimal:
        return self.observation.close

    @property
    def price_date(self) -> date:
        return self.observation.price_date

    @property
    def currency(self) -> str:
        return self.observation.currency

    @property
    def age_days(self) -> int:
        return (self.as_of - self.observation.price_date).days

    @property
    def is_stale(self) -> bool:
        return self.age_days > self.stale_after_days


@dataclass(frozen=True, slots=True)
class PriceMissing:
    instrument_id: uuid.UUID
    as_of: date
    reason: PriceMissingReason


PriceLookup = ResolvedPrice | PriceMissing


def latest_price_revisions(observations: Iterable[PriceObservation]) -> list[PriceObservation]:
    """Keep only the highest revision of every ``(instrument, date, source)``."""
    best: dict[tuple[uuid.UUID, date, str], PriceObservation] = {}
    for obs in observations:
        current = best.get(obs.key)
        if current is None or obs.revision > current.revision:
            best[obs.key] = obs
    return sorted(best.values(), key=lambda o: (o.instrument_id, o.price_date, o.source))


def lookup_price(
    observations: Iterable[PriceObservation],
    instrument_id: uuid.UUID,
    as_of: date,
    *,
    source: str | None = None,
    stale_after_days: int = DEFAULT_PRICE_STALE_AFTER_DAYS,
) -> PriceLookup:
    """Latest unadjusted close dated on or before ``as_of`` (see module policy)."""
    if stale_after_days < 0:
        raise ValueError("stale_after_days_negative")
    mine = [
        o
        for o in latest_price_revisions(observations)
        if o.instrument_id == instrument_id and (source is None or o.source == source)
    ]
    usable = [o for o in mine if o.price_date <= as_of]
    if not usable:
        reason = PriceMissingReason.ONLY_FUTURE if mine else PriceMissingReason.NO_OBSERVATION
        return PriceMissing(instrument_id, as_of, reason)
    latest_day = max(o.price_date for o in usable)
    chosen = min((o for o in usable if o.price_date == latest_day), key=lambda o: o.source)
    return ResolvedPrice(chosen, as_of, stale_after_days)
