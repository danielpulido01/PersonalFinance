"""Which reference rate every report and ledger check uses (issue #55). SYNTHETIC data only.

One small USD book: on ``DAY`` 100 USD move from the bank to the broker and 10 USD of salary
arrive. The reports are read in ``XTS`` (the ISO 4217 code reserved for testing), so the only
rates that exist are the ones a test adds. Everything runs in one transaction that is rolled
back: rates are global rows, and no other test may see these.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.models import Currency, Instrument
from app.core.workspaces import create_workspace
from app.finance.cashflow import CashFlowReport, cash_flow_report
from app.finance.networth import NetWorthReport, net_worth_report
from app.finance.repository import load_snapshot
from app.ingestion.reconciliation import _anchor_rate
from app.ledger.accounts import create_account
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType, EntryType
from app.ledger.service import post_entry
from app.ledger.transfer_proposals import reference_usd_crc_rate
from app.market_data.models import FxRate, PriceKind
from app.portfolio.analytics.service import (
    compute_portfolio_performance,
    gather_performance_inputs,
)
from app.portfolio.models import BrokerEvent
from app.portfolio.valuation_service import compute_valuation, compute_valuations
from app.sources.models import SourceEvent

pytestmark = pytest.mark.integration

DAY = date(2001, 6, 1)
#: The performance period: its rates are loaded from 30 days before START, so from DAY - 31.
START, END = DAY - timedelta(days=1), DAY + timedelta(days=10)
REF, MID, BUY, SELL = PriceKind.REFERENCE, PriceKind.MID, PriceKind.BUY, PriceKind.SELL
ACTUAL = PriceKind.ACTUAL
Outcome = tuple[Decimal | None, str | None]


@pytest.fixture
def s(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as session:
        session.add(Currency(code="XTS", minor_units=2, name="Synthetic test currency"))
        session.flush()
        yield session
        session.rollback()


def _rate(
    s: Session,
    offset: int,
    kind: PriceKind,
    rate: str,
    *,
    pair: tuple[str, str] = ("USD", "XTS"),
    source: str = "SYNTHETIC-A",
    revision: int = 1,
) -> uuid.UUID:
    row = FxRate(
        base_currency=pair[0],
        quote_currency=pair[1],
        rate_date=DAY + timedelta(days=offset),
        price_kind=kind,
        rate=Decimal(rate),
        source=source,
        revision=revision,
    )
    s.add(row)
    s.flush()
    return row.id


@dataclass(frozen=True)
class Book:
    ws: uuid.UUID
    bank: uuid.UUID
    broker: uuid.UUID
    salary: uuid.UUID


@pytest.fixture
def book(s: Session) -> Book:
    ws = create_workspace(s, name="Synthetic test workspace").id

    def account(label: str, kind: AccountType, sub: AccountSubtype, ccy: str | None) -> uuid.UUID:
        return create_account(
            s, ws, label=label, type=kind, subtype=sub, currency=ccy, actor="test"
        ).id

    # Not a cash subtype: those need an opening balance before net worth converts them.
    bank = account("Synthetic bank", AccountType.ASSET, AccountSubtype.OTHER, "USD")
    broker = account("Synthetic broker", AccountType.ASSET, AccountSubtype.BROKER_CASH, "USD")
    salary = account("Synthetic salary", AccountType.INCOME, AccountSubtype.SALARY, None)
    for debit, credit, amount, kind in (
        (broker, bank, 100, EntryType.TRANSFER),
        (bank, salary, 10, EntryType.INCOME),
    ):
        value = Decimal(amount)
        legs = (DraftPosting(debit, value, "USD"), DraftPosting(credit, -value, "USD"))
        post_entry(s, ws, DraftEntry(DAY, legs, type=kind))
    return Book(ws, bank, broker, salary)


def _cash_flow(s: Session, book: Book, currency: str = "XTS", end: date = END) -> CashFlowReport:
    snapshot = load_snapshot(
        s, book.ws, book_currency="USD", start=START, end=end, report_currency=currency
    )
    return cash_flow_report(snapshot, start=START, end=end, report_currency=currency)


def _net_worth(s: Session, book: Book) -> NetWorthReport:
    snapshot = load_snapshot(s, book.ws, book_currency="USD", end=DAY, report_currency="XTS")
    return net_worth_report(snapshot, as_of=DAY, report_currency="XTS")


def _outcomes(s: Session, book: Book) -> dict[str, Outcome]:
    """Every reader's value of its USD amount in XTS, and why it is stale or missing."""
    report = _cash_flow(s, book)
    (salary,) = [i for i in report.items if i.account_id == book.salary]
    (line,) = compute_valuation(s, book.ws, DAY, "XTS").lines
    (bank,) = [i for i in _net_worth(s, book).items if i.account_id == book.bank]
    (flow,) = compute_portfolio_performance(s, book.ws, START, END, "XTS").flows
    return {
        "cash flow (10)": (salary.reporting_amount, salary.reason),
        "valuation (100)": (line.reporting_value, line.quality_reason),
        "net worth (-90)": (bank.reporting_value, bank.reason),
        "portfolio flow (100)": (flow.amount, "stale" if flow.fx_stale else flow.reason),
    }


