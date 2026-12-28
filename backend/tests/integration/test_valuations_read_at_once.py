"""Valuing many days at once gives what valuing each day by itself gives (issue #107).

Random SYNTHETIC books are read with the application code and with the day-by-day reference in
``tests/support/per_day_valuation.py``. Every comparison is of the full ``repr``, so amounts,
their scale, flags, missing inputs and manifest hashes have to match.

Each book lives in one transaction that is rolled back: prices and rates are global rows.
"""

from __future__ import annotations

import itertools
import random
import secrets
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.core.models import Currency, Instrument
from app.core.workspaces import create_workspace
from app.ledger.accounts import create_account
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType, EntryStatus, EntryType
from app.ledger.models import BalanceSnapshot, JournalEntry, Posting
from app.ledger.service import post_entry, reverse_entry
from app.market_data.models import FxRate, PriceKind, SecurityPrice
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy
from app.portfolio.analytics.performance import PerformanceResult, compute_performance
from app.portfolio.analytics.service import MAX_FLOW_VALUATIONS, gather_performance_inputs
from app.portfolio.models import PositionSnapshot
from app.portfolio.valuation import ValuationInputs, ValuationResult, value_portfolio
from app.portfolio.valuation_service import gather_inputs, gather_inputs_by_day
from app.sources.models import SourceFile
from tests.support import per_day_valuation

pytestmark = pytest.mark.integration

START = date(2003, 3, 1)
LENGTH = 120
END = START + timedelta(days=LENGTH)
#: XTS and XXX are ISO 4217 codes that are not currencies. XXX never gets a rate.
CURRENCIES = ("USD", "CRC", "XTS")
STRICT = StalenessPolicy(price_days=0, fx_days=0)


