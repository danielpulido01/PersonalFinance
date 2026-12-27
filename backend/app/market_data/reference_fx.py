"""One converter for amounts valued at a published reference rate (ADR 007). Pure, no I/O.

The caller chooses the day: the event date for flows, trades and postings, ``as_of`` for
balances and valuations. Amounts booked in the ledger do not come through here; they keep the
rate stored with them (:func:`app.ledger.domain.convert_to_book`).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.market_data.fx import (
    DEFAULT_STALE_AFTER_DAYS,
    FxLookup,
    FxMissing,
    FxObservation,
    MissingReason,
    RateBasis,
    ResolvedRate,
    convert,
    resolve_rate,
)


@dataclass(frozen=True, slots=True)
class FxResult:
    """A converted amount with its rate, or no amount and the reason why the rate is missing."""

    pair: str  # "from/to"
    amount: Decimal | None
    rate: ResolvedRate | None = None
    missing: MissingReason | None = None

    @property
    def is_stale(self) -> bool:
        return self.rate is not None and self.rate.is_stale

    @property
    def rate_date(self) -> date | None:
        return self.rate.rate_date if self.rate is not None else None

    @property
    def observation_ids(self) -> tuple[uuid.UUID, ...]:
        return self.rate.observation_ids if self.rate is not None else ()


class ReferenceFx:
    """Reference-rate conversion over fixed observations; rates are cached per pair and day."""

    def __init__(
        self,
        observations: Iterable[FxObservation],
        stale_after_days: int = DEFAULT_STALE_AFTER_DAYS,
    ) -> None:
        self._observations = tuple(observations)
        self._stale_after_days = stale_after_days
        self._rates: dict[tuple[str, str, date], FxLookup] = {}

    def rate(self, from_currency: str, to_currency: str, day: date) -> FxLookup:
        """Latest reference rate on or before ``day``; the same currency needs none."""
        key = (from_currency, to_currency, day)
        if key not in self._rates:
            self._rates[key] = resolve_rate(
                self._observations,
                from_currency,
                to_currency,
                day,
                basis=RateBasis.REFERENCE,
                stale_after_days=self._stale_after_days,
            )
        return self._rates[key]

    def convert(self, amount: Decimal, from_currency: str, to_currency: str, day: date) -> FxResult:
        pair = f"{from_currency}/{to_currency}"
        converted = convert(
            amount, from_currency, to_currency, self.rate(from_currency, to_currency, day)
        )
        if isinstance(converted, FxMissing):
            return FxResult(pair, None, missing=converted.reason)
        return FxResult(pair, converted.amount, converted.rate)