def _all(rate: str, reason: str | None = None) -> dict[str, Outcome]:
    value, fx_stale = Decimal(rate), "fx_stale" if reason else None
    return {
        "cash flow (10)": (10 * value, reason),
        "valuation (100)": (100 * value, fx_stale),
        "net worth (-90)": (-90 * value, reason),
        "portfolio flow (100)": (100 * value, reason),
    }


MISSING: dict[str, Outcome] = {
    "cash flow (10)": (None, "no_observation"),
    "valuation (100)": (None, "fx_missing"),
    "net worth (-90)": (None, "no_observation"),
    "portfolio flow (100)": (None, "fx_missing"),
}
FLOW_MISSING: dict[str, Outcome] = {"portfolio flow (100)": (None, "fx_missing")}

Rates = list[tuple[int, PriceKind, str]]


@pytest.mark.parametrize(
    ("rates", "expected"),
    [
        pytest.param([(0, REF, "500"), (1, REF, "900")], _all("500"), id="event-day"),
        pytest.param([(-5, REF, "500")], _all("500"), id="five-days-old-is-fresh"),
        pytest.param([(-6, REF, "500")], _all("500", "stale"), id="six-days-old-is-stale"),
        pytest.param([(0, MID, "400"), (0, REF, "500")], _all("500"), id="reference-before-mid"),
        pytest.param([(0, MID, "400"), (-1, REF, "500")], _all("400"), id="newest-day-first"),
        pytest.param([(0, BUY, "490"), (0, SELL, "510")], _all("500"), id="midpoint"),
        pytest.param([(0, BUY, "490"), (-1, REF, "500")], _all("500"), id="lone-buy-is-skipped"),
        pytest.param([(0, ACTUAL, "500")], MISSING, id="executed-rate-is-no-reference"),
        # The load windows. Performance reads 30 days before its period, the others the latest
        # rate however old, so a sparse series is "missing" for one and "stale" for the others.
        pytest.param([(-31, REF, "500")], _all("500", "stale"), id="first-day-of-the-window"),
        pytest.param(
            [(-32, REF, "500")], _all("500", "stale") | FLOW_MISSING, id="before-the-window"
        ),
        # A valuation reads 31 days before the newest row, whether or not that row is usable.
        # The finance reports (cash flow, net worth) read all history up to their end, which is
        # after the later rate below for cash flow and before it for net worth.
        pytest.param(
            [(0, BUY, "490"), (-40, REF, "500")],
            MISSING
            | {
                "cash flow (10)": (Decimal(5000), "stale"),
                "net worth (-90)": (Decimal(-45000), "stale"),
            },
            id="lone-buy-hides-an-old-reference",
        ),
        pytest.param(
            [(1, REF, "500")],
            MISSING | {"cash flow (10)": (None, "only_future_observations")},
            id="only-a-later-rate",
        ),
    ],
)
def test_reference_rate_of_every_reader(
    s: Session, book: Book, rates: Rates, expected: dict[str, Outcome]
) -> None:
    for offset, kind, rate in rates:
        _rate(s, offset, kind, rate)
    assert _outcomes(s, book) == expected


