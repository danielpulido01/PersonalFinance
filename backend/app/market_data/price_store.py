"""Persistence of instrument prices in ``market.security_price`` (revisioned, never updated).

Revision policy (same as FX, :mod:`app.market_data.fx_store`):

* Identity of an observation: ``(instrument, price_date, source)``.
* New identity -> revision 1; same ``(currency, close, adjusted_close)`` as the latest
  revision -> ``unchanged`` (idempotent re-import); anything different -> ``latest + 1``.

Instrument identifiers in the file are resolved against the shared registry
(``private.instrument_identifier`` current rows; ``ticker_exchange`` also matches
``instrument(symbol, exchange)``). Unknown or ambiguous identifiers and a currency that differs
from the instrument's quote currency are row errors: the import never creates instruments and
never stores a price in the wrong unit.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session

from app.market_data.fx_store import RowOutcome
from app.market_data.models import SecurityPrice
from app.market_data.prices import PriceObservation, latest_price_revisions
from app.market_data.prices_csv import InstrumentKey, PriceImportRow
from app.market_data.providers import DateRange
from app.portfolio.models import Instrument, InstrumentIdentifier
from app.tabular.reader import RowIssue

#: ``pg_advisory_xact_lock`` key for price imports ("WIPX").
PRICE_IMPORT_LOCK_KEY: Final = 0x57495058
#: Days before the as-of date searched for the latest price (older prices are "missing").
PRICE_LOOKBACK_DAYS: Final = 366


@dataclass(slots=True)
class PriceImportSummary:
    inserted: int = 0
    revised: int = 0
    unchanged: int = 0
    outcomes: list[tuple[PriceImportRow, RowOutcome, int]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _InstrumentInfo:
    id: uuid.UUID
    quote_currency: str


def to_price_observation(row: SecurityPrice) -> PriceObservation:
    return PriceObservation(
        instrument_id=row.instrument_id,
        price_date=row.price_date,
        currency=row.currency,
        close=row.close,
        adjusted_close=row.adjusted_close,
        source=row.source,
        revision=row.revision,
        id=row.id,
    )


def resolve_price_instruments(
    session: Session, keys: Iterable[InstrumentKey]
) -> dict[InstrumentKey, _InstrumentInfo | None]:
    """Map each key to its instrument (``None``: unknown or ambiguous)."""
    wanted = set(keys)
    out: dict[InstrumentKey, _InstrumentInfo | None] = {k: None for k in wanted}
    if not wanted:
        return out
    pairs = [(k.namespace, k.identifier) for k in wanted]
    owners: dict[InstrumentKey, set[uuid.UUID]] = {k: set() for k in wanted}
    for ns, ident, instrument_id in session.execute(
        select(
            InstrumentIdentifier.namespace,
            InstrumentIdentifier.identifier,
            InstrumentIdentifier.instrument_id,
        ).where(
            tuple_(InstrumentIdentifier.namespace, InstrumentIdentifier.identifier).in_(pairs),
            InstrumentIdentifier.valid_to.is_(None),
        )
    ):
        key = next((k for k in wanted if (k.namespace, k.identifier) == (ns, ident)), None)
        if key is not None:
            owners[key].add(instrument_id)
    tickers = {
        tuple(k.identifier.split(":", 1)): k for k in wanted if k.namespace == "ticker_exchange"
    }
    if tickers:
        for instrument_id, symbol, exchange in session.execute(
            select(Instrument.id, Instrument.symbol, Instrument.exchange).where(
                tuple_(func.upper(Instrument.symbol), func.upper(Instrument.exchange)).in_(
                    list(tickers)
                )
            )
        ):
            owners[tickers[(symbol.upper(), exchange.upper())]].add(instrument_id)
    isins = {k.identifier: k for k in wanted if k.namespace == "ISIN"}
    if isins:
        for instrument_id, isin in session.execute(
            select(Instrument.id, Instrument.isin).where(Instrument.isin.in_(list(isins)))
        ):
            if isin is not None:
                owners[isins[isin]].add(instrument_id)
    ids = {i for found in owners.values() for i in found}
    currencies: dict[uuid.UUID, str] = {
        instrument_id: ccy
        for instrument_id, ccy in session.execute(
            select(Instrument.id, Instrument.quote_currency).where(Instrument.id.in_(list(ids)))
        )
    }
    for key, found in owners.items():
        if len(found) == 1:
            only = next(iter(found))
            out[key] = _InstrumentInfo(only, currencies[only])
    return out


@dataclass(slots=True)
class ValidatedPrices:
    #: Rows to store with their instrument (one per ``(instrument, date, source)``).
    items: list[tuple[PriceImportRow, uuid.UUID]] = field(default_factory=list)
    errors: list[RowIssue] = field(default_factory=list)
    #: Identical rows naming the same instrument through different identifiers.
    duplicates_collapsed: int = 0


def validate_price_rows(session: Session, rows: Sequence[PriceImportRow]) -> ValidatedPrices:
    """Resolve instruments and check currencies (see module docstring)."""
    resolved = resolve_price_instruments(session, (r.instrument for r in rows))
    out = ValidatedPrices()
    errors = out.errors
    seen: dict[tuple[uuid.UUID, date, str], PriceImportRow] = {}
    for row in rows:
        info = resolved.get(row.instrument)
        if info is None:
            errors.append(RowIssue(row.row_number, "instrument", "unknown_instrument"))
            continue
        if info.quote_currency != row.currency:
            errors.append(RowIssue(row.row_number, "currency", "currency_mismatch"))
            continue
        key = (info.id, row.price_date, row.source)
        previous = seen.get(key)
        if previous is not None:
            if previous.values != row.values:
                # Two identifiers of one instrument with different values in the same file.
                errors.append(RowIssue(row.row_number, "close", "conflicting_duplicate"))
            else:
                out.duplicates_collapsed += 1
            continue
        seen[key] = row
        out.items.append((row, info.id))
    return out


def import_price_rows(
    session: Session, items: Sequence[tuple[PriceImportRow, uuid.UUID]]
) -> PriceImportSummary:
    """Store validated rows (from :func:`validate_price_rows`) with revision handling.

    The caller owns the transaction.
    """
    summary = PriceImportSummary()
    if not items:
        return summary
    session.execute(select(func.pg_advisory_xact_lock(PRICE_IMPORT_LOCK_KEY)))
    start = min(r.price_date for r, _ in items)
    end = max(r.price_date for r, _ in items)
    existing = session.scalars(
        select(SecurityPrice).where(
            SecurityPrice.instrument_id.in_(list({i for _, i in items})),
            SecurityPrice.price_date.between(start, end),
        )
    ).all()
    latest: dict[tuple[uuid.UUID, date, str], SecurityPrice] = {}
    for stored in existing:
        key = (stored.instrument_id, stored.price_date, stored.source)
        if key not in latest or stored.revision > latest[key].revision:
            latest[key] = stored
    written: dict[tuple[uuid.UUID, date, str], tuple[int, tuple[str, Decimal, Decimal | None]]]
    written = {k: (v.revision, (v.currency, v.close, v.adjusted_close)) for k, v in latest.items()}
    for row, instrument_id in items:
        key = (instrument_id, row.price_date, row.source)
        current = written.get(key)
        if current is not None and current[1] == row.values:
            summary.unchanged += 1
            summary.outcomes.append((row, RowOutcome.UNCHANGED, current[0]))
            continue
        revision = 1 if current is None else current[0] + 1
        session.add(
            SecurityPrice(
                instrument_id=instrument_id,
                price_date=row.price_date,
                currency=row.currency,
                close=row.close,
                adjusted_close=row.adjusted_close,
                source=row.source,
                revision=revision,
            )
        )
        written[key] = (revision, row.values)
        outcome = RowOutcome.INSERTED if current is None else RowOutcome.REVISED
        if outcome is RowOutcome.INSERTED:
            summary.inserted += 1
        else:
            summary.revised += 1
        summary.outcomes.append((row, outcome, revision))
    session.flush()
    return summary


def load_price_rows(
    session: Session,
    instrument_ids: Iterable[uuid.UUID],
    date_range: DateRange,
    *,
    latest_only: bool = True,
) -> list[SecurityPrice]:
    rows = session.scalars(
        select(SecurityPrice)
        .where(
            SecurityPrice.instrument_id.in_(list(instrument_ids)),
            SecurityPrice.price_date.between(date_range.start, date_range.end),
        )
        .order_by(
            SecurityPrice.instrument_id,
            SecurityPrice.price_date,
            SecurityPrice.source,
            SecurityPrice.revision,
        )
    ).all()
    if not latest_only:
        return list(rows)
    keep = {o.id for o in latest_price_revisions(to_price_observation(r) for r in rows)}
    return [r for r in rows if r.id in keep]


def load_price_candidates(
    session: Session, instrument_ids: Iterable[uuid.UUID], as_of: date
) -> list[PriceObservation]:
    """Observations an as-of price lookup needs for each instrument.

    Per instrument: every revision on its latest date ``<= as_of`` (within
    :data:`PRICE_LOOKBACK_DAYS`); when nothing is dated on or before ``as_of`` the earliest
    future date is included so the lookup can say ``only_future_observations``.
    """
    ids = list(set(instrument_ids))
    if not ids:
        return []
    floor = as_of - timedelta(days=PRICE_LOOKBACK_DAYS)
    past = (
        select(SecurityPrice.instrument_id, func.max(SecurityPrice.price_date).label("day"))
        .where(
            SecurityPrice.instrument_id.in_(ids),
            SecurityPrice.price_date.between(floor, as_of),
        )
        .group_by(SecurityPrice.instrument_id)
    )
    future = (
        select(SecurityPrice.instrument_id, func.min(SecurityPrice.price_date).label("day"))
        .where(SecurityPrice.instrument_id.in_(ids), SecurityPrice.price_date > as_of)
        .group_by(SecurityPrice.instrument_id)
    )
    wanted = {(r.instrument_id, r.day) for r in session.execute(past)}
    with_past = {i for i, _ in wanted}
    wanted |= {
        (r.instrument_id, r.day)
        for r in session.execute(future)
        if r.instrument_id not in with_past
    }
    if not wanted:
        return []
    rows = session.scalars(
        select(SecurityPrice).where(
            tuple_(SecurityPrice.instrument_id, SecurityPrice.price_date).in_(list(wanted))
        )
    ).all()
    return [to_price_observation(r) for r in rows]


class DbPriceProvider:
    """:class:`~app.market_data.providers.PriceProvider` backed by imported observations."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_prices(self, instrument: uuid.UUID, date_range: DateRange) -> list[PriceObservation]:
        rows = load_price_rows(self._session, [instrument], date_range, latest_only=False)
        return [to_price_observation(r) for r in rows]
