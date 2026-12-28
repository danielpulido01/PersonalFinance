"""Persistence of instrument prices in ``market.security_price`` (revisioned, never updated).

Revision policy (see :mod:`app.market_data.revisions`): the identity of an observation is
``(instrument, price_date, source)`` and ``(currency, close, adjusted_close)`` are compared.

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
from datetime import date
from decimal import Decimal
from typing import Final

from sqlalchemy import ARRAY, Date, Uuid, func, literal, select, true, tuple_
from sqlalchemy.orm import Session

from app.core.models import Instrument, InstrumentIdentifier
from app.market_data.models import SecurityPrice
from app.market_data.prices import PriceObservation, latest_price_revisions
from app.market_data.prices_csv import InstrumentKey, PriceImportRow
from app.market_data.providers import DateRange
from app.market_data.revisions import RevisionSummary, append_revisions
from app.tabular.reader import RowIssue

#: ``pg_advisory_xact_lock`` key for price imports ("WIPX").
PRICE_IMPORT_LOCK_KEY: Final = 0x57495058
#: Days before the as-of date searched for the latest price (older prices are "missing").
PRICE_LOOKBACK_DAYS: Final = 366

#: A validated row with the instrument it names.
PriceItem = tuple[PriceImportRow, uuid.UUID]
#: Identity of an observation: instrument, date, source.
PriceKey = tuple[uuid.UUID, date, str]
#: What makes a new revision: currency, close, adjusted close.
PriceValues = tuple[str, Decimal, Decimal | None]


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
    items: list[PriceItem] = field(default_factory=list)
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


def import_price_rows(session: Session, items: Sequence[PriceItem]) -> RevisionSummary[PriceItem]:
    """Store validated rows (from :func:`validate_price_rows`) with revision handling.

    The caller owns the transaction.
    """

    def stored() -> list[tuple[PriceKey, int, PriceValues]]:
        days = [row.price_date for row, _ in items]
        found = session.scalars(
            select(SecurityPrice).where(
                SecurityPrice.instrument_id.in_({instrument_id for _, instrument_id in items}),
                SecurityPrice.price_date.between(min(days), max(days)),
            )
        )
        return [
            (
                (p.instrument_id, p.price_date, p.source),
                p.revision,
                (p.currency, p.close, p.adjusted_close),
            )
            for p in found
        ]

    def make(item: PriceItem, revision: int) -> SecurityPrice:
        row, instrument_id = item
        return SecurityPrice(
            instrument_id=instrument_id,
            price_date=row.price_date,
            currency=row.currency,
            close=row.close,
            adjusted_close=row.adjusted_close,
            source=row.source,
            revision=revision,
        )

    return append_revisions(
        session,
        items,
        lock_key=PRICE_IMPORT_LOCK_KEY,
        key=lambda item: (item[1], item[0].price_date, item[0].source),
        value=lambda item: item[0].values,
        stored=stored,
        make=make,
    )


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


def candidate_price_dates(
    session: Session, instrument_ids: Iterable[uuid.UUID], days: Iterable[date]
) -> dict[tuple[date, uuid.UUID], date]:
    """The price date an as-of lookup on each of ``days`` needs, per ``(day, instrument)``.

    The latest date ``<= day`` within :data:`PRICE_LOOKBACK_DAYS`; when there is none, the
    earliest future date, so the lookup can say ``only_future_observations``. Pairs without
    either are left out.
    """
    ids, wanted = list(set(instrument_ids)), list(set(days))
    if not ids or not wanted:
        return {}
    day_rows = select(func.unnest(literal(wanted, ARRAY(Date)), type_=Date).label("day")).subquery()
    id_rows = select(func.unnest(literal(ids, ARRAY(Uuid)), type_=Uuid).label("id")).subquery()
    day, instrument = day_rows.c.day, id_rows.c.id
    same = SecurityPrice.instrument_id == instrument
    # One index lookup per pair, however long the price history is.
    past = select(func.max(SecurityPrice.price_date)).where(
        same, SecurityPrice.price_date.between(day - PRICE_LOOKBACK_DAYS, day)
    )
    future = select(func.min(SecurityPrice.price_date)).where(same, SecurityPrice.price_date > day)
    found = func.coalesce(past.scalar_subquery(), future.scalar_subquery())
    rows = session.execute(
        select(day, instrument, found).select_from(day_rows).join(id_rows, true())
    )
    return {(d, i): price_date for d, i, price_date in rows if price_date is not None}


def load_prices_on(
    session: Session, pairs: Iterable[tuple[uuid.UUID, date]]
) -> dict[tuple[uuid.UUID, date], list[PriceObservation]]:
    """Every source and revision dated exactly on the given ``(instrument, date)`` pairs."""
    wanted = list(set(pairs))
    if not wanted:
        return {}
    rows = session.scalars(
        select(SecurityPrice).where(
            tuple_(SecurityPrice.instrument_id, SecurityPrice.price_date).in_(wanted)
        )
    )
    out: dict[tuple[uuid.UUID, date], list[PriceObservation]] = {}
    for row in rows:
        out.setdefault((row.instrument_id, row.price_date), []).append(to_price_observation(row))
    return out


class DbPriceProvider:
    """:class:`~app.market_data.providers.PriceProvider` backed by imported observations."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_prices(self, instrument: uuid.UUID, date_range: DateRange) -> list[PriceObservation]:
        rows = load_price_rows(self._session, [instrument], date_range, latest_only=False)
        return [to_price_observation(r) for r in rows]