def test_no_rate_at_all(s: Session, book: Book) -> None:
    assert _outcomes(s, book) == MISSING


@pytest.mark.parametrize(
    ("rates", "as_of_reason", "worth_reason", "event_reason"),
    [
        pytest.param([], *["no_observation"] * 3, id="none"),
        pytest.param(
            [(1, REF, "500")],
            "only_future_observations",
            "no_observation",  # net worth loads no rate after its date
            "only_future_observations",
            id="later",
        ),
        pytest.param([(0, BUY, "490")], *["no_usable_observation"] * 3, id="lone-buy"),
        # Too old for the performance window: nothing was loaded.
        pytest.param([(-32, REF, "500")], None, "stale", "no_observation", id="before-the-window"),
    ],
)
def test_every_reader_says_why_a_rate_is_missing(
    s: Session,
    book: Book,
    rates: Rates,
    as_of_reason: str | None,
    worth_reason: str,
    event_reason: str,
) -> None:
    _trade(s, book, 0, "buy", 2, -20)
    for offset, kind, rate in rates:
        _rate(s, offset, kind, rate)
    found = compute_valuation(s, book.ws, DAY, "XTS").missing_inputs
    assert [m.model_dump() for m in found] == (
        [{"kind": "fx_rate", "currency_pair": "USD/XTS", "date": DAY, "reason": as_of_reason}]
        if as_of_reason
        else []
    )
    (worth,) = [
        m
        for m in _net_worth(s, book).missing_inputs
        if m.account_id == book.bank and m.kind == "fx_rate"
    ]
    assert (worth.currency_pair, worth.reason) == ("USD/XTS", worth_reason)
    missing = compute_portfolio_performance(s, book.ws, START, END, "XTS").missing_inputs
    (flow,) = [m for m in missing if m.kind == "external_flow"]
    assert (flow.reason, flow.fx_reason) == ("fx_missing", event_reason)
    (trade,) = [m for m in missing if m.kind == "trade_fx"]
    assert trade.model_dump() == {
        "kind": "trade_fx",
        "pair": "USD/XTS",
        "date": DAY,
        "reason": event_reason,
    }


def test_latest_revision_and_inverse_quotes(s: Session, book: Book) -> None:
    _rate(s, 0, REF, "0.001", pair=("XTS", "USD"))
    _rate(s, 0, REF, "0.002", pair=("XTS", "USD"), revision=2)
    assert _outcomes(s, book) == _all("500")


def test_cash_flow_in_the_book_currency_uses_the_stored_book_amount(s: Session, book: Book) -> None:
    executed = _rate(s, 0, ACTUAL, "400")
    _rate(s, 0, REF, "500")
    wallet = create_account(
        s,
        book.ws,
        label="Synthetic XTS wallet",
        type=AccountType.ASSET,
        subtype=AccountSubtype.CASH,
        currency="XTS",
        actor="test",
    ).id
    value = Decimal(2000)
    legs = (
        DraftPosting(wallet, value, "XTS", fx_rate_id=executed),
        DraftPosting(book.salary, -value, "XTS", fx_rate_id=executed),
    )
    post_entry(s, book.ws, DraftEntry(DAY, legs, type=EntryType.INCOME))

    def salary(currency: str) -> dict[str, Decimal | None]:
        items = _cash_flow(s, book, currency).items
        return {i.currency: i.reporting_amount for i in items if i.account_id == book.salary}

    assert salary("USD") == {"USD": 10, "XTS": 5}  # 2000 / 400 as booked, not 2000 / 500
    assert salary("XTS") == {"USD": 5000, "XTS": 2000}


