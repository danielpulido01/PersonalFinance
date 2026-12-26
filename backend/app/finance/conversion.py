"""Presentation FX for report values (blueprint 5.2; separate from book conversion).

* Same currency: factor 1, no rate.
* A flow posting reported in the workspace **book currency** uses its stored
  ``amount_book`` - the immutable rate recorded when it was booked (``fx_rate_id``).
* Anything else uses the **reference** rate as of the relevant date (the posting's effective
  date for flows, the report ``as_of`` for balances): latest observation on or before that
  date, labeled stale when older than ``stale_after_days``. A missing rate yields
  ``value=None`` and a reason, never zero.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.finance.envelope import Quality
from app.finance.inputs import PostingRow
from app.market_data.fx import (
    ConvertedAmount,
    FxLookup,
    FxMissing,
    FxObservation,
    RateBasis,
    convert,
    resolve_rate,
)


@dataclass(frozen=True, slots=True)
class Converted:
    value: Decimal | None
    quality: Quality
    rate_ids: tuple[uuid.UUID, ...] = ()
    rate_date: date | None = None
    reason: str | None = None
    pair: str | None = None


class PresentationFx:
    """Cached reference-rate conversion over a fixed set of observations."""

    def __init__(self, observations: tuple[FxObservation, ...], stale_after_days: int) -> None:
        self._obs = observations
        self._stale = stale_after_days
        self._cache: dict[tuple[str, str, date], FxLookup] = {}

    def lookup(self, from_ccy: str, to_ccy: str, as_of: date) -> FxLookup:
        key = (from_ccy, to_ccy, as_of)
        if key not in self._cache:
            self._cache[key] = resolve_rate(
                self._obs,
                from_ccy,
                to_ccy,
                as_of,
                basis=RateBasis.REFERENCE,
                stale_after_days=self._stale,
            )
        return self._cache[key]

    def amount(self, value: Decimal, from_ccy: str, to_ccy: str, as_of: date) -> Converted:
        if from_ccy == to_ccy:
            return Converted(value, Quality.OK)
        pair = f"{from_ccy}/{to_ccy}"
        rate = self.lookup(from_ccy, to_ccy, as_of)
        result = convert(value, from_ccy, to_ccy, rate)
        if isinstance(result, FxMissing):
            return Converted(None, Quality.MISSING_FX, reason=str(result.reason), pair=pair)
        assert isinstance(result, ConvertedAmount)  # noqa: S101 - narrowing
        resolved = result.rate
        quality = Quality.STALE_FX if resolved.is_stale else Quality.OK
        return Converted(
            result.amount,
            quality,
            rate_ids=resolved.observation_ids,
            rate_date=resolved.rate_date,
            reason="stale" if resolved.is_stale else None,
            pair=pair,
        )

    def posting(self, posting: PostingRow, sign: int, report_currency: str) -> Converted:
        """Convert ``sign * posting amount`` into the report currency (see module doc)."""
        native = sign * posting.amount_native
        if posting.currency == report_currency:
            return Converted(native, Quality.OK)
        if posting.book_currency == report_currency:
            ids = (posting.fx_rate_id,) if posting.fx_rate_id is not None else ()
            return Converted(sign * posting.amount_book, Quality.OK, rate_ids=ids)
        return self.amount(native, posting.currency, report_currency, posting.effective_date)
