"""Pure ledger rules: golden journal patterns, FX booking, rounding lines, property tests.

All amounts are synthetic.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from app.ledger.domain import (
    AccountInfo,
    BookContext,
    DraftEntry,
    DraftPosting,
    FxRateInfo,
    LedgerError,
    ResolvedPosting,
    assert_balanced,
    book_imbalance,
    resolve_postings,
    reversed_postings,
    rounding_line,
)
from app.ledger.enums import AccountStatus
from tests.support.ledger import CHART, PATTERNS, Pattern

DAY = date(2026, 3, 15)
BOOK = BookContext("USD", {"USD": 2, "CRC": 2})
ACCOUNTS = {
    key: AccountInfo(id=uuid.uuid5(uuid.NAMESPACE_OID, key), type=t, subtype=s, currency=c)
    for key, (_label, t, s, c) in CHART.items()
}
BY_ID = {a.id: a for a in ACCOUNTS.values()}
INSTRUMENT = uuid.uuid4()
# Synthetic USD/CRC rate (CRC per USD), recorded before the event.
USD_CRC = FxRateInfo(uuid.uuid4(), "USD", "CRC", date(2026, 3, 14), Decimal("510.25"))
RATES = {USD_CRC.id: USD_CRC}


def _id(key: str) -> uuid.UUID:
    return ACCOUNTS[key].id


def _p(key: str, amount: str, currency: str = "USD", **kw: object) -> DraftPosting:
    return DraftPosting(_id(key), Decimal(amount), currency, **kw)  # type: ignore[arg-type]


def _resolve(*postings: DraftPosting, day: date = DAY) -> list[ResolvedPosting]:
    draft = DraftEntry(effective_date=day, postings=postings)
    return resolve_postings(draft, accounts=BY_ID, rates=RATES, book=BOOK)


def _code(exc: pytest.ExceptionInfo[LedgerError]) -> str:
    return exc.value.code


def pattern_postings(pattern: Pattern, amount: str = "100.00") -> tuple[DraftPosting, ...]:
    extra: dict[str, object] = (
        {"instrument_id": INSTRUMENT, "quantity": Decimal("2")} if pattern.with_instrument else {}
    )
    debit = DraftPosting(_id(pattern.debit), Decimal(amount), "USD", **extra)  # type: ignore[arg-type]
    credit = DraftPosting(_id(pattern.credit), -Decimal(amount), "USD")
    return debit, credit


@pytest.mark.parametrize("pattern", PATTERNS, ids=lambda p: p.name)
def test_golden_journal_patterns(pattern: Pattern) -> None:
    resolved = _resolve(*pattern_postings(pattern))
    debit, credit = resolved
    assert debit.account_id == _id(pattern.debit) and debit.signed_amount_book > 0
    assert credit.account_id == _id(pattern.credit) and credit.signed_amount_book < 0
    assert book_imbalance(resolved) == 0
    assert all(p.rate_used == 1 and p.fx_rate_id is None for p in resolved)
    # Funds transfers never touch income; only salary/dividend patterns credit income.
    credits_income = ACCOUNTS[pattern.credit].type == "income"
    assert credits_income == (pattern.name in {"salary", "cash_dividend"})


def test_opening_cash_is_equity_not_income() -> None:
    opening = next(p for p in PATTERNS if p.name == "opening_cash")
    assert ACCOUNTS[opening.credit].type == "equity"


def test_cross_currency_entry_books_from_recorded_rate() -> None:
    # Synthetic CRC purchase paid from a CRC account; booked in USD at the recorded rate.
    resolved = _resolve(
        _p("expense", "51025", "CRC", fx_rate_id=USD_CRC.id),
        _p("cash_crc", "-51025", "CRC", fx_rate_id=USD_CRC.id),
    )
    assert [p.signed_amount_book for p in resolved] == [Decimal("100.00"), Decimal("-100.00")]
    assert all(p.book_currency == "USD" and p.fx_rate_id == USD_CRC.id for p in resolved)
    assert resolved[0].rate_used == Decimal("0.001959823616")


def test_cross_currency_transfer_needs_explicit_rounding_line() -> None:
    usd = _p("cash", "-33.33")
    crc = _p("cash_crc", "17006.63", "CRC", fx_rate_id=USD_CRC.id)  # 33.3300... -> 33.33
    assert book_imbalance(_resolve(usd, crc)) == 0
    crc_odd = _p("cash_crc", "17009.00", "CRC", fx_rate_id=USD_CRC.id)  # books 33.33
    usd_odd = _p("cash", "-33.34")
    with pytest.raises(LedgerError) as exc:
        _resolve(usd_odd, crc_odd)
    assert _code(exc) == "unbalanced_entry"
    partial = [
        ResolvedPosting(
            _id("cash"), Decimal("-33.34"), "USD", Decimal("-33.34"), "USD", Decimal(1)
        ),
        ResolvedPosting(
            _id("cash_crc"), Decimal("17009"), "CRC", Decimal("33.33"), "USD", Decimal(1)
        ),
    ]
    line = rounding_line(partial, _id("rounding"), "USD")
    assert line is not None and line.amount == Decimal("0.01")
    resolved = _resolve(usd_odd, crc_odd, line)
    assert book_imbalance(resolved) == 0


def test_rounding_line_limited_to_conversion_rounding() -> None:
    with pytest.raises(LedgerError) as exc:
        _resolve(_p("cash", "-10.00"), _p("expense", "9.00"), _p("rounding", "1.00"))
    assert _code(exc) == "rounding_exceeds_limit"
    with pytest.raises(LedgerError) as exc:
        _resolve(
            _p("expense", "5102.5", "CRC", fx_rate_id=USD_CRC.id),
            _p("cash_crc", "-5102.5", "CRC", fx_rate_id=USD_CRC.id),
            _p("rounding", "0.01", "CRC", fx_rate_id=USD_CRC.id),
        )
    assert _code(exc) == "rounding_not_book_currency"


@pytest.mark.parametrize(
    ("postings", "code"),
    [
        ((_p("cash", "1"),), "too_few_postings"),
        ((_p("cash", "1"), _p("income", "0")), "zero_posting"),
        ((_p("cash", "10"), _p("income", "-9.99")), "unbalanced_entry"),
        ((_p("cash", "1.123456789"), _p("income", "-1.123456789")), "invalid_amount"),
        ((_p("cash", "1", "CRC"), _p("income", "-1", "CRC")), "currency_mismatch"),
        ((_p("cash_crc", "1", "CRC"), _p("income", "-1", "CRC")), "fx_rate_required"),
        ((_p("cash", "1", fx_rate_id=USD_CRC.id), _p("income", "-1")), "fx_rate_not_allowed"),
        ((_p("cash", "1", "EUR"), _p("income", "-1", "EUR")), "unknown_currency"),
        ((_p("security", "1"), _p("cash", "-1")), "instrument_account_mismatch"),
        (
            (_p("cash", "1", instrument_id=INSTRUMENT, quantity=Decimal(1)), _p("income", "-1")),
            "instrument_account_mismatch",
        ),
        (
            (_p("cash", "1", instrument_id=INSTRUMENT), _p("income", "-1")),
            "instrument_quantity_mismatch",
        ),
        (
            (DraftPosting(uuid.uuid4(), Decimal(1), "USD"), _p("income", "-1")),
            "account_not_found",
        ),
    ],
)
def test_invalid_drafts_are_rejected(postings: tuple[DraftPosting, ...], code: str) -> None:
    with pytest.raises(LedgerError) as exc:
        _resolve(*postings)
    assert _code(exc) == code


def test_fx_rate_must_not_postdate_event_and_must_match_pair() -> None:
    with pytest.raises(LedgerError) as exc:
        _resolve(
            _p("expense", "510.25", "CRC", fx_rate_id=USD_CRC.id),
            _p("cash_crc", "-510.25", "CRC", fx_rate_id=USD_CRC.id),
            day=date(2026, 3, 13),
        )
    assert _code(exc) == "fx_rate_after_event"
    eur = FxRateInfo(uuid.uuid4(), "EUR", "USD", DAY, Decimal("1.1"))
    draft = DraftEntry(
        effective_date=DAY,
        postings=(
            _p("expense", "510.25", "CRC", fx_rate_id=eur.id),
            _p("cash_crc", "-510.25", "CRC", fx_rate_id=eur.id),
        ),
    )
    with pytest.raises(LedgerError) as exc:
        resolve_postings(draft, accounts=BY_ID, rates={eur.id: eur}, book=BOOK)
    assert _code(exc) == "fx_rate_pair_mismatch"


def test_closed_account_rejected() -> None:
    closed = replace(ACCOUNTS["cash"], status=AccountStatus.CLOSED)
    draft = DraftEntry(effective_date=DAY, postings=(_p("cash", "1"), _p("income", "-1")))
    with pytest.raises(LedgerError) as exc:
        resolve_postings(draft, accounts={**BY_ID, closed.id: closed}, rates=RATES, book=BOOK)
    assert _code(exc) == "account_closed"


def test_reversal_mirrors_stored_amounts_and_quantities() -> None:
    buy = next(p for p in PATTERNS if p.name == "buy_security")
    original = _resolve(*pattern_postings(buy, "250.50"))
    mirror = reversed_postings(original)
    assert [p.signed_amount_book for p in mirror] == [Decimal("-250.50"), Decimal("250.50")]
    assert mirror[0].signed_quantity == Decimal("-2") and mirror[0].instrument_id == INSTRUMENT
    assert_balanced(mirror)


# --------------------------------------------------------------------------- properties

_KEYS = ["cash", "cash_crc", "income", "expense", "card", "broker_cash", "fee", "invest_income"]
_amounts = st.decimals(
    min_value=Decimal("0.01"), max_value=Decimal("1000000"), places=2, allow_nan=False
)
_rates = st.decimals(min_value=Decimal("1"), max_value=Decimal("2000"), places=4)


@st.composite
def balanced_journal(draw: st.DrawFn) -> list[ResolvedPosting]:
    """A random entry (2..8 lines, mixed USD/CRC), closed exactly by a USD counter line."""
    rate = FxRateInfo(uuid.uuid4(), "USD", "CRC", DAY, draw(_rates))
    n = draw(st.integers(min_value=2, max_value=8))
    lines: list[DraftPosting] = []
    for _ in range(n):
        key = draw(st.sampled_from(_KEYS))
        amount = draw(_amounts) * draw(st.sampled_from([1, -1]))
        currency = CHART[key][3] or draw(st.sampled_from(["USD", "CRC"]))
        fx = rate.id if currency == "CRC" else None
        if currency == "CRC":
            amount = amount * 10000  # keep CRC lines from rounding to zero USD
        lines.append(DraftPosting(_id(key), amount, currency, fx_rate_id=fx))
    # Close the entry exactly in USD with a counter line, then fix rounding explicitly.
    probe = [
        ResolvedPosting(p.account_id, p.amount, p.currency, b, "USD", Decimal(1))
        for p in lines
        for b in [_book(p, rate)]
    ]
    gap = book_imbalance(probe)
    if gap != 0:
        lines.append(DraftPosting(_id("cash"), -gap, "USD"))
    draft = DraftEntry(effective_date=DAY, postings=tuple(lines))
    return resolve_postings(draft, accounts=BY_ID, rates={rate.id: rate}, book=BOOK)


def _book(p: DraftPosting, rate: FxRateInfo) -> Decimal:
    from app.ledger.domain import convert_to_book

    return convert_to_book(p, effective_date=DAY, book=BOOK, rate=rate, where="x")[0]


@settings(max_examples=200, deadline=None)
@given(balanced_journal())
def test_generated_journals_balance_and_stay_balanced_after_reversal(
    journal: list[ResolvedPosting],
) -> None:
    assert book_imbalance(journal) == 0
    mirror = reversed_postings(journal)
    assert_balanced(mirror)
    assert reversed_postings(mirror) == journal


def _grouped_sums(
    postings: Iterable[ResolvedPosting],
) -> dict[tuple[uuid.UUID, str], tuple[Decimal, Decimal]]:
    """``(account_id, currency) -> (native sum, book sum)``."""
    out: dict[tuple[uuid.UUID, str], list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for p in postings:
        acc = out[(p.account_id, p.currency)]
        acc[0] += p.signed_amount_native
        acc[1] += p.signed_amount_book
    return {k: (v[0], v[1]) for k, v in out.items()}


@settings(max_examples=200, deadline=None)
@given(balanced_journal())
def test_grouped_sums_preserved_and_cancelled_by_reversal(journal: list[ResolvedPosting]) -> None:
    original = _grouped_sums(journal)
    mirror = _grouped_sums(reversed_postings(journal))
    assert original.keys() == mirror.keys()
    for key, (native, book) in original.items():
        assert mirror[key] == (-native, -book)
    combined = _grouped_sums([*journal, *reversed_postings(journal)])
    assert all(v == (Decimal(0), Decimal(0)) for v in combined.values())
    # Total book value across groups is preserved (zero) for any grouping.
    assert sum((b for _n, b in original.values()), Decimal(0)) == 0


@settings(max_examples=200, deadline=None)
@given(_amounts, _rates)
def test_symmetric_cross_currency_lines_never_need_rounding(amount: Decimal, r: Decimal) -> None:
    # Sub-cent book amounts are rejected on purpose (`book_amount_zero`, see the test below);
    # this property is about rounding symmetry, so keep each line at least one book cent.
    assume(amount * 1000 / r >= Decimal("0.01"))
    rate = FxRateInfo(uuid.uuid4(), "USD", "CRC", DAY, r)
    draft = DraftEntry(
        effective_date=DAY,
        postings=(
            DraftPosting(_id("expense"), amount * 1000, "CRC", fx_rate_id=rate.id),
            DraftPosting(_id("cash_crc"), -amount * 1000, "CRC", fx_rate_id=rate.id),
        ),
    )
    resolved = resolve_postings(draft, accounts=BY_ID, rates={rate.id: rate}, book=BOOK)
    assert book_imbalance(resolved) == 0


def test_sub_cent_cross_currency_posting_is_rejected_not_rounded_to_zero() -> None:
    # 10 CRC at 2000 CRC/USD is 0.005 USD, which rounds (half-even) to 0.00 in book currency.
    rate = FxRateInfo(uuid.uuid4(), "USD", "CRC", DAY, Decimal("2000"))
    draft = DraftEntry(
        effective_date=DAY,
        postings=(
            DraftPosting(_id("expense"), Decimal("10"), "CRC", fx_rate_id=rate.id),
            DraftPosting(_id("cash_crc"), Decimal("-10"), "CRC", fx_rate_id=rate.id),
        ),
    )
    with pytest.raises(LedgerError) as exc:
        resolve_postings(draft, accounts=BY_ID, rates={rate.id: rate}, book=BOOK)
    assert _code(exc) == "book_amount_zero"