def _trade(s: Session, book: Book, offset: int, kind: str, quantity: int, amount: int) -> None:
    instrument = s.scalars(select(Instrument).where(Instrument.exchange == "SYNTH-FX")).first()
    if instrument is None:
        instrument = Instrument(
            symbol="SYNFX", exchange="SYNTH-FX", name="Synthetic", type="etf", quote_currency="USD"
        )
        s.add(instrument)
    day = DAY + timedelta(days=offset)
    source = SourceEvent(
        workspace_id=book.ws,
        account_id=book.broker,
        source_namespace="synthetic",
        row_fingerprint=uuid.uuid4().hex,
        booked_date=day,
        event_type="trade",
    )
    s.add(source)
    s.flush()
    event = BrokerEvent(
        workspace_id=book.ws,
        source_event_id=source.id,
        instrument_id=instrument.id,
        account_id=book.broker,
        kind=kind,
        trade_date=day,
        quantity=Decimal(quantity),
        trade_currency="USD",
        proceeds=Decimal(amount),
        fee=Decimal(1),
        fee_currency="USD",
    )
    s.add(event)
    s.flush()


def test_fifo_uses_the_rate_of_each_trade_date(s: Session, book: Book) -> None:
    """The window starts 30 days before the first trade when that is before the period."""
    _trade(s, book, -60, "buy", 2, -20)
    _trade(s, book, 0, "sell", 1, 15)
    _rate(s, -91, REF, "300")
    _rate(s, 0, REF, "500")
    (sale,) = compute_portfolio_performance(s, book.ws, START, END, "XTS").realized.disposals
    assert (sale.net_proceeds, sale.allocated_cost, sale.reason) == (7000, None, "trade_fx_missing")

    _rate(s, -90, REF, "400")
    (sale,) = compute_portfolio_performance(s, book.ws, START, END, "XTS").realized.disposals
    assert (sale.net_proceeds, sale.allocated_cost, sale.reason) == (7000, 4200, None)


def test_performance_inputs_list_the_rates_of_the_window(s: Session, book: Book) -> None:
    """These rates are part of the result's ``input_manifest_hash``."""
    _rate(s, -32, REF, "499")
    _rate(s, 0, ACTUAL, "505")
    _rate(s, 0, REF, "500")
    _rate(s, 11, REF, "511")
    used = {_rate(s, -31, REF, "498"), _rate(s, 0, REF, "501", revision=2)}
    used |= {_rate(s, 0, BUY, "490"), _rate(s, 10, REF, "0.002", pair=("XTS", "USD"))}
    assert {o.id for o in gather_performance_inputs(s, book.ws, START, END, "XTS").fx} == used


# --------------------------------------------------------------------------- ledger selections


def _anchor(s: Session, preferred: uuid.UUID | None = None) -> uuid.UUID | None:
    return _anchor_rate(s, preferred, "XTS", "USD", DAY)


def test_anchor_rate_is_one_stored_rate_on_or_before_the_day(s: Session) -> None:
    assert _anchor(s) is None
    _rate(s, 1, REF, "500")
    _rate(s, 0, BUY, "490")
    _rate(s, 0, SELL, "510")
    _rate(s, 0, ACTUAL, "505")
    assert _anchor(s) is None  # later, one-sided and executed rates never book an anchor
    old = _rate(s, -400, REF, "300")
    assert _anchor(s) == old  # however old
    mid = _rate(s, -2, MID, "480")
    assert _anchor(s) == mid  # the newest day wins over the kind
    revised = _rate(s, -2, MID, "481", revision=2)
    assert _anchor(s) == revised
    direct = _rate(s, -2, MID, "0.002", pair=("XTS", "USD"))
    assert _anchor(s) == direct  # quoted from the account's currency first
    approval = _rate(s, -9, ACTUAL, "470")
    assert _anchor(s, approval) == approval
    assert _anchor(s, _rate(s, 2, REF, "499")) == direct  # an approval rate dated later is not


def test_transfer_reference_rate_looks_back_seven_days(s: Session) -> None:
    pair = ("USD", "CRC")
    _rate(s, 1, REF, "599", pair=pair)
    _rate(s, 0, BUY, "490", pair=pair)
    _rate(s, 0, SELL, "510", pair=pair)
    _rate(s, 0, ACTUAL, "505", pair=pair)
    _rate(s, -8, REF, "508", pair=pair)
    assert reference_usd_crc_rate(s, DAY) is None
    _rate(s, -7, REF, "507", pair=pair)
    assert reference_usd_crc_rate(s, DAY) == 507
    _rate(s, -6, MID, "506", pair=pair)
    _rate(s, -6, MID, "506.5", pair=pair, revision=2)
    assert reference_usd_crc_rate(s, DAY) == Decimal("506.5")
    _rate(s, -5, REF, "0.002", pair=("CRC", "USD"))
    assert reference_usd_crc_rate(s, DAY) == 500


