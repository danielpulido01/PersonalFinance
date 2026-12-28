"""``GET /portfolio/performance`` end to end on PostgreSQL (WI-17). SYNTHETIC data only.

Market data is global: each test registers its own instrument, FX rows use a unique source and
2098 dates (no other test uses that year) and are deleted afterwards.

Golden ledger (USD, hand-computed; the arithmetic is in the comments):

    2098-01-02  deposit 1005 bank -> broker cash                         (before the period)
    2098-01-05  buy 10 SYN for 1000 + 5 commission (lot cost 1005)       cash 0
    2098-01-31  START  price 100: V = 10 x 100 + 0                       = 1000
    2098-02-10  deposit +500; price 110: V = 1100 + 500                  = 1600 (pre-flow 1100)
    2098-02-15  dividend 20 (internal)                                   cash 520
    2098-02-20  sell 5 for 600 - 6 commission (net 594)                  cash 1114
                withdrawal -200; price 120: V = 600 + 914                = 1514 (pre-flow 1714)
    2098-02-28  END    price 130: V = 650 + 914                          = 1564

    net external flows = 500 - 200 = 300; gain = 1564 - 1000 - 300 = 264
    TWR = (1100/1000) x (1714/1600) x (1564/1514) - 1 = 1.1 x 1.07125 x 1.03302509907... - 1
        = 1842.9785 / 1514 - 1 = 0.2172909511
    Modified Dietz (28 days, weights 18/28 and 8/28):
        264 / (1000 + (500 x 18 - 200 x 8) / 28) = 264 x 28 / 35400 = 0.2088135593
    FIFO: sell 5 of lot (10 for 1005) -> cost 502.50; realized 594 - 502.50 = 91.50
          remaining 5 units, basis 502.50, MV 650 -> unrealized 147.50
    Allocation at end: SYN 650 / 1564 = 0.4156010230, cash 914 / 1564 = 0.5843989770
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
from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import transaction
from app.core.models import Instrument, Workspace
from app.ingestion.models import SourceEvent
from app.ledger.accounts import create_account
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType, EntryType
from app.ledger.models import Account
from app.ledger.opening_balances import post_opening_balance
from app.ledger.service import post_entry
from app.market_data.models import FxRate, PriceKind, SecurityPrice
from app.portfolio.models import BrokerEvent
from tests.support.golden import assert_body

pytestmark = pytest.mark.integration
V1 = "/api/v1"
D = date
START, END = D(2098, 1, 31), D(2098, 2, 28)
ALIAS = "ibkr-synthetic"


@dataclass(frozen=True)
class Book:
    ws: uuid.UUID
    checking: uuid.UUID
    cash: uuid.UUID
    security: uuid.UUID
    fees: uuid.UUID
    income: uuid.UUID
    realized: uuid.UUID
    instrument: uuid.UUID


@pytest.fixture
def fx_source(session_factory: sessionmaker[Session]) -> Iterator[str]:
    name = f"SYNTHETIC-{uuid.uuid4().hex[:12]}"
    yield name
    with session_factory() as s, s.begin():
        s.execute(delete(FxRate).where(FxRate.source == name))


def _account(
    s: Session,
    ws: uuid.UUID,
    label: str,
    type_: AccountType,
    sub: AccountSubtype,
    ccy: str | None,
    alias: str | None = None,
) -> uuid.UUID:
    return create_account(
        s,
        ws,
        label=label,
        type=type_,
        subtype=sub,
        currency=ccy,
        institution_alias=alias,
        actor="test",
    ).id


def make_book(factory: sessionmaker[Session], ws: uuid.UUID) -> Book:
    with transaction(factory) as s:
        inst = Instrument(
            symbol=f"SYN{uuid.uuid4().hex[:6].upper()}",
            exchange="SYNTH",
            name="Synthetic ETF",
            type="etf",
            quote_currency="USD",
        )
        s.add(inst)
        s.flush()
        a, t, u = AccountType, AccountSubtype, "USD"
        book = Book(
            ws=ws,
            checking=_account(s, ws, "Synthetic checking", a.ASSET, t.CHECKING, u),
            cash=_account(s, ws, "Synthetic broker cash", a.ASSET, t.BROKER_CASH, u, ALIAS),
            security=_account(
                s, ws, "Synthetic broker securities", a.ASSET, t.BROKER_SECURITY, u, ALIAS
            ),
            fees=_account(s, ws, "Synthetic brokerage fees", a.EXPENSE, t.FEES, None),
            income=_account(s, ws, "Synthetic dividends", a.INCOME, t.INVESTMENT_INCOME, None),
            realized=_account(s, ws, "Synthetic realized", a.INCOME, t.REALIZED_GAIN_LOSS, None),
            instrument=inst.id,
        )
        post_opening_balance(
            s,
            ws,
            s.get_one(Account, book.checking),
            balance=Decimal(5000),
            effective_date=D(2098, 1, 1),
        )
    return book


def _post(
    factory: sessionmaker[Session], b: Book, day: date, type_: EntryType, *legs: DraftPosting
) -> None:
    with transaction(factory) as s:
        post_entry(s, b.ws, DraftEntry(effective_date=day, type=type_, postings=legs))


def _transfer(factory: sessionmaker[Session], b: Book, day: date, amount: str) -> None:
    a = Decimal(amount)
    _post(
        factory,
        b,
        day,
        EntryType.TRANSFER,
        DraftPosting(b.cash, a, "USD"),
        DraftPosting(b.checking, -a, "USD"),
    )


def _broker_event(
    factory: sessionmaker[Session],
    b: Book,
    day: date,
    kind: str,
    qty: str | None,
    proceeds: str | None,
    fee: str | None,
) -> None:
    with transaction(factory) as s:
        src = SourceEvent(
            workspace_id=b.ws,
            account_id=b.cash,
            source_namespace="synthetic",
            row_fingerprint=secrets.token_hex(32),
            booked_date=day,
            event_type="trade",
            canonical_payload={"synthetic": True},
        )
        s.add(src)
        s.flush()
        s.add(
            BrokerEvent(
                workspace_id=b.ws,
                source_event_id=src.id,
                instrument_id=b.instrument,
                account_id=b.cash,
                kind=kind,
                trade_date=day,
                quantity=Decimal(qty) if qty is not None else None,
                trade_currency="USD",
                proceeds=Decimal(proceeds) if proceeds is not None else None,
                fee=Decimal(fee) if fee else None,
                fee_currency="USD" if fee else None,
            )
        )


def _prices(factory: sessionmaker[Session], b: Book, closes: dict[date, str]) -> None:
    with transaction(factory) as s:
        for day, close in closes.items():
            s.add(
                SecurityPrice(
                    instrument_id=b.instrument,
                    price_date=day,
                    currency="USD",
                    close=Decimal(close),
                    source="SYNTHETIC-EOD",
                )
            )


def _performance(api: TestClient, currency: str = "USD", **params: str) -> dict[str, Any]:
    resp = api.get(
        f"{V1}/portfolio/performance",
        params={"start": START.isoformat(), "end": END.isoformat(), "currency": currency, **params},
    )
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


@pytest.fixture
def golden(session_factory: sessionmaker[Session], new_workspace: Workspace) -> Book:
    f = session_factory
    b = make_book(f, new_workspace.id)
    _transfer(f, b, D(2098, 1, 2), "1005")
    # Buy: security at cost 1000 (ledger), commission expensed (MVP ledger policy).
    _post(
        f,
        b,
        D(2098, 1, 5),
        EntryType.TRADE,
        DraftPosting(
            b.security, Decimal(1000), "USD", instrument_id=b.instrument, quantity=Decimal(10)
        ),
        DraftPosting(b.cash, Decimal(-1000), "USD"),
        DraftPosting(b.fees, Decimal(5), "USD"),
        DraftPosting(b.cash, Decimal(-5), "USD"),
    )
    _broker_event(f, b, D(2098, 1, 5), "buy", "10", "-1000", "5")
    _transfer(f, b, D(2098, 2, 10), "500")
    _post(
        f,
        b,
        D(2098, 2, 15),
        EntryType.INCOME,
        DraftPosting(b.cash, Decimal(20), "USD"),
        DraftPosting(b.income, Decimal(-20), "USD"),
    )
    # Sell 5: ledger carrying value 500 (half of 1000), realized 100 on the ledger; fee 6.
    _post(
        f,
        b,
        D(2098, 2, 20),
        EntryType.TRADE,
        DraftPosting(b.cash, Decimal(600), "USD"),
        DraftPosting(
            b.security, Decimal(-500), "USD", instrument_id=b.instrument, quantity=Decimal(-5)
        ),
        DraftPosting(b.realized, Decimal(-100), "USD"),
        DraftPosting(b.fees, Decimal(6), "USD"),
        DraftPosting(b.cash, Decimal(-6), "USD"),
    )
    _broker_event(f, b, D(2098, 2, 20), "sell", "-5", "600", "6")
    _transfer(f, b, D(2098, 2, 20), "-200")
    _prices(
        f,
        b,
        {START: "100", D(2098, 2, 10): "110", D(2098, 2, 20): "120", END: "130"},
    )
    return b


def test_golden_performance_usd(api: TestClient, golden: Book) -> None:
    body = _performance(api)
    assert_body("portfolio_performance", body, random=[body["allocation"]["items"][0]["symbol"]])
    assert body["status"] == "complete"
    assert body["calculation_version"] == "portfolio-analytics-v2"
    assert body["start_value"]["value"] == "1000.00000000"
    assert body["end_value"]["value"] == "1564.00000000"
    flows = body["flows"]
    assert (flows["net_external_flows"], flows["contributions"], flows["withdrawals"]) == (
        "300.00000000",
        "500.00000000",
        "-200.00000000",
    )
    assert [i["direction"] for i in flows["items"]] == ["contribution", "withdrawal"]
    assert body["absolute_gain"] == {
        "status": "available",
        "value": "264.00000000",
        "method": "end_minus_start_minus_net_external_flows",
        "reason": None,
    }
    assert body["twr"]["status"] == "available"
    assert body["twr"]["value"] == "0.2172909511"
    assert [p["period_return"] for p in body["twr"]["subperiods"]] == [
        "0.1000000000",
        "0.0712500000",
        "0.0330250991",
    ]
    # 1.1 - 1, 1.1 x 1.07125 - 1 and the TWR itself.
    assert [p["cumulative_return"] for p in body["twr"]["subperiods"]] == [
        "0.1000000000",
        "0.1783750000",
        "0.2172909511",
    ]
    md = body["modified_dietz"]
    assert md["value"] == "0.2088135593" and md["is_approximation"] is True
    assert md["disclosure"].startswith("Approximation")
    realized = body["pnl"]["realized"]
    assert realized["value"] == "91.50000000" and realized["disposals_known"] == 1
    unrealized = body["pnl"]["unrealized"]
    assert unrealized["value"] == "147.50000000"
    assert unrealized["items"][0]["basis"] == "502.50000000"
    alloc = body["allocation"]
    assert alloc["denominator"] == "1564.00000000" and alloc["coverage"] == "complete"
    weights = {i["kind"]: i["weight"] for i in alloc["items"]}
    assert weights == {"security": "0.4156010230", "cash": "0.5843989770"}
    assert {d["metric"] for d in body["denominators"]} == {"allocation", "twr", "modified_dietz"}
    assert len(body["input_manifest_hash"]) == 64
    assert body["data_coverage"]["external_flows"] == 2


def test_golden_performance_crc_constant_rate(
    api: TestClient, golden: Book, session_factory: sessionmaker[Session], fx_source: str
) -> None:
    # 500 CRC per USD on every date used: every money figure is x500, returns unchanged.
    with transaction(session_factory) as s:
        for day in (D(2098, 1, 5), START, D(2098, 2, 10), D(2098, 2, 20), END):
            s.add(
                FxRate(
                    base_currency="USD",
                    quote_currency="CRC",
                    rate_date=day,
                    price_kind=PriceKind.REFERENCE,
                    rate=Decimal(500),
                    source=fx_source,
                )
            )
    body = _performance(api, "CRC")
    assert body["report_currency"] == "CRC"
    assert body["absolute_gain"]["value"] == "132000.00000000"  # 264 x 500
    assert body["twr"]["value"] == "0.2172909511"
    assert body["pnl"]["realized"]["value"] == "45750.00000000"  # 91.50 x 500
    assert body["pnl"]["unrealized"]["value"] == "73750.00000000"  # 147.50 x 500


def test_missing_price_at_flow_date_makes_twr_na(
    api: TestClient, session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    # Same shape, but no price near the 2098-02-10 deposit (the start price is > 5 days old
    # by then and nothing else exists): no exact TWR; the gain is still available.
    f = session_factory
    b = make_book(f, new_workspace.id)
    _transfer(f, b, D(2098, 1, 2), "1000")
    _post(
        f,
        b,
        D(2098, 1, 5),
        EntryType.TRADE,
        DraftPosting(
            b.security, Decimal(1000), "USD", instrument_id=b.instrument, quantity=Decimal(10)
        ),
        DraftPosting(b.cash, Decimal(-1000), "USD"),
    )
    _broker_event(f, b, D(2098, 1, 5), "buy", "10", "-1000", None)
    _transfer(f, b, D(2098, 2, 10), "500")
    _prices(f, b, {START: "100", END: "130"})
    body = _performance(api)
    assert body["twr"]["status"] == "unavailable" and body["twr"]["value"] is None
    assert body["twr"]["reason"] == "valuation_missing_at_flow"
    assert body["twr"]["missing_dates"] == ["2098-02-10"]
    # gain = (1300 + 500) - 1000 - 500 = 300
    assert body["absolute_gain"]["value"] == "300.00000000"
    assert body["status"] == "partial"


def test_unknown_lot_sale_reports_na_not_a_number(
    api: TestClient, session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    # The broker sold 4 units that were never bought in the imported history (kept for
    # review, not posted): realized P&L is N/A, never computed from a guessed basis.
    f = session_factory
    b = make_book(f, new_workspace.id)
    _transfer(f, b, D(2098, 1, 2), "100")
    _broker_event(f, b, D(2098, 2, 3), "sell", "-4", "400", "1")
    body = _performance(api)
    realized = body["pnl"]["realized"]
    assert realized["status"] == "unavailable" and realized["value"] is None
    assert realized["reason"] == "opening_lot_not_in_history"
    assert realized["items"][0]["realized"] is None
    assert realized["items"][0]["net_proceeds"] == "399.00000000"


def test_corporate_action_after_last_trade_blocks_unrealized_pnl(
    api: TestClient, session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    # A synthetic 2:1 split is imported as an unsupported corporate action (kept for review,
    # not posted): the ledger still holds 10 units at the pre-split basis while the price
    # halves. FIFO must block the position instead of reporting a fake 50 % loss.
    f = session_factory
    b = make_book(f, new_workspace.id)
    _transfer(f, b, D(2098, 1, 2), "1000")
    _post(
        f,
        b,
        D(2098, 1, 5),
        EntryType.TRADE,
        DraftPosting(
            b.security, Decimal(1000), "USD", instrument_id=b.instrument, quantity=Decimal(10)
        ),
        DraftPosting(b.cash, Decimal(-1000), "USD"),
    )
    _broker_event(f, b, D(2098, 1, 5), "buy", "10", "-1000", None)
    _broker_event(f, b, D(2098, 2, 10), "corporate_action", None, None, None)
    _prices(f, b, {START: "100", END: "50"})
    body = _performance(api)
    unrealized = body["pnl"]["unrealized"]
    assert unrealized["status"] == "unavailable" and unrealized["value"] is None
    assert unrealized["reason"] == "unsupported_corporate_action"
    (item,) = unrealized["items"]
    assert item["unrealized"] is None and item["basis"] is None
    assert body["status"] == "partial"


def test_rejects_bad_period_and_currency(api: TestClient) -> None:
    bad = api.get(
        f"{V1}/portfolio/performance",
        params={"start": END.isoformat(), "end": START.isoformat(), "currency": "USD"},
    )
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_period"
    eur = api.get(
        f"{V1}/portfolio/performance",
        params={"start": START.isoformat(), "end": END.isoformat(), "currency": "EUR"},
    )
    assert eur.status_code == 422 and eur.json()["code"] == "unsupported_currency"
