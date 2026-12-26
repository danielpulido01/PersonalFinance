"""Instrument registry: resolve broker-reported instruments to ``private.instrument`` rows.

Instruments and their identifiers are shared reference data (no workspace). An identifier
``(namespace, identifier)`` has at most one *current* owner (``valid_to IS NULL``, enforced by a
partial unique index). Resolution of one :class:`~app.ingestion.contracts.InstrumentRef`:

1. Look up every reported identifier (IBKR_CONID, ISIN, ticker_exchange). If they point at more
   than one instrument the reference is **conflicting**: it is not resolved (the caller keeps
   the affected events for review) and nothing is guessed.
2. One instrument found: reuse it and attach the reported identifiers it does not have yet.
3. None found: reuse the ``(symbol, exchange)`` instrument if it exists and carries no
   identifier of the same namespace with a different value, else create the instrument.

Writes are serialized with a transaction-scoped advisory lock, so concurrent imports of the
same instrument resolve to one row.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select, text, tuple_
from sqlalchemy.orm import Session

from app.ingestion.contracts import InstrumentRef
from app.portfolio.models import Instrument, InstrumentIdentifier

_ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_TYPES = {"STK": "equity", "ETF": "etf"}
UNKNOWN_EXCHANGE = "UNKNOWN"


@dataclass(frozen=True)
class Resolution:
    instrument_ids: dict[str, uuid.UUID]
    #: Instrument keys whose identifiers point at different instruments.
    conflicts: tuple[str, ...]


def _symbol(ref: InstrumentRef) -> str:
    if ref.symbol:
        return ref.symbol[:32]
    conid = next((i.identifier for i in ref.identifiers if i.namespace == "IBKR_CONID"), None)
    return (f"CONID{conid}" if conid else ref.key)[:32]


def _isin(ref: InstrumentRef) -> str | None:
    value = next((i.identifier for i in ref.identifiers if i.namespace == "ISIN"), None)
    return value if value and _ISIN.fullmatch(value) else None


def _current_owners(session: Session, ref: InstrumentRef) -> dict[tuple[str, str], uuid.UUID]:
    pairs = [(i.namespace, i.identifier) for i in ref.identifiers]
    if not pairs:
        return {}
    rows = session.execute(
        select(
            InstrumentIdentifier.namespace,
            InstrumentIdentifier.identifier,
            InstrumentIdentifier.instrument_id,
        ).where(
            tuple_(InstrumentIdentifier.namespace, InstrumentIdentifier.identifier).in_(pairs),
            InstrumentIdentifier.valid_to.is_(None),
        )
    )
    return {(r.namespace, r.identifier): r.instrument_id for r in rows}


def _namespaces_of(session: Session, instrument_id: uuid.UUID) -> dict[str, str]:
    rows = session.execute(
        select(InstrumentIdentifier.namespace, InstrumentIdentifier.identifier).where(
            InstrumentIdentifier.instrument_id == instrument_id,
            InstrumentIdentifier.valid_to.is_(None),
        )
    )
    return {r.namespace: r.identifier for r in rows}


def resolve_instrument(session: Session, ref: InstrumentRef) -> uuid.UUID | None:
    """Resolve (or register) one instrument; ``None`` when its identifiers conflict."""
    owners = _current_owners(session, ref)
    found = set(owners.values())
    if len(found) > 1:
        return None
    if found:
        instrument_id = found.pop()
    else:
        symbol = _symbol(ref)
        exchange = (ref.listing_exchange or UNKNOWN_EXCHANGE)[:32]
        existing = session.scalars(
            select(Instrument).where(Instrument.symbol == symbol, Instrument.exchange == exchange)
        ).first()
        if existing is not None:
            have = _namespaces_of(session, existing.id)
            if any(have.get(i.namespace, i.identifier) != i.identifier for i in ref.identifiers):
                return None  # same ticker, different security (e.g. a reused symbol)
            instrument_id = existing.id
        else:
            if ref.currency is None:
                return None
            instrument = Instrument(
                symbol=symbol,
                exchange=exchange,
                name=(ref.description or symbol)[:200],
                type=_TYPES.get(ref.asset_category or "", "other"),
                quote_currency=ref.currency,
                isin=_isin(ref),
            )
            session.add(instrument)
            session.flush()
            instrument_id = instrument.id
    have = _namespaces_of(session, instrument_id)
    missing = []
    for ident in ref.identifiers:
        if ident.namespace in have:
            if have[ident.namespace] != ident.identifier:
                return None  # e.g. a second ISIN for the same conid: needs review
            continue
        missing.append(ident)
        have[ident.namespace] = ident.identifier
    for ident in missing:
        session.add(
            InstrumentIdentifier(
                instrument_id=instrument_id,
                namespace=ident.namespace,
                identifier=ident.identifier,
            )
        )
    session.flush()
    return instrument_id


def resolve_instruments(session: Session, refs: Iterable[InstrumentRef]) -> Resolution:
    """Resolve every reference (sorted by key) under the registry lock."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('instrument_registry', 0))")
    )
    ids: dict[str, uuid.UUID] = {}
    conflicts: list[str] = []
    for ref in sorted(refs, key=lambda r: r.key):
        resolved = resolve_instrument(session, ref)
        if resolved is None:
            conflicts.append(ref.key)
        else:
            ids[ref.key] = resolved
    return Resolution(ids, tuple(conflicts))