@pytest.mark.parametrize("foreign", ["XTS", "CRC"])
def test_ledger_prefers_a_reference_rate_to_a_mid_of_the_same_day(s: Session, foreign: str) -> None:
    """ADR 007. A higher mid revision, or a mid quoted the other way round, does not win."""
    reference = _rate(s, 0, REF, "500", pair=("USD", foreign))
    _rate(s, 0, MID, "490", pair=("USD", foreign))
    _rate(s, 0, MID, "480", pair=("USD", foreign), revision=2)
    _rate(s, 0, MID, "0.0025", pair=(foreign, "USD"))
    if foreign == "XTS":
        assert _anchor(s) == reference
    else:
        assert reference_usd_crc_rate(s, DAY) == 500


def test_ledger_and_reports_agree_on_the_rate_of_a_day(s: Session, book: Book) -> None:
    _rate(s, 0, MID, "490", revision=2)
    _rate(s, 0, REF, "500")
    anchor = s.get_one(FxRate, _anchor(s))
    assert _outcomes(s, book) == _all(str(anchor.rate))


Quote = tuple[PriceKind, str, tuple[str, str], str, int]  # kind, rate, pair, source, revision
DIRECT, INVERSE = ("USD", "XTS"), ("XTS", "USD")


@pytest.mark.parametrize(
    ("winner", "others"),
    [
        pytest.param(
            (REF, "500", DIRECT, "SYNTHETIC-B", 1),
            [(MID, "490", DIRECT, "SYNTHETIC-A", 1)],
            id="reference-of-a-later-source",
        ),
        pytest.param(
            (REF, "0.002", INVERSE, "SYNTHETIC-B", 1),
            [(MID, "490", DIRECT, "SYNTHETIC-A", 1), (MID, "0.0025", INVERSE, "SYNTHETIC-A", 1)],
            id="reference-quoted-the-other-way-round",
        ),
        pytest.param(
            (MID, "500", DIRECT, "SYNTHETIC-B", 1),
            [(BUY, "480", DIRECT, "SYNTHETIC-A", 1), (SELL, "482", DIRECT, "SYNTHETIC-A", 1)],
            id="mid-before-the-midpoint-of-another-source",
        ),
        # Revisions only order the rates of one source.
        pytest.param(
            (REF, "500", DIRECT, "SYNTHETIC-B", 1),
            [(REF, "490", DIRECT, "SYNTHETIC-a", 1), (REF, "480", DIRECT, "SYNTHETIC-C", 2)],
            id="source-name-before-revision",
        ),
    ],
)
def test_every_path_picks_the_same_rate_of_two_sources(
    s: Session, book: Book, winner: Quote, others: list[Quote]
) -> None:
    """Issue #95: single and bulk reads, reports and ledger follow one order."""

    def add(offset: int, quote: Quote) -> uuid.UUID:
        kind, rate, pair, source, revision = quote
        return _rate(s, offset, kind, rate, pair=pair, source=source, revision=revision)

    for quote in others:
        add(0, quote)
    expected = add(0, winner)
    _rate(s, -1, REF, "300")  # an older day never wins
    _rate(s, 0, ACTUAL, "470")
    _trade(s, book, 0, "buy", 2, -20)
    _trade(s, book, 1, "sell", 1, 15)  # a day later: the order within one day is not fixed here

    assert _anchor(s) == expected
    assert _outcomes(s, book) == _all("500")
    (sale,) = compute_portfolio_performance(s, book.ws, START, END, "XTS").realized.disposals
    assert (sale.net_proceeds, sale.allocated_cost) == (7000, 5250)
    bulk = compute_valuations(s, book.ws, [START, DAY, END], "XTS")
    for day in (DAY, END):
        (line,) = bulk[day].lines
        assert line.fx is not None and line.fx.observation_ids == (expected,)
        assert bulk[day] == compute_valuation(s, book.ws, day, "XTS")
