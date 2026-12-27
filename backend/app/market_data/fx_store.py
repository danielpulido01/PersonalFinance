"""Persistence of FX observations in ``market.fx_rate`` (public data, no workspace scope).

Revision policy (rows are never updated or deleted):

* The identity of an observation is ``(base, quote, rate_date, kind, source)``.
* Importing an identity that does not exist inserts revision 1.
* Re-importing the same value as the *latest* revision is a no-op (``unchanged``), so an
  import is idempotent. Values compare numerically (``505.10`` == ``505.1``).
* A different value inserts ``latest + 1`` (``revised``); earlier revisions stay for audit and
  for reproducing results computed from them.

Concurrent imports are serialized by a transaction-scoped advisory lock; the unique constraint
on ``revision`` is the final guard.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import Session

from app.market_data.fx import (
    CurrencyPair,
    FxObservation,
    RateBasis,
    kinds_for,
    latest_revisions,
)
from app.market_data.fx_csv import FxImportRow
from app.market_data.models import FxRate, PriceKind
from app.market_data.providers import DateRange

#: ``pg_advisory_xact_lock`` key for FX imports (arbitrary constant, "WIFX").
FX_IMPORT_LOCK_KEY: Final = 0x57494658
#: Rows before the latest as-of date loaded so a buy/sell midpoint on that date is complete.
AS_OF_WINDOW_DAYS: Final = 31


class RowOutcome(StrEnum):
    INSERTED = "inserted"
    REVISED = "revised"
    UNCHANGED = "unchanged"


@dataclass(slots=True)
class FxImportSummary:
    inserted: int = 0
    revised: int = 0
    unchanged: int = 0
    outcomes: list[tuple[FxImportRow, RowOutcome, int]] = field(default_factory=list)


def to_observation(row: FxRate) -> FxObservation:
    return FxObservation(
        pair=CurrencyPair(row.base_currency, row.quote_currency),
        rate_date=row.rate_date,
        kind=row.price_kind,
        rate=row.rate,
        source=row.source,
        revision=row.revision,
        id=row.id,
        source_uri=row.source_uri,
    )


def _pair_filter(pair: CurrencyPair, *, both_orientations: bool = True) -> ColumnElement[bool]:
    direct = and_(FxRate.base_currency == pair.base, FxRate.quote_currency == pair.quote)
    if not both_orientations:
        return direct
    inverse = and_(FxRate.base_currency == pair.quote, FxRate.quote_currency == pair.base)
    return or_(direct, inverse)


def _source_filter(source: str | None) -> tuple[ColumnElement[bool], ...]:
    return () if source is None else (FxRate.source == source,)


def import_fx_rows(session: Session, rows: Sequence[FxImportRow]) -> FxImportSummary:
    """Store validated rows with revision handling. The caller owns the transaction."""
    summary = FxImportSummary()
    if not rows:
        return summary
    session.execute(select(func.pg_advisory_xact_lock(FX_IMPORT_LOCK_KEY)))
    start = min(row.rate_date for row in rows)
    end = max(row.rate_date for row in rows)
    pairs = {row.pair for row in rows}
    existing = session.scalars(
        select(FxRate).where(
            or_(*(_pair_filter(p, both_orientations=False) for p in pairs)),
            FxRate.rate_date.between(start, end),
        )
    ).all()
    latest: dict[tuple[CurrencyPair, date, PriceKind, str], tuple[int, Decimal]] = {}
    for stored in existing:
        key = (
            CurrencyPair(stored.base_currency, stored.quote_currency),
            stored.rate_date,
            stored.price_kind,
            stored.source,
        )
        if key not in latest or stored.revision > latest[key][0]:
            latest[key] = (stored.revision, stored.rate)
    for row in rows:
        current = latest.get(row.key)
        if current is not None and current[1] == row.rate:
            summary.unchanged += 1
            summary.outcomes.append((row, RowOutcome.UNCHANGED, current[0]))
            continue
        revision = 1 if current is None else current[0] + 1
        session.add(
            FxRate(
                base_currency=row.pair.base,
                quote_currency=row.pair.quote,
                rate_date=row.rate_date,
                price_kind=row.kind,
                rate=row.rate,
                source=row.source,
                source_uri=row.source_uri,
                revision=revision,
            )
        )
        latest[row.key] = (revision, row.rate)
        if current is None:
            summary.inserted += 1
            summary.outcomes.append((row, RowOutcome.INSERTED, revision))
        else:
            summary.revised += 1
            summary.outcomes.append((row, RowOutcome.REVISED, revision))
    session.flush()
    return summary


def load_fx_rows(
    session: Session,
    pair: CurrencyPair,
    date_range: DateRange,
    *,
    latest_only: bool = True,
    source: str | None = None,
) -> list[FxRate]:
    """Stored rows for ``pair`` and its inverse within the range, ordered for display."""
    rows = session.scalars(
        select(FxRate)
        .where(
            _pair_filter(pair),
            FxRate.rate_date.between(date_range.start, date_range.end),
            *_source_filter(source),
        )
        .order_by(
            FxRate.rate_date,
            FxRate.base_currency,
            FxRate.price_kind,
            FxRate.source,
            FxRate.revision,
        )
    ).all()
    if not latest_only:
        return list(rows)
    keep = {obs.id for obs in latest_revisions(to_observation(r) for r in rows)}
    return [r for r in rows if r.id in keep]


def load_as_of_candidates(
    session: Session,
    pair: CurrencyPair,
    as_of: date,
    kinds: Iterable[PriceKind],
    *,
    source: str | None = None,
) -> list[FxObservation]:
    """Observations an as-of lookup on ``as_of`` needs (latest date <= as_of, plus a window).

    When nothing is dated on or before ``as_of``, the earliest future date is returned so the
    pure lookup can report ``only_future_observations`` instead of ``no_observation``.
    """
    scope = (_pair_filter(pair), FxRate.price_kind.in_(list(kinds)), *_source_filter(source))
    base = select(FxRate).where(*scope)
    latest_day = session.scalar(
        select(func.max(FxRate.rate_date)).where(*scope, FxRate.rate_date <= as_of)
    )
    if latest_day is not None:
        query = base.where(
            FxRate.rate_date.between(latest_day - timedelta(days=AS_OF_WINDOW_DAYS), as_of)
        )
    else:
        first_future = session.scalar(
            select(func.min(FxRate.rate_date)).where(*scope, FxRate.rate_date > as_of)
        )
        if first_future is None:
            return []
        query = base.where(FxRate.rate_date == first_future)
    return [to_observation(r) for r in session.scalars(query).all()]


class FxWindow(StrEnum):
    """How far back :func:`load_reference_fx` reads (a date sets the first day instead)."""

    ALL_HISTORY = "all_history"
    AS_OF = "as_of"


def load_reference_fx(
    session: Session,
    currencies: Iterable[str],
    to_currency: str,
    through: date,
    *,
    window: FxWindow | date,
) -> list[FxObservation]:
    """Reference observations to convert ``currencies`` into ``to_currency`` up to ``through``.

    The window decides whether a sparse series is *stale* or *missing* for a report:

    * ``ALL_HISTORY`` (cash flow, balances): the latest rate is used however old, labelled stale.
    * ``AS_OF`` (valuations of one day): the same, but only the days around the newest row are
      read, and a series that starts later is reported as ``only_future_observations``.
    * a date (performance): rates before it are not loaded, so an event whose latest rate is
      older than that is missing. The observations read are part of the input manifest hash.
    """
    kinds = kinds_for(RateBasis.REFERENCE)
    out: list[FxObservation] = []
    for currency in sorted(set(currencies) - {to_currency}):
        pair = CurrencyPair(currency, to_currency)
        if window is FxWindow.AS_OF:
            out += load_as_of_candidates(session, pair, through, kinds)
            continue
        first = window if isinstance(window, date) else date.min
        rows = load_fx_rows(session, pair, DateRange(first, through))
        out += [to_observation(r) for r in rows if r.price_kind in kinds]
    return out


def latest_stored_reference(
    session: Session, pair: CurrencyPair, day: date, *, since: date | None = None
) -> FxRate | None:
    """The one stored rate the ledger may refer to: newest day first, then ``reference`` before
    ``mid`` (ADR 007), the ``pair`` orientation, the highest revision and the source name.

    Unlike the report lookup there is no ``buy``/``sell`` midpoint: that is not one stored row.
    """
    stmt = select(FxRate).where(
        _pair_filter(pair),
        FxRate.price_kind.in_([PriceKind.REFERENCE, PriceKind.MID]),
        FxRate.rate_date <= day,
    )
    if since is not None:
        stmt = stmt.where(FxRate.rate_date >= since)
    return session.scalars(
        stmt.order_by(
            FxRate.rate_date.desc(),
            (FxRate.price_kind == PriceKind.REFERENCE).desc(),
            (FxRate.base_currency == pair.base).desc(),
            FxRate.revision.desc(),
            FxRate.source,
        ).limit(1)
    ).first()


class DbFxProvider:
    """:class:`~app.market_data.providers.FxProvider` backed by imported observations."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_fx(self, pair: CurrencyPair, date_range: DateRange) -> list[FxObservation]:
        rows = load_fx_rows(self._session, pair, date_range, latest_only=False)
        return [to_observation(r) for r in rows]