@pytest.fixture
def s(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as session:
        for code in ("XTS", "XXX"):
            session.add(Currency(code=code, minor_units=2, name=f"Synthetic {code}"))
        session.flush()
        yield session
        session.rollback()


@dataclass
class Book:
    """A random book; ``rng`` is seeded, so a failure can be repeated.

    A ``clean`` one has a price and a rate for every day, so exact returns exist too.
    """

    s: Session
    rng: random.Random
    ws: uuid.UUID
    clean: bool
    banks: dict[str, uuid.UUID] = field(default_factory=dict)
    cash: dict[uuid.UUID, str] = field(default_factory=dict)
    securities: list[uuid.UUID] = field(default_factory=list)
    instruments: list[uuid.UUID] = field(default_factory=list)
    booking_rates: dict[str, uuid.UUID] = field(default_factory=dict)

    def day(self, first: int = -40, last: int = LENGTH + 10) -> date:
        return START + timedelta(days=self.rng.randint(first, last))

    def id(self) -> uuid.UUID:
        """Snapshots of one day and import time are ordered by id."""
        return uuid.UUID(int=self.rng.getrandbits(128))

    def number(self, low: int, high: int, places: int = 2) -> Decimal:
        return Decimal(self.rng.randint(low * 10**places, high * 10**places)).scaleb(-places)

    def post(self, day: date, kind: EntryType, *legs: DraftPosting) -> uuid.UUID:
        return post_entry(self.s, self.ws, DraftEntry(day, legs, type=kind)).entry.id

    def leg(self, account: uuid.UUID, amount: Decimal, currency: str) -> DraftPosting:
        return DraftPosting(account, amount, currency, fx_rate_id=self.booking_rates.get(currency))

    def deposit(self, day: date, amount: Decimal | None = None) -> uuid.UUID:
        """Bank to broker; a negative amount is a withdrawal."""
        account, currency = self.rng.choice(list(self.cash.items()))
        if amount is None:
            amount = self.number(10, 900) * self.rng.choice((1, 1, -1))
        return self.post(
            day,
            EntryType.TRANSFER,
            self.leg(account, amount, currency),
            self.leg(self.banks[currency], -amount, currency),
        )

    def trade(self, day: date) -> uuid.UUID:
        cash = self.rng.choice([a for a, c in self.cash.items() if c == "USD"])
        sign = self.rng.choice((1, 1, -1))
        cost = self.number(1, 500) * sign
        units = DraftPosting(
            self.rng.choice(self.securities),
            cost,
            "USD",
            instrument_id=self.rng.choice(self.instruments[:-1]),
            quantity=self.number(1, 20, 6) * sign,
        )
        return self.post(day, EntryType.TRADE, units, DraftPosting(cash, -cost, "USD"))

    def source_file(self) -> uuid.UUID:
        row = SourceFile(
            workspace_id=self.ws,
            source_type="ibkr_flex",
            content_sha256=secrets.token_hex(32),
            encrypted_blob_ref="synthetic",
            byte_size=1,
            # Few different times, so that some imports tie and the row id decides.
            imported_at=datetime(2003, 1, self.rng.randint(1, 3), tzinfo=UTC),
        )
        self.s.add(row)
        self.s.flush()
        return row.id


def _accounts(b: Book) -> None:
    def account(label: str, sub: AccountSubtype, currency: str) -> uuid.UUID:
        return create_account(
            b.s,
            b.ws,
            label=label,
            type=AccountType.ASSET,
            subtype=sub,
            currency=currency,
            actor="test",
        ).id

    for currency in CURRENCIES:
        b.banks[currency] = account(f"Synthetic bank {currency}", AccountSubtype.OTHER, currency)
        cash = account(f"Synthetic broker {currency}", AccountSubtype.BROKER_CASH, currency)
        b.cash[cash] = currency
        if currency != "USD":
            rate = FxRate(  # an executed rate: books the entries, never used for a report
                base_currency="USD",
                quote_currency=currency,
                rate_date=date(2000, 1, 1),
                price_kind=PriceKind.ACTUAL,
                rate=Decimal(2),
                source="SYNTHETIC-BOOKING",
            )
            b.s.add(rate)
            b.s.flush()
            b.booking_rates[currency] = rate.id
    b.cash[account("Synthetic second broker", AccountSubtype.BROKER_CASH, "USD")] = "USD"
    account("Synthetic unused broker", AccountSubtype.BROKER_CASH, "USD")
    for n in range(2):
        b.securities.append(
            account(f"Synthetic securities {n}", AccountSubtype.BROKER_SECURITY, "USD")
        )


def _entries(b: Book) -> None:
    amount = Decimal(125)
    # The edges of the period, and several events on one day.
    if b.clean:
        b.deposit(START - timedelta(days=20), Decimal(50_000))
    for day in (START, START + timedelta(days=1), END, END + timedelta(days=1)):
        b.deposit(day, amount)
    same_day = b.day(5, LENGTH - 5)
    b.deposit(same_day)
    b.deposit(same_day)
    b.trade(same_day)
    reverse_entry(b.s, b.ws, b.deposit(same_day))
    # In random order of dates: later entries are often backdated.
    for _ in range(b.rng.randint(15, 30)):
        day = b.day()
        entry = b.deposit(day) if b.rng.random() < 0.5 else b.trade(day)
        if b.rng.random() < 0.3:
            later = day + timedelta(days=b.rng.choice((0, 1, 7, 45)))
            reverse_entry(b.s, b.ws, entry, effective_date=later)
    draft = JournalEntry(
        workspace_id=b.ws,
        effective_date=START + timedelta(days=3),
        type=EntryType.STANDARD,
        status=EntryStatus.DRAFT,
        policy_version="test",
    )
    b.s.add(draft)
    b.s.flush()
    b.s.add(
        Posting(
            workspace_id=b.ws,
            entry_id=draft.id,
            account_id=b.securities[0],
            signed_amount_native=Decimal(9999),
            currency="USD",
            signed_amount_book=Decimal(9999),
            book_currency="USD",
            rate_used=Decimal(1),
            instrument_id=b.instruments[0],
            signed_quantity=Decimal(9999),
        )
    )


def _snapshots(b: Book) -> None:
    for _ in range(b.rng.randint(0, 12)):
        days = [b.day()] * b.rng.choice((1, 1, 2, 3))  # the same day in several files
        account = b.rng.choice(b.securities)
        instrument = b.rng.choice([*b.instruments, *b.instruments[:1] * 5])
        for day in days:
            b.s.add(
                PositionSnapshot(
                    id=b.id(),
                    workspace_id=b.ws,
                    account_id=account,
                    instrument_id=instrument,
                    as_of_date=day,
                    quantity=b.number(0, 20, 6),
                    reported_price=b.rng.choice((None, b.number(1, 90))),
                    currency="USD" if b.clean else b.rng.choice(("USD", "USD", "CRC", "XXX")),
                    reported_market_value=b.rng.choice((None, b.number(1, 900))),
                    source_file_id=b.source_file(),
                )
            )
    for _ in range(b.rng.randint(0, 12)):
        account, currency = b.rng.choice(list(b.cash.items()))
        b.s.add(
            BalanceSnapshot(
                id=b.id(),
                workspace_id=b.ws,
                account_id=account,
                as_of_date=b.day(),
                kind=b.rng.choice(("closing", "closing", "closing", "opening")),
                signed_amount_native=b.number(-100, 900),
                currency=b.rng.choice((currency, currency, currency, "XXX")),
                source_file_id=b.source_file(),
                imported_at=datetime(2003, 1, b.rng.randint(1, 3), tzinfo=UTC),
            )
        )


def _prices(b: Book) -> None:
    if b.clean:
        for offset, instrument in itertools.product(range(-60, LENGTH + 1), b.instruments):
            b.s.add(
                SecurityPrice(
                    instrument_id=instrument,
                    price_date=START + timedelta(days=offset),
                    currency="USD",
                    close=b.number(40, 60, 4),
                    source="SYNTHETIC-A",
                )
            )
        return
    #: Days with a price, relative to START: dense, sparse, from the middle on, long ago, none.
    ranges = ((-30, LENGTH + 10, 60), (-60, LENGTH, 6), (50, LENGTH, 15), (-400, -330, 5), None)
    for instrument, chosen in zip(b.instruments, ranges, strict=True):
        if chosen is None:
            continue
        first, last, count = chosen
        rows: set[tuple[date, str, int]] = set()
        for _ in range(count):
            day, source = b.day(first, last), b.rng.choice(("SYNTHETIC-A", "SYNTHETIC-B"))
            rows |= {(day, source, r) for r in range(1, b.rng.choice((1, 1, 3)) + 1)}
        for day, source, revision in sorted(rows):
            b.s.add(
                SecurityPrice(
                    instrument_id=instrument,
                    price_date=day,
                    currency=b.rng.choice(("USD", "USD", "USD", "CRC", "XTS", "XXX")),
                    close=b.number(1, 90, 4),
                    source=source,
                    revision=revision,
                )
            )


def _rates(b: Book) -> None:
    """Each pair is dense, sparse, only late, or absent; two sources may disagree on a day."""
    if b.clean:
        for offset, currency in itertools.product(range(-60, LENGTH + 1), CURRENCIES[1:]):
            b.s.add(
                FxRate(
                    base_currency="USD",
                    quote_currency=currency,
                    rate_date=START + timedelta(days=offset),
                    price_kind=PriceKind.REFERENCE,
                    rate=b.number(1, 9, 6),
                    source="SYNTHETIC-A",
                )
            )
        # From CRC to XTS there is no way through USD: only reports in USD are complete.
        return
    kinds = (PriceKind.REFERENCE, PriceKind.MID, PriceKind.BUY, PriceKind.SELL, PriceKind.ACTUAL)
    for pair in (("USD", "CRC"), ("USD", "XTS"), ("CRC", "XTS")):
        ranges = ((-60, LENGTH + 10, 90), (-90, LENGTH, 6), (70, LENGTH + 10, 6), None)
        chosen = b.rng.choice(ranges)
        if chosen is None:
            continue
        first, last, count = chosen
        rows: set[tuple[tuple[str, str], date, PriceKind, str, int]] = set()
        for _ in range(count):
            stored = b.rng.choice((pair, pair, (pair[1], pair[0])))
            source = b.rng.choice(("SYNTHETIC-A", "SYNTHETIC-B"))
            day, kind = b.day(first, last), b.rng.choice(kinds)
            for revision in range(1, b.rng.choice((1, 1, 2)) + 1):
                rows.add((stored, day, kind, source, revision))
        for (base, quote), day, kind, source, revision in sorted(rows):
            b.s.add(
                FxRate(
                    base_currency=base,
                    quote_currency=quote,
                    rate_date=day,
                    price_kind=kind,
                    rate=b.number(1, 9, 6),
                    source=source,
                    revision=revision,
                )
            )


def make_book(s: Session, seed: int) -> Book:
    ws = create_workspace(s, name="Synthetic workspace").id
    b = Book(s, random.Random(seed), ws, clean=seed % 6 == 0)  # noqa: S311
    for n in range(5):
        row = Instrument(
            symbol=f"SYN{uuid.uuid4().hex[:8].upper()}",
            exchange="SYNTH",
            name=f"Synthetic ETF {n}",
            type="etf",
            quote_currency=b.rng.choice(CURRENCIES),
        )
        s.add(row)
        s.flush()
        b.instruments.append(row.id)
    _accounts(b)
    _entries(b)
    _snapshots(b)
    _prices(b)
    _rates(b)
    s.flush()
    s.expire_all()
    return b


@contextmanager
def random_book(s: Session, seed: int) -> Iterator[Book]:
    """A book that is gone afterwards, with its prices and rates."""
    savepoint = s.begin_nested()
    try:
        yield make_book(s, seed)
    finally:
        savepoint.rollback()


def _ordered(inputs: ValuationInputs) -> ValuationInputs:
    """The queries return prices and rates in no particular order."""
    return replace(
        inputs,
        prices=sorted(inputs.prices, key=lambda o: str(o.id)),
        fx=sorted(inputs.fx, key=lambda o: str(o.id)),
    )


def _found(seen: Counter[str], result: PerformanceResult, days: list[ValuationResult]) -> None:
    """Count what the random data covers, so that the comparison cannot become empty."""
    for valuation in days:
        seen.update(f for line in valuation.lines for f in line.flags)
        seen.update(m.kind + ":" + m.reason for m in valuation.missing_inputs)
        seen.update(str(line.quantity_source) for line in valuation.lines)
    seen[f"twr {result.twr.status}"] += 1
    seen[f"twr {result.twr.reason}"] += 1


SEEDS = range(18)


def test_performance_matches_a_valuation_per_day(s: Session) -> None:
    seen: Counter[str] = Counter()
    for seed in SEEDS:
        with random_book(s, seed) as book:
            currency = CURRENCIES[seed % 3]
            stale = STRICT if seed % 4 == 3 else DEFAULT_STALENESS

            inputs = gather_performance_inputs(s, book.ws, START, END, currency, stale=stale)
            by_day = {
                day: value_portfolio(
                    per_day_valuation.gather_inputs(s, book.ws, day, currency, stale=stale)
                )
                for day in {START, END, *inputs.flow_valuations}
            }
            assert START + timedelta(days=1) in inputs.flow_valuations
            assert not {START, END} & set(inputs.flow_valuations)
            reference = replace(
                inputs,
                start_valuation=by_day[START],
                end_valuation=by_day[END],
                flow_valuations={d: by_day[d] for d in inputs.flow_valuations},
            )
            for day, valuation in reference.flow_valuations.items():
                assert repr(inputs.flow_valuations[day]) == repr(valuation), (seed, day)
            result = compute_performance(inputs)
            assert repr(result) == repr(compute_performance(reference)), seed
            _found(seen, result, list(reference.flow_valuations.values()))
    missing = {
        "price_missing",
        "price_only_future",
        "fx_missing",
        "price_stale",
        "fx_stale",
        "quantity_discrepancy",
        "quantity_unverified",
        "snapshot_value_discrepancy",
        "cash_discrepancy",
        "price:no_observation",
        "price:only_future_observations",
        "fx_rate:no_observation",
        "fx_rate:only_future_observations",
        "fx_rate:no_usable_observation",
        "snapshot",
        "snapshot_rollforward",
        "ledger",
        "twr available",
    } - set(seen)
    assert not missing, seen


def test_one_day_reads_the_same_inputs(s: Session) -> None:
    for seed in SEEDS[:9]:
        with random_book(s, 100 + seed) as book:
            currency = CURRENCIES[seed % 3]
            for day in (START, book.day(), book.day(), date(2002, 1, 1), date(2004, 9, 1)):
                expected = per_day_valuation.gather_inputs(s, book.ws, day, currency)
                actual = gather_inputs(s, book.ws, day, currency)
                assert repr(_ordered(actual)) == repr(_ordered(expected)), (seed, day)


def test_the_number_of_queries_does_not_depend_on_the_days(s: Session) -> None:
    def statements(book: Book, days: list[date]) -> int:
        seen: list[str] = []

        def record(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
            seen.append(statement)

        event.listen(s.get_bind(), "before_cursor_execute", record)
        try:
            gather_inputs_by_day(s, book.ws, days, "USD")
        finally:
            event.remove(s.get_bind(), "before_cursor_execute", record)
        return len(seen)

    with random_book(s, 1) as book:
        days = [START + timedelta(days=n) for n in range(60)]
        assert statements(book, [days[0], days[-1]]) == statements(book, days) < 25


@pytest.mark.parametrize("extra", [0, 1])
def test_the_limit_on_flow_dates_stays(s: Session, extra: int) -> None:
    book = make_book(s, 7)
    end = END + timedelta(days=200)
    taken = set(gather_performance_inputs(s, book.ws, START, end, "USD").flow_valuations)
    day = START
    while len(taken) < MAX_FLOW_VALUATIONS + extra:
        day += timedelta(days=1)
        if day not in taken and day != end:
            book.deposit(day, Decimal(1))
            taken.add(day)
    inputs = gather_performance_inputs(s, book.ws, START, end, "USD")
    assert inputs.flow_dates_over_limit is (extra == 1)
    assert set(inputs.flow_valuations) == (set() if extra else taken)
