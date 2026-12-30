"""Persistence of FX observations in ``market.fx_rate`` (public data, no workspace scope).

Revision policy (see :mod:`app.market_data.revisions`): the identity of an observation is
``(base, quote, rate_date, kind, source)`` and only the rate is compared, numerically
(``505.10`` == ``505.1``). Earlier revisions stay for audit and for reproducing results computed
from them.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterable, Sequence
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
from app.market_data.revisions import RevisionSummary, append_revisions

#: ``pg_advisory_xact_lock`` key for FX imports (arbitrary constant, "WIFX").
FX_IMPORT_LOCK_KEY: Final = 0x57494658
#: Rows before the latest as-of date loaded so a buy/sell midpoint on that date is complete.
AS_OF_WINDOW_DAYS: Final = 31

#: Identity of an observation.
FxKey = tuple[CurrencyPair, date, PriceKind, str]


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


def import_fx_rows(session: Session, rows: Sequence[FxImportRow]) -> RevisionSummary[FxImportRow]:
    """Store validated rows with revision handling. The caller owns the transaction."""

    def stored() -> list[tuple[FxKey, int, Decimal]]:
        days = [row.rate_date for row in rows]
        found = session.scalars(
            select(FxRate).where(
                or_(*(_pair_filter(p, both_orientations=False) for p in {r.pair for r in rows})),
                FxRate.rate_date.between(min(days), max(days)),
            )
        )
        return [
            (
                (
                    CurrencyPair(r.base_currency, r.quote_currency),
                    r.rate_date,
                    r.price_kind,
                    r.source,
                ),
                r.revision,
                r.rate,
            )
            for r in found
        ]

    def make(row: FxImportRow, revision: int) -> FxRate:
        return FxRate(
            base_currency=row.pair.base,
            quote_currency=row.pair.quote,
            rate_date=row.rate_date,
            price_kind=row.kind,
            rate=row.rate,
            source=row.source,
            source_uri=row.source_uri,
            revision=revision,
        )

    return append_revisions(
        session,
        rows,
        lock_key=FX_IMPORT_LOCK_KEY,
        key=lambda row: row.key,
        value=lambda row: row.rate,
        stored=stored,
        make=make,
    )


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
    return load_candidates_by_day(session, pair, [as_of], kinds, source=source)[as_of]


def load_candidates_by_day(
    session: Session,
    pair: CurrencyPair,
    days: Iterable[date],
    kinds: Iterable[PriceKind],
    *,
    source: str | None = None,
) -> dict[date, list[FxObservation]]:
    """:func:`load_as_of_candidates` for each of ``days``, reading the rates once."""
    ordered = sorted(set(days))
    if not ordered:
        return {}
    window = timedelta(days=AS_OF_WINDOW_DAYS)
    scope = (_pair_filter(pair), FxRate.price_kind.in_(list(kinds)), *_source_filter(source))
    first = session.scalar(
        select(func.max(FxRate.rate_date)).where(*scope, FxRate.rate_date <= ordered[0])
    )
    if first is not None:
        first -= window
    else:
        first = session.scalar(
            select(func.min(FxRate.rate_date)).where(*scope, FxRate.rate_date > ordered[0])
        )
        if first is None:
            return {day: [] for day in ordered}
    rows = session.scalars(
        select(FxRate)
        .where(*scope, FxRate.rate_date.between(first, max(first, ordered[-1])))
        .order_by(FxRate.rate_date)
    )
    observations = [to_observation(r) for r in rows]
    dates = [o.rate_date for o in observations]
    out = {}
    for day in ordered:
        end = bisect_right(dates, day)
        if end:
            out[day] = observations[bisect_left(dates, dates[end - 1] - window) : end]
        else:  # only future rates: the rows of the earliest date
            out[day] = observations[: bisect_right(dates, dates[0])]
    return out


class FxWindow(StrEnum):
    """How far back :func:`load_reference_fx` reads (a date sets the first day instead)."""

    ALL_HISTORY = "all_history"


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
    * a date (performance): rates before it are not loaded, so an event whose latest rate is
      older than that is missing. The observations read are part of the input manifest hash.

    Valuations use :func:`load_reference_fx_by_day`.
    """
    kinds = kinds_for(RateBasis.REFERENCE)
    out: list[FxObservation] = []
    for currency in sorted(set(currencies) - {to_currency}):
        pair = CurrencyPair(currency, to_currency)
        first = window if isinstance(window, date) else date.min
        rows = load_fx_rows(session, pair, DateRange(first, through))
        out += [to_observation(r) for r in rows if r.price_kind in kinds]
    return out


def load_reference_fx_by_day(
    session: Session, currencies: Iterable[str], to_currency: str, days: Collection[date]
) -> dict[str, dict[date, list[FxObservation]]]:
    """Reference observations per currency and day, for valuations of single days.

    The latest rate is used however old, labelled stale, but only the days around it are read. A
    series that starts later is reported as ``only_future_observations``.
    """
    kinds = kinds_for(RateBasis.REFERENCE)
    return {
        currency: load_candidates_by_day(session, CurrencyPair(currency, to_currency), days, kinds)
        for currency in sorted(set(currencies) - {to_currency})
    }


def latest_stored_reference(
    session: Session, pair: CurrencyPair, day: date, *, since: date | None = None
) -> FxRate | None:
    """The one stored rate the ledger may refer to, in the order of the report lookup
    (:func:`app.market_data.fx.lookup_rate`, ADR 007): newest day, ``reference`` before ``mid``,
    the ``pair`` orientation, the source name, and the highest revision of that source.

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
            FxRate.source.collate("C"),  # code point order, like Python
            FxRate.revision.desc(),
        ).limit(1)
    ).first()


class DbFxProvider:
    """:class:`~app.market_data.providers.FxProvider` backed by imported observations."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_fx(self, pair: CurrencyPair, date_range: DateRange) -> list[FxObservation]:
        rows = load_fx_rows(self._session, pair, date_range, latest_only=False)
        return [to_observation(r) for r in rows]
