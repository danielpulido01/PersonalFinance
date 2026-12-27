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
from datetime import date, timedelta
from decimal import Decimal
from typing import Final

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session

from app.market_data.models import SecurityPrice
from app.market_data.prices import PriceObservation, latest_price_revisions
from app.market_data.prices_csv import InstrumentKey, PriceImportRow
from app.market_data.providers import DateRange
from app.market_data.revisions import RevisionSummary, append_revisions
from app.portfolio.models import Instrument, InstrumentIdentifier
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
