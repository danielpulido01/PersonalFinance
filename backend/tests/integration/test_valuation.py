"""Price import, valuations, holdings API and the net worth hook (WI-16). SYNTHETIC data only.

Market data is global, so FX rows use a unique source and 2097 dates (no other test uses that
year) and are deleted afterwards; each test registers its own instrument.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.core.models import Workspace
from app.ingestion.models import SourceFile
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType, EntryType
from app.ledger.models import Account, BalanceSnapshot
from app.ledger.service import create_account, post_entry, post_opening_balance, reverse_entry
from app.market_data.models import FxRate, PriceKind, SecurityPrice
from app.market_data.price_store import DbPriceProvider
from app.market_data.providers import DateRange, PriceProvider
from app.portfolio.models import (
    Instrument,
    InstrumentIdentifier,
    PositionSnapshot,
    ValuationItem,
    ValuationRun,
)
from app.portfolio.net_worth import compute_net_worth
from app.portfolio.valuation_service import create_valuation_run
from tests.support.imports import api_client, import_settings

pytestmark = pytest.mark.integration
V1 = "/api/v1"
D = date(2097, 3, 2)  # trades
SNAP = date(2097, 3, 30)  # broker snapshot + price
AS_OF = date(2097, 3, 31)
HEADER = "date,instrument,currency,close,adjusted_close,source\n"


@dataclass(frozen=True)
class Book:
    ws: uuid.UUID
    checking: uuid.UUID
    broker_cash: uuid.UUID
    security: uuid.UUID
    instrument: uuid.UUID
    isin: str
    conid: str


def _isin() -> str:
    body = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ0123456789") for _ in range(9))
    return f"XS{body}{secrets.randbelow(10)}"


@pytest.fixture
def fx_source(session_factory: sessionmaker[Session]) -> Iterator[str]:
    name = f"SYNTHETIC-{uuid.uuid4().hex[:12]}"
    yield name
    with session_factory() as s, s.begin():
        ids = select(FxRate.id).where(FxRate.source == name)
        s.execute(delete(ValuationItem).where(ValuationItem.rate_id.in_(ids)))
        s.execute(delete(FxRate).where(FxRate.source == name))


@pytest.fixture
def api(
    postgres_url: str, tmp_path_factory: pytest.TempPathFactory, new_workspace: Workspace
) -> Iterator[TestClient]:
    settings: Settings = import_settings(postgres_url, tmp_path_factory.mktemp("blobs"))
    with api_client(settings, new_workspace.id) as client:
        yield client


def _instrument(s: Session, currency: str = "USD") -> tuple[uuid.UUID, str, str]:
    tag = uuid.uuid4().hex[:8].upper()
    isin, conid = _isin(), str(secrets.randbelow(10**9) + 10**9)
    inst = Instrument(
        symbol=f"SYN{tag}",
        exchange="SYNTH",
        name="Synthetic ETF",
        type="etf",
        quote_currency=currency,
        isin=isin,
    )
    s.add(inst)
    s.flush()
    s.add_all(
        [
            InstrumentIdentifier(instrument_id=inst.id, namespace="ISIN", identifier=isin),
            InstrumentIdentifier(instrument_id=inst.id, namespace="IBKR_CONID", identifier=conid),
        ]
    )
    s.flush()
    return inst.id, isin, conid


def _account(
    s: Session, ws: uuid.UUID, label: str, type_: AccountType, sub: AccountSubtype, ccy: str
) -> uuid.UUID:
    return create_account(
        s, ws, label=label, type=type_, subtype=sub, currency=ccy, actor="test"
    ).id


def _source_file(s: Session, ws: uuid.UUID) -> uuid.UUID:
    f = SourceFile(
        workspace_id=ws,
        source_type="ibkr_flex",
        content_sha256=secrets.token_hex(32),
        encrypted_blob_ref="synthetic",
        byte_size=1,
    )
    s.add(f)
    s.flush()
    return f.id


@pytest.fixture
def book(session_factory: sessionmaker[Session], new_workspace: Workspace) -> Book:
    return make_book(session_factory, new_workspace.id, D)


def make_book(factory: sessionmaker[Session], ws: uuid.UUID, trade_day: date) -> Book:
    """Checking 1000 USD, broker cash 600 USD, 10 units bought for 400 USD (ledger cost)."""
    with transaction(factory) as s:
        checking = _account(
            s, ws, "Synthetic checking", AccountType.ASSET, AccountSubtype.CHECKING, "USD"
        )
        cash = _account(
            s, ws, "Synthetic broker cash", AccountType.ASSET, AccountSubtype.BROKER_CASH, "USD"
        )
        security = _account(
            s,
            ws,
            "Synthetic broker securities",
            AccountType.ASSET,
            AccountSubtype.BROKER_SECURITY,
            "USD",
        )
        instrument, isin, conid = _instrument(s)
        post_opening_balance(
            s,
            ws,
            s.get_one(Account, checking),
            balance=Decimal("2000"),
            effective_date=trade_day.replace(day=1),
        )
        post_entry(
            s,
            ws,
            DraftEntry(
                effective_date=trade_day,
                type=EntryType.TRANSFER,
                postings=(
                    DraftPosting(cash, Decimal("1000"), "USD"),
                    DraftPosting(checking, Decimal("-1000"), "USD"),
                ),
            ),
        )
        post_entry(
            s,
            ws,
            DraftEntry(
                effective_date=trade_day,
                type=EntryType.TRADE,
                postings=(
                    DraftPosting(
                        security,
                        Decimal("400"),
                        "USD",
                        instrument_id=instrument,
                        quantity=Decimal("10"),
                    ),
                    DraftPosting(cash, Decimal("-400"), "USD"),
                ),
            ),
        )
    return Book(ws, checking, cash, security, instrument, isin, conid)


def _snapshot(
    factory: sessionmaker[Session],
    b: Book,
    qty: str,
    *,
    price: str | None,
    mv: str | None,
    cash: str | None = None,
    day: date = SNAP,
) -> None:
    with transaction(factory) as s:
        file_id = _source_file(s, b.ws)
        s.add(
            PositionSnapshot(
                workspace_id=b.ws,
                account_id=b.security,
                instrument_id=b.instrument,
                as_of_date=day,
                quantity=Decimal(qty),
                reported_price=Decimal(price) if price else None,
                currency="USD",
                reported_market_value=Decimal(mv) if mv else None,
                source_file_id=file_id,
            )
        )
        if cash is not None:
            s.add(
                BalanceSnapshot(
                    workspace_id=b.ws,
                    account_id=b.broker_cash,
                    as_of_date=day,
                    kind="closing",
                    signed_amount_native=Decimal(cash),
                    currency="USD",
                    source_file_id=file_id,
                )
            )


def _import_prices(api: TestClient, body: str, **form: str) -> dict[str, Any]:
    resp = api.post(
        f"{V1}/market-data/import",
        data={"kind": "prices", **form},
        files={"file": ("synthetic-prices.csv", body.encode(), "text/csv")},
    )
    assert resp.status_code == 200, resp.text
    result: dict[str, Any] = resp.json()
    return result


def _fx(factory: sessionmaker[Session], source: str, day: date, rate: str) -> uuid.UUID:
    with transaction(factory) as s:
        row = FxRate(
            base_currency="USD",
            quote_currency="CRC",
            rate_date=day,
            price_kind=PriceKind.REFERENCE,
            rate=Decimal(rate),
            source=source,
        )
        s.add(row)
        s.flush()
        return row.id


def _holdings(api: TestClient, currency: str = "USD", as_of: date = AS_OF) -> dict[str, Any]:
    resp = api.get(
        f"{V1}/portfolio/holdings", params={"as_of": as_of.isoformat(), "currency": currency}
    )
    assert resp.status_code == 200, resp.text
    result: dict[str, Any] = resp.json()
    return result


# --------------------------------------------------------------------------- price import


def test_price_import_revisions_and_provider(
    api: TestClient, book: Book, session_factory: sessionmaker[Session]
) -> None:
    v1 = (
        HEADER + f"2097-03-27,ISIN:{book.isin},USD,58.5,58.1,SYNTHETIC-EOD\n"
        f"2097-03-30,IBKR_CONID:{book.conid},USD,60,,SYNTHETIC-EOD\n"
    )
    first = _import_prices(api, v1)
    assert (first["status"], first["inserted"], first["revised"], first["unchanged"]) == (
        "imported",
        2,
        0,
        0,
    )
    again = _import_prices(api, v1)
    assert (again["inserted"], again["revised"], again["unchanged"]) == (0, 0, 2)
    revised = _import_prices(api, v1.replace(",60,", ",61,"))
    assert (revised["inserted"], revised["revised"], revised["unchanged"]) == (0, 1, 1)
    # The same instrument named by two identifiers collapses.
    dup = _import_prices(
        api,
        HEADER + f"2097-03-31,ISIN:{book.isin},USD,62,,S2\n"
        f"2097-03-31,IBKR_CONID:{book.conid},USD,62,,S2\n",
    )
    assert (dup["inserted"], dup["duplicates_collapsed"]) == (1, 1)

    with session_factory() as s:
        provider = DbPriceProvider(s)
        assert isinstance(provider, PriceProvider)
        obs = provider.get_prices(book.instrument, DateRange(date(2097, 3, 1), date(2097, 3, 31)))
    assert [(o.price_date, o.close, o.revision, o.adjusted_close) for o in obs] == [
        (date(2097, 3, 27), Decimal("58.500000000000"), 1, Decimal("58.100000000000")),
        (date(2097, 3, 30), Decimal("60.000000000000"), 1, None),
        (date(2097, 3, 30), Decimal("61.000000000000"), 2, None),
        (date(2097, 3, 31), Decimal("62.000000000000"), 1, None),
    ]


def test_price_import_rejects_unknown_instrument_and_wrong_currency(
    api: TestClient, book: Book, session_factory: sessionmaker[Session]
) -> None:
    body = (
        HEADER + f"2097-03-27,ISIN:{book.isin},USD,58.5,,S\n"
        "2097-03-27,IBKR_CONID:1,USD,10,,S\n"
        f"2097-03-27,IBKR_CONID:{book.conid},CRC,10,,S2\n"
        f"2097-03-28,ISIN:{book.isin},USD,0,,S\n"
    )
    result = _import_prices(api, body)
    assert result["status"] == "rejected"
    assert [(e["row"], e["code"]) for e in result["errors"]] == [
        (3, "unknown_instrument"),
        (4, "currency_mismatch"),
        (5, "rate_not_positive"),
    ]
    with session_factory() as s:
        stored = s.scalars(
            select(SecurityPrice).where(SecurityPrice.instrument_id == book.instrument)
        ).all()
    assert stored == []  # all-or-nothing


def test_price_import_rejects_bccr_layout(api: TestClient) -> None:
    resp = api.post(
        f"{V1}/market-data/import",
        data={"kind": "prices", "layout": "bccr", "source": "S"},
        files={"file": ("p.csv", HEADER.encode(), "text/csv")},
    )
    assert resp.status_code == 422 and resp.json()["code"] == "unsupported_layout"


# --------------------------------------------------------------------------- valuation


def test_holdings_value_quantities_and_cash_once_and_compare_snapshot(
    api: TestClient, book: Book, session_factory: sessionmaker[Session]
) -> None:
    _snapshot(session_factory, book, "10", price="60", mv="600", cash="600")
    _import_prices(api, HEADER + f"2097-03-30,ISIN:{book.isin},USD,60,55,SYNTHETIC-EOD\n")
    body = _holdings(api)
    assert body["status"] == "complete"
    assert (body["known_holdings"], body["known_cash"], body["total"]) == (
        "600.00000000",
        "600.00000000",
        "1200.00000000",
    )
    sec = next(i for i in body["items"] if i["kind"] == "security")
    assert sec["quantity"] == "10.000000000000"
    assert sec["quantity_source"] == "snapshot"
    assert (sec["price"], sec["price_date"], sec["price_source"]) == (
        "60.000000000000",
        "2097-03-30",
        "SYNTHETIC-EOD",
    )  # unadjusted close, not 55
    assert sec["quality"] == [] and sec["status"] == "valued"
    assert sec["quantity_check"]["status"] == "matched"
    assert sec["value_check"]["status"] == "matched"
    cash = [i for i in body["items"] if i["kind"] == "cash"]
    assert len(cash) == 1 and cash[0]["market_value"] == "600.00000000"
    assert cash[0]["value_check"]["status"] == "matched"
    assert len(body["input_manifest_hash"]) == 64


def test_snapshot_discrepancy_and_snapshot_price(
    api: TestClient, book: Book, session_factory: sessionmaker[Session]
) -> None:
    # Broker reports 12 units (ledger 10) with a newer mark than any imported price.
    _snapshot(session_factory, book, "12", price="61", mv="740")
    _import_prices(api, HEADER + f"2097-03-27,ISIN:{book.isin},USD,58,,SYNTHETIC-EOD\n")
    sec = next(i for i in _holdings(api)["items"] if i["kind"] == "security")
    assert sec["quantity"] == "12.000000000000"
    assert (sec["price_source"], sec["price_id"], sec["price_date"]) == (
        "broker_snapshot",
        None,
        "2097-03-30",
    )
    assert sec["market_value"] == "732.00000000"
    assert "quantity_discrepancy" in sec["quality"]
    assert sec["value_check"]["status"] == "unverified"
    # With an imported close on the snapshot date the reported value is compared: 12 x 61 != 740.
    _import_prices(api, HEADER + f"2097-03-30,ISIN:{book.isin},USD,61,,SYNTHETIC-EOD\n")
    sec = next(i for i in _holdings(api)["items"] if i["kind"] == "security")
    assert sec["price_source"] == "SYNTHETIC-EOD"
    assert sec["value_check"]["status"] == "discrepancy"
    assert sec["value_check"]["difference"] == "8.00000000"
    assert "snapshot_value_discrepancy" in sec["quality"]


def test_stale_price_and_fx_coverage(
    api: TestClient, book: Book, session_factory: sessionmaker[Session], fx_source: str
) -> None:
    _import_prices(api, HEADER + f"2097-03-02,ISIN:{book.isin},USD,50,,SYNTHETIC-EOD\n")
    usd = _holdings(api)
    sec = next(i for i in usd["items"] if i["kind"] == "security")
    assert sec["status"] == "stale" and "price_stale" in sec["quality"]
    assert sec["price_age_days"] == 29
    assert "quantity_unverified" in sec["quality"]  # no broker snapshot
    assert usd["data_coverage"]["lines_stale"] == 1

    crc = _holdings(api, "CRC", date(2097, 1, 15))  # before any position: nothing to value
    assert crc["items"] == [] and crc["status"] == "complete"

    rate_id = _fx(session_factory, fx_source, date(2097, 3, 30), "500")
    crc = _holdings(api, "CRC")
    assert crc["status"] == "complete"
    assert crc["total"] == "550000.00000000"  # (10 x 50 + 600) x 500
    sec = next(i for i in crc["items"] if i["kind"] == "security")
    assert (sec["fx_rate_date"], sec["fx_observation_ids"]) == ("2097-03-30", [str(rate_id)])


def test_valuation_run_is_persisted(
    api: TestClient, book: Book, session_factory: sessionmaker[Session], fx_source: str
) -> None:
    _fx(session_factory, fx_source, date(2097, 3, 31), "500")
    created = api.post(
        f"{V1}/portfolio/valuations", json={"as_of": "2097-03-31", "currency": "CRC"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == "partial"  # no price imported
    run = api.get(f"{V1}/portfolio/valuations/{body['run_id']}").json()
    assert run["input_manifest_hash"] == body["input_manifest_hash"]
    assert run["coverage"]["missing_inputs"][0]["kind"] == "price"
    by_kind = {i["instrument_id"] is None: i for i in run["items"]}
    assert by_kind[False]["reporting_value"] is None
    assert by_kind[False]["quality_reason"] == "price_missing"
    assert by_kind[True]["reporting_value"] == "300000.00000000"
    assert by_kind[True]["rate_id"] is not None
    assert api.get(f"{V1}/portfolio/valuations/{uuid.uuid4()}").status_code == 404

    with session_factory() as s:
        persisted = create_valuation_run(s, book.ws, AS_OF, "CRC")
        s.commit()
        assert persisted.run.status == "partial"
        count = len(
            s.scalars(select(ValuationItem).where(ValuationItem.run_id == persisted.run.id)).all()
        )
        assert count == 2
        assert (
            s.get_one(ValuationRun, persisted.run.id).input_manifest_hash
            == body["input_manifest_hash"]
        )


def test_net_worth_counts_market_value_and_broker_cash_once(
    api: TestClient, book: Book, session_factory: sessionmaker[Session]
) -> None:
    _snapshot(session_factory, book, "10", price="60", mv="600", cash="600")
    _import_prices(api, HEADER + f"2097-03-30,ISIN:{book.isin},USD,60,,SYNTHETIC-EOD\n")
    with transaction(session_factory) as s:
        card = _account(
            s, book.ws, "Synthetic card", AccountType.LIABILITY, AccountSubtype.CREDIT_CARD, "USD"
        )
        post_opening_balance(
            s, book.ws, s.get_one(Account, card), balance=Decimal("150"), effective_date=D
        )
        # A reversed trade nets out of both cash and quantity.
        wrong = post_entry(
            s,
            book.ws,
            DraftEntry(
                effective_date=D,
                type=EntryType.TRADE,
                postings=(
                    DraftPosting(
                        book.security,
                        Decimal("40"),
                        "USD",
                        instrument_id=book.instrument,
                        quantity=Decimal("1"),
                    ),
                    DraftPosting(book.broker_cash, Decimal("-40"), "USD"),
                ),
            ),
        )
        reverse_entry(s, book.ws, wrong.entry.id, reason_code="duplicate", effective_date=D)
    with session_factory() as s:
        nw = compute_net_worth(s, book.ws, AS_OF, "USD")
    # checking 1000 + broker cash 600 + holdings 10 x 60 - card 150. Carrying cost (400) is
    # excluded; broker cash is not counted again as a ledger balance.
    assert nw.complete
    assert nw.total == Decimal("2050")
    assert {i.account_id for i in nw.items} == {book.checking, card}
    assert book.security in nw.brokerage.excluded_account_ids
    assert book.broker_cash in nw.brokerage.cash_account_ids
    assert nw.brokerage.valuation.known_holdings == Decimal("600")
    assert nw.brokerage.valuation.known_cash == Decimal("600")


def test_net_worth_is_partial_without_prices(
    book: Book, session_factory: sessionmaker[Session]
) -> None:
    with session_factory() as s:
        nw = compute_net_worth(s, book.ws, AS_OF, "USD")
    assert not nw.complete and nw.total is None
    assert nw.known_total == Decimal("1600")  # checking + broker cash; holdings unknown, not 0
    assert nw.coverage()["status"] == "partial"


def test_missing_fx_gives_partial_holdings(
    api: TestClient, new_workspace: Workspace, session_factory: sessionmaker[Session]
) -> None:
    # FX rates are global and carried forward, so this book lives in 1991, before any USD/CRC
    # observation any test stores: the USD -> CRC conversion is genuinely missing.
    old = make_book(session_factory, new_workspace.id, date(1991, 3, 2))
    _import_prices(api, HEADER + f"1991-03-29,ISIN:{old.isin},USD,50,,SYNTHETIC-EOD\n")
    crc = _holdings(api, "CRC", date(1991, 3, 31))
    assert crc["status"] == "partial" and crc["total"] is None
    assert crc["known_total"] == "0"
    assert all(i["market_value"] is None for i in crc["items"])
    assert all(i["quality_reason"] == "fx_missing" for i in crc["items"])
    sec = next(i for i in crc["items"] if i["kind"] == "security")
    assert sec["native_value"] == "500.00000000"  # known in USD, never 0 in CRC
    assert {"kind": "fx", "pair": "USD/CRC", "as_of": "1991-03-31"} in crc["missing_inputs"]
    usd = _holdings(api, "USD", date(1991, 3, 31))
    assert usd["status"] == "complete" and usd["total"] == "1100.00000000"
