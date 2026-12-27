"""How FX rates and prices are revised in PostgreSQL: what counts as a change, and the locks.

Rows are never committed: every test rolls its transaction back. SYNTHETIC data only.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.market_data.fx import USD_CRC, CurrencyPair
from app.market_data.fx_csv import FxImportRow
from app.market_data.fx_store import import_fx_rows
from app.market_data.models import FxRate, PriceKind, SecurityPrice
from app.market_data.price_store import import_price_rows
from app.market_data.prices_csv import InstrumentKey, PriceImportRow
from app.portfolio.models import Instrument

pytestmark = pytest.mark.integration

DAY = date(2095, 6, 1)
SOURCE = "SYNTHETIC-REVISIONS"
FX = FxImportRow(2, USD_CRC, DAY, PriceKind.MID, Decimal("500.10"), SOURCE, "https://a.invalid")
PRICE = PriceImportRow(
    2, InstrumentKey("ISIN", "XS0000000000"), DAY, "USD", Decimal("10.50"), None, SOURCE
)


@pytest.fixture
def db(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as session:
        yield session
        session.rollback()


@pytest.fixture
def instrument(db: Session) -> uuid.UUID:
    row = Instrument(
        type="etf", symbol="SYNREV", exchange="SYNX", quote_currency="USD", name="Synthetic"
    )
    db.add(row)
    db.flush()
    return row.id


def _fx(db: Session, *rows: FxImportRow) -> tuple[int, int, int, list[tuple[str, int]]]:
    s = import_fx_rows(db, rows)
    return s.inserted, s.revised, s.unchanged, [(o.value, n) for _, o, n in s.outcomes]


def _prices(
    db: Session, instrument: uuid.UUID, *rows: PriceImportRow
) -> tuple[int, int, int, list[tuple[str, int]]]:
    s = import_price_rows(db, [(row, instrument) for row in rows])
    return s.inserted, s.revised, s.unchanged, [(o.value, n) for _, o, n in s.outcomes]


def _import_locks(db: Session) -> set[int]:
    rows = db.scalars(
        text(
            "SELECT objid::bigint FROM pg_locks"
            " WHERE locktype = 'advisory' AND classid = 0 AND pid = pg_backend_pid()"
        )
    )
    return set(rows)


def test_fx_compares_only_the_rate(db: Session) -> None:
    assert _fx(db, FX) == (1, 0, 0, [("inserted", 1)])
    same_number = replace(FX, rate=Decimal("500.1"), source_uri="https://b.invalid")
    assert _fx(db, same_number) == (0, 0, 1, [("unchanged", 1)])
    assert _fx(db, replace(FX, rate=Decimal("500.2"))) == (0, 1, 0, [("revised", 2)])
    # Equal to an older revision but not to the latest one: a change.
    assert _fx(db, FX) == (0, 1, 0, [("revised", 3)])
    stored = db.execute(
        select(FxRate.revision, FxRate.rate, FxRate.source_uri)
        .where(FxRate.source == SOURCE)
        .order_by(FxRate.revision)
    ).all()
    assert [tuple(r) for r in stored] == [
        (1, Decimal("500.1"), "https://a.invalid"),
        (2, Decimal("500.2"), "https://a.invalid"),
        (3, Decimal("500.1"), "https://a.invalid"),
    ]


def test_fx_identity_is_pair_date_kind_and_source(db: Session) -> None:
    others = [
        replace(FX, pair=CurrencyPair("CRC", "USD")),
        replace(FX, rate_date=date(2095, 6, 2)),
        replace(FX, kind=PriceKind.BUY),
        replace(FX, source=f"{SOURCE}-2"),
    ]
    assert _fx(db, FX, *others) == (5, 0, 0, [("inserted", 1)] * 5)
    assert _fx(db, *others, FX) == (0, 0, 5, [("unchanged", 1)] * 5)


def test_rows_of_one_call_revise_each_other_in_order(db: Session, instrument: uuid.UUID) -> None:
    changed = replace(FX, rate=Decimal("501"))
    expected = (1, 2, 1, [("inserted", 1), ("revised", 2), ("unchanged", 2), ("revised", 3)])
    assert _fx(db, FX, changed, changed, FX) == expected
    moved = replace(PRICE, close=Decimal("11"))
    assert _prices(db, instrument, PRICE, moved, moved, PRICE) == expected


def test_prices_compare_currency_close_and_adjusted_close(
    db: Session, instrument: uuid.UUID
) -> None:
    assert _prices(db, instrument, PRICE) == (1, 0, 0, [("inserted", 1)])
    same_number = replace(PRICE, close=Decimal("10.5"))
    assert _prices(db, instrument, same_number) == (0, 0, 1, [("unchanged", 1)])
    adjusted = replace(PRICE, adjusted_close=Decimal("10"))
    assert _prices(db, instrument, adjusted) == (0, 1, 0, [("revised", 2)])
    other_currency = replace(adjusted, currency="CRC")
    assert _prices(db, instrument, other_currency) == (0, 1, 0, [("revised", 3)])
    assert _prices(db, instrument, replace(other_currency, close=Decimal("9"))) == (
        0,
        1,
        0,
        [("revised", 4)],
    )
    # The instrument is the resolved one, whatever identifier the file used.
    renamed = replace(
        other_currency, close=Decimal("9"), instrument=InstrumentKey("IBKR_CONID", "1")
    )
    assert _prices(db, instrument, renamed) == (0, 0, 1, [("unchanged", 4)])
    stored = db.execute(
        select(
            SecurityPrice.revision,
            SecurityPrice.currency,
            SecurityPrice.close,
            SecurityPrice.adjusted_close,
        )
        .where(SecurityPrice.instrument_id == instrument)
        .order_by(SecurityPrice.revision)
    ).all()
    assert [tuple(r) for r in stored] == [
        (1, "USD", Decimal("10.5"), None),
        (2, "USD", Decimal("10.5"), Decimal("10")),
        (3, "CRC", Decimal("10.5"), Decimal("10")),
        (4, "CRC", Decimal("9"), Decimal("10")),
    ]


def test_fx_and_price_imports_hold_different_locks(db: Session, instrument: uuid.UUID) -> None:
    _fx(db)
    _prices(db, instrument)
    assert _import_locks(db) == set()  # nothing to store, nothing locked
    _fx(db, FX)
    assert _import_locks(db) == {0x57494658}
    _prices(db, instrument, PRICE)
    assert _import_locks(db) == {0x57494658, 0x57495058}
