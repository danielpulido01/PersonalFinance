"""Market-data provider interfaces (blueprint 5.2): ``get_fx`` and ``get_prices``.

Providers return *observations with source attribution*; they never resolve, fill or convert.
Lookup/conversion policy lives in :mod:`app.market_data.fx`. The MVP provider is the database
of manually imported CSV observations (:class:`app.market_data.fx_store.DbFxProvider`,
:class:`app.market_data.price_store.DbPriceProvider`).
TODO(WI-S04): an automated BCCR adapter after access/licensing are verified.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol, runtime_checkable

from app.market_data.fx import CurrencyPair, FxObservation
from app.market_data.prices import PriceObservation


@dataclass(frozen=True, slots=True)
class DateRange:
    """Inclusive calendar date range ``[start, end]``."""

    start: date
    end: date

    def __post_init__(self) -> None:
        if self.start > self.end:
            raise ValueError("start_after_end")

    def __contains__(self, day: object) -> bool:
        return isinstance(day, date) and self.start <= day <= self.end


@runtime_checkable
class FxProvider(Protocol):
    def get_fx(self, pair: CurrencyPair, date_range: DateRange) -> Sequence[FxObservation]:
        """Observations dated within ``date_range`` for ``pair`` *and* its inverse orientation
        (all revisions are allowed; consumers keep the latest via ``latest_revisions``)."""
        ...


@runtime_checkable
class PriceProvider(Protocol):
    def get_prices(
        self, instrument: uuid.UUID, date_range: DateRange
    ) -> Sequence[PriceObservation]:
        """End-of-day observations of ``instrument`` dated within ``date_range`` (all
        revisions; consumers keep the latest via ``latest_price_revisions``). Unadjusted
        ``close`` values holdings; ``adjusted_close`` is informational only."""
        ...
