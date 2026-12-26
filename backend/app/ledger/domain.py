"""Pure double-entry domain: draft entries, book-currency conversion and balance validation.

No database access here; :mod:`app.ledger.service` loads accounts/rates and calls these
functions. Rules (blueprint section 3, "Ledger invariants and posting contract"):

* an entry has >= 2 postings and every posting is nonzero;
* amounts are debit-positive / credit-negative, stored exactly (``NUMERIC(24,8)``);
* each posting carries its native currency, which must match the account denomination when the
  account has one;
* every posting is booked in the workspace's fixed book currency (USD by default). A posting in
  the book currency books 1:1 (``rate_used = 1``, no ``fx_rate_id``). A posting in any other
  currency **must** reference a recorded ``market.fx_rate`` (``fx_rate_id``) dated on or before
  the entry's effective date; the book amount is converted from that immutable rate and rounded
  once to the book currency's minor units (``ROUND_HALF_EVEN``). ``rate_used`` records the
  effective book-per-native rate (12 dp);
* ``sum(signed_amount_book) == 0`` **exactly**. Nothing is adjusted silently: a rounding
  difference must be booked as an explicit line on a ``rounding`` account, in book currency, and
  is limited to one book minor unit per converted posting;
* reversals negate the *stored* native and book amounts (rates are never re-derived), so a
  reversal always balances exactly when its original did.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Final

from app.core.errors import AppError
from app.core.money import (
    DECIMAL_CONTEXT,
    RATE_SCALE,
    MoneyError,
    to_storage_money,
    to_storage_quantity,
)
from app.ledger.enums import (
    AccountStatus,
    AccountSubtype,
    EntrySourceRole,
    EntryType,
)

#: Version tag stored on every journal entry (``journal_entry.policy_version``).
LEDGER_POLICY_VERSION: Final = "ledger-2026.1"


class LedgerError(AppError):
    """A draft or correction violates a ledger rule. Codes are stable, messages fixed."""

    def __init__(
        self, code: str, message: str, *, status_code: int = 422, field: str | None = None
    ) -> None:
        super().__init__(code, message, status_code=status_code, field=field)


@dataclass(frozen=True)
class DraftPosting:
    """One proposed line. ``amount`` is the signed native amount (debit +, credit -)."""

    account_id: uuid.UUID
    amount: Decimal
    currency: str
    fx_rate_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    instrument_id: uuid.UUID | None = None
    quantity: Decimal | None = None


@dataclass(frozen=True)
class SourceLink:
    """Links the entry to a ``private.source_event`` (``private.entry_source``)."""

    source_event_id: uuid.UUID
    role: EntrySourceRole = EntrySourceRole.PRIMARY


@dataclass(frozen=True)
class DraftEntry:
    """A journal entry proposal; validated in full before anything is written.

    ``idempotency_key`` makes posting idempotent: the entry id is derived from
    ``(workspace_id, idempotency_key)`` so a retry returns the already-posted entry.
    """

    effective_date: date
    postings: tuple[DraftPosting, ...]
    type: str = EntryType.STANDARD
    description: str | None = None
    sources: tuple[SourceLink, ...] = ()
    idempotency_key: str | None = None
    policy_version: str = LEDGER_POLICY_VERSION


@dataclass(frozen=True)
class AccountInfo:
    """What validation needs to know about an account."""

    id: uuid.UUID
    type: str
    subtype: str
    currency: str | None
    status: str = AccountStatus.ACTIVE


@dataclass(frozen=True)
class FxRateInfo:
    """A recorded ``market.fx_rate`` row: ``rate`` is quote units per one base unit."""

    id: uuid.UUID
    base_currency: str
    quote_currency: str
    rate_date: date
    rate: Decimal


@dataclass(frozen=True)
class ResolvedPosting:
    """A posting with its book amount; maps 1:1 onto ``private.posting`` columns."""

    account_id: uuid.UUID
    signed_amount_native: Decimal
    currency: str
    signed_amount_book: Decimal
    book_currency: str
    rate_used: Decimal
    fx_rate_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    instrument_id: uuid.UUID | None = None
    signed_quantity: Decimal | None = None


@dataclass(frozen=True)
class BookContext:
    """Workspace bookkeeping facts used for validation."""

    book_currency: str
    #: minor units per currency code (``market.currency.minor_units``)
    minor_units: Mapping[str, int] = field(default_factory=dict)

    def book_quantum(self) -> Decimal:
        return Decimal(1).scaleb(-self.minor_units.get(self.book_currency, 2))


def _err(code: str, message: str, field_name: str | None = None) -> LedgerError:
    return LedgerError(code, message, field=field_name)


def check_draft_shape(draft: DraftEntry) -> None:
    """Context-free checks: posting count, nonzero exact amounts, quantity pairing."""
    if len(draft.postings) < 2:
        raise _err("too_few_postings", "A journal entry needs at least two postings.", "postings")
    if draft.type == EntryType.REVERSAL:
        raise _err(
            "reversal_type_reserved", "Reversal entries are created by the reversal flow.", "type"
        )
    for i, p in enumerate(draft.postings):
        where = f"postings.{i}"
        try:
            amount = to_storage_money(p.amount)
        except MoneyError as exc:
            raise _err(
                "invalid_amount", "Posting amount is not a valid exact decimal.", where
            ) from exc
        if amount == 0:
            raise _err("zero_posting", "Every posting must have a nonzero amount.", where)
        if (p.instrument_id is None) != (p.quantity is None):
            raise _err(
                "instrument_quantity_mismatch",
                "Instrument and quantity must be given together.",
                where,
            )
        if p.quantity is not None:
            try:
                qty = to_storage_quantity(p.quantity)
            except MoneyError as exc:
                raise _err(
                    "invalid_quantity", "Quantity is not a valid exact decimal.", where
                ) from exc
            if qty == 0:
                raise _err("zero_quantity", "Quantity must be nonzero.", where)
    roles = [s.source_event_id for s in draft.sources]
    if len(roles) != len(set(roles)):
        raise _err("duplicate_source", "A source event can be linked only once.", "sources")


def convert_to_book(
    posting: DraftPosting,
    *,
    effective_date: date,
    book: BookContext,
    rate: FxRateInfo | None,
    where: str,
) -> tuple[Decimal, Decimal]:
    """Return ``(signed_amount_book, rate_used)`` for one posting."""
    amount = to_storage_money(posting.amount)
    if posting.currency == book.book_currency:
        if posting.fx_rate_id is not None:
            raise _err(
                "fx_rate_not_allowed", "Book-currency postings do not use an FX rate.", where
            )
        return amount, Decimal(1)
    if posting.fx_rate_id is None or rate is None:
        raise _err(
            "fx_rate_required",
            "Postings outside the book currency need a recorded FX rate.",
            where,
        )
    if rate.rate <= 0:
        raise _err("fx_rate_not_positive", "FX rate must be positive.", where)
    if rate.rate_date > effective_date:
        raise _err("fx_rate_after_event", "The FX rate must not be dated after the entry.", where)
    native, bookc = posting.currency, book.book_currency
    if (rate.base_currency, rate.quote_currency) == (native, bookc):
        raw = DECIMAL_CONTEXT.multiply(amount, rate.rate)
        rate_used = rate.rate
    elif (rate.base_currency, rate.quote_currency) == (bookc, native):
        raw = DECIMAL_CONTEXT.divide(amount, rate.rate)
        rate_used = DECIMAL_CONTEXT.divide(Decimal(1), rate.rate).quantize(
            Decimal(1).scaleb(-RATE_SCALE), rounding=ROUND_HALF_EVEN, context=DECIMAL_CONTEXT
        )
    else:
        raise _err(
            "fx_rate_pair_mismatch", "The FX rate does not convert this currency to book.", where
        )
    booked = raw.quantize(book.book_quantum(), rounding=ROUND_HALF_EVEN, context=DECIMAL_CONTEXT)
    if booked == 0:
        raise _err("book_amount_zero", "The posting rounds to zero in the book currency.", where)
    if rate_used <= 0:
        raise _err("fx_rate_not_positive", "FX rate must be positive.", where)
    return booked, rate_used


def resolve_postings(
    draft: DraftEntry,
    *,
    accounts: Mapping[uuid.UUID, AccountInfo],
    rates: Mapping[uuid.UUID, FxRateInfo],
    book: BookContext,
) -> list[ResolvedPosting]:
    """Validate a draft against accounts/rates and compute book amounts; checks balance."""
    check_draft_shape(draft)
    resolved: list[ResolvedPosting] = []
    converted = 0
    rounding_total = Decimal(0)
    for i, p in enumerate(draft.postings):
        where = f"postings.{i}"
        account = accounts.get(p.account_id)
        if account is None:
            raise _err("account_not_found", "The posting account was not found.", where)
        if account.status != AccountStatus.ACTIVE:
            raise _err("account_closed", "Closed accounts cannot receive postings.", where)
        if p.currency not in book.minor_units:
            raise _err("unknown_currency", "The currency is not supported.", where)
        if account.currency is not None and account.currency != p.currency:
            raise _err(
                "currency_mismatch",
                "Posting currency does not match the account denomination.",
                where,
            )
        is_security = account.subtype == AccountSubtype.BROKER_SECURITY
        if is_security != (p.instrument_id is not None):
            raise _err(
                "instrument_account_mismatch",
                "Instrument quantities belong on broker security accounts only.",
                where,
            )
        if account.subtype == AccountSubtype.ROUNDING and p.currency != book.book_currency:
            raise _err(
                "rounding_not_book_currency",
                "Rounding lines must be in the book currency.",
                where,
            )
        book_amount, rate_used = convert_to_book(
            p,
            effective_date=draft.effective_date,
            book=book,
            rate=rates.get(p.fx_rate_id) if p.fx_rate_id else None,
            where=where,
        )
        if p.currency != book.book_currency:
            converted += 1
        if account.subtype == AccountSubtype.ROUNDING:
            rounding_total += book_amount
        resolved.append(
            ResolvedPosting(
                account_id=p.account_id,
                signed_amount_native=to_storage_money(p.amount),
                currency=p.currency,
                signed_amount_book=book_amount,
                book_currency=book.book_currency,
                rate_used=rate_used,
                fx_rate_id=p.fx_rate_id,
                category_id=p.category_id,
                instrument_id=p.instrument_id,
                signed_quantity=to_storage_quantity(p.quantity) if p.quantity is not None else None,
            )
        )
    if rounding_total != 0 and abs(rounding_total) > converted * book.book_quantum():
        raise _err(
            "rounding_exceeds_limit",
            "Rounding lines may only absorb conversion rounding (one minor unit per FX line).",
            "postings",
        )
    assert_balanced(resolved)
    return resolved


def book_imbalance(postings: Iterable[ResolvedPosting]) -> Decimal:
    return sum((p.signed_amount_book for p in postings), Decimal(0))


def assert_balanced(postings: Sequence[ResolvedPosting]) -> None:
    """Exact debit = credit in book currency; at least two postings."""
    if len(postings) < 2:
        raise _err("too_few_postings", "A journal entry needs at least two postings.", "postings")
    if len({p.book_currency for p in postings}) != 1:
        raise _err("mixed_book_currency", "All postings must use the book currency.", "postings")
    if book_imbalance(postings) != 0:
        raise _err(
            "unbalanced_entry",
            "Debits and credits must balance exactly in the book currency.",
            "postings",
        )


def reversed_postings(postings: Iterable[ResolvedPosting]) -> list[ResolvedPosting]:
    """Mirror postings: negate stored native/book amounts and quantities; keep rates."""
    return [
        ResolvedPosting(
            account_id=p.account_id,
            signed_amount_native=-p.signed_amount_native,
            currency=p.currency,
            signed_amount_book=-p.signed_amount_book,
            book_currency=p.book_currency,
            rate_used=p.rate_used,
            fx_rate_id=p.fx_rate_id,
            category_id=p.category_id,
            instrument_id=p.instrument_id,
            signed_quantity=-p.signed_quantity if p.signed_quantity is not None else None,
        )
        for p in postings
    ]


def grouped_sums(
    postings: Iterable[ResolvedPosting],
) -> dict[tuple[uuid.UUID, str], tuple[Decimal, Decimal]]:
    """``(account_id, currency) -> (native sum, book sum)``."""
    out: dict[tuple[uuid.UUID, str], list[Decimal]] = defaultdict(lambda: [Decimal(0), Decimal(0)])
    for p in postings:
        acc = out[(p.account_id, p.currency)]
        acc[0] += p.signed_amount_native
        acc[1] += p.signed_amount_book
    return {k: (v[0], v[1]) for k, v in out.items()}


def rounding_line(
    postings: Sequence[ResolvedPosting], rounding_account_id: uuid.UUID, book_currency: str
) -> DraftPosting | None:
    """The explicit rounding posting that would balance ``postings`` (``None`` if balanced).

    The caller adds it to the draft deliberately; validation still caps its size.
    """
    diff = book_imbalance(postings)
    if diff == 0:
        return None
    return DraftPosting(account_id=rounding_account_id, amount=-diff, currency=book_currency)


def postings_signature(postings: Iterable[ResolvedPosting]) -> list[tuple[str, ...]]:
    """Order-independent comparison key used for idempotent replays."""

    def norm(value: Decimal | None) -> str:
        return "" if value is None else format(value.normalize(), "f")

    return sorted(
        (
            str(p.account_id),
            norm(p.signed_amount_native),
            p.currency,
            norm(p.signed_amount_book),
            str(p.fx_rate_id or ""),
            str(p.category_id or ""),
            str(p.instrument_id or ""),
            norm(p.signed_quantity),
        )
        for p in postings
    )
