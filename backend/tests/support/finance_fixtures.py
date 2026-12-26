"""Synthetic finance-report scenarios (made-up amounts; no real data).

:class:`SnapshotBuilder` assembles a :class:`~app.finance.inputs.FinanceSnapshot` from journal
patterns of blueprint section 3. :func:`golden_household` is the shared golden scenario whose
expected totals are computed by hand in the tests (book currency USD; USD/CRC = CRC per USD).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app.finance.inputs import AccountRef, FinanceSnapshot, PostingRow
from app.ledger.enums import AccountSubtype, AccountType, EntryType
from app.market_data.fx import USD_CRC, FxObservation
from app.market_data.models import PriceKind

D = Decimal

ACCOUNTS: dict[str, tuple[AccountType, AccountSubtype, str | None]] = {
    "bank_usd": (AccountType.ASSET, AccountSubtype.CHECKING, "USD"),
    "bank_crc": (AccountType.ASSET, AccountSubtype.CHECKING, "CRC"),
    "broker_cash": (AccountType.ASSET, AccountSubtype.BROKER_CASH, "USD"),
    "securities": (AccountType.ASSET, AccountSubtype.BROKER_SECURITY, None),
    "card": (AccountType.LIABILITY, AccountSubtype.CREDIT_CARD, "USD"),
    "loan": (AccountType.LIABILITY, AccountSubtype.LOAN, "USD"),
    "salary": (AccountType.INCOME, AccountSubtype.SALARY, None),
    "invest_income": (AccountType.INCOME, AccountSubtype.INVESTMENT_INCOME, None),
    "consumption": (AccountType.EXPENSE, AccountSubtype.CONSUMPTION, None),
    "fees": (AccountType.EXPENSE, AccountSubtype.FEES, None),
    "taxes": (AccountType.EXPENSE, AccountSubtype.TAXES, None),
    "opening": (AccountType.EQUITY, AccountSubtype.OPENING_EQUITY, None),
    "suspense_usd": (AccountType.ASSET, AccountSubtype.SUSPENSE, "USD"),
    "clearing_usd": (AccountType.ASSET, AccountSubtype.TRANSFER_CLEARING, "USD"),
    "clearing_crc": (AccountType.ASSET, AccountSubtype.TRANSFER_CLEARING, "CRC"),
}

Leg = tuple[str, str, str] | tuple[str, str, str, str]  # (account, amount, ccy[, book amount])


@dataclass
class SnapshotBuilder:
    book_currency: str = "USD"
    stale_after_days: int = 5
    accounts: dict[str, AccountRef] = field(default_factory=dict)
    postings: list[PostingRow] = field(default_factory=list)
    fx: list[FxObservation] = field(default_factory=list)
    _n: int = 0

    def __post_init__(self) -> None:
        for key, (type_, subtype, ccy) in ACCOUNTS.items():
            self.accounts[key] = AccountRef(
                uuid.uuid5(uuid.NAMESPACE_URL, f"synthetic-account:{key}"),
                f"Synthetic {key}",
                type_.value,
                subtype.value,
                ccy,
            )

    def _id(self, prefix: str) -> uuid.UUID:
        self._n += 1
        return uuid.uuid5(uuid.NAMESPACE_URL, f"synthetic-{prefix}:{self._n}")

    def entry(
        self,
        day: str,
        kind: str,
        *legs: Leg,
        flow_group: str | None = None,
        reversal_of_kind: str | None = None,
        reverses: uuid.UUID | None = None,
    ) -> uuid.UUID:
        entry_id = self._id("entry")
        event = self._id("event")
        for leg in legs:
            account, amount, ccy = leg[0], D(leg[1]), leg[2]
            book = D(leg[3]) if len(leg) == 4 else amount  # type: ignore[misc]
            ref = self.accounts[account]
            pnl = ref.type in ("income", "expense")
            self.postings.append(
                PostingRow(
                    posting_id=self._id("posting"),
                    entry_id=entry_id,
                    entry_kind=reversal_of_kind or kind,
                    is_reversal=reversal_of_kind is not None,
                    effective_date=date.fromisoformat(day),
                    account_id=ref.id,
                    amount_native=amount,
                    currency=ccy,
                    amount_book=book,
                    book_currency=self.book_currency,
                    fx_rate_id=None if ccy == self.book_currency else self._id("rate"),
                    category_flow_group=flow_group if pnl else None,
                    source_event_ids=(event,),
                    reverses_entry_id=reverses,
                )
            )
        return entry_id

    def opening(
        self, day: str, account: str, signed: str, ccy: str, book: str | None = None
    ) -> None:
        b = book or signed
        neg_b = str(-D(b))
        self.entry(
            day,
            EntryType.OPENING_BALANCE,
            (account, signed, ccy, b),
            ("opening", str(-D(signed)), ccy, neg_b),
        )

    def rate(self, day: str, rate: str, kind: PriceKind = PriceKind.REFERENCE) -> None:
        self.fx.append(
            FxObservation(
                pair=USD_CRC,
                rate_date=date.fromisoformat(day),
                kind=kind,
                rate=D(rate),
                source="synthetic-bccr",
                id=self._id("fx"),
            )
        )

    def snapshot(self) -> FinanceSnapshot:
        return FinanceSnapshot(
            workspace_id=uuid.UUID(int=1),
            book_currency=self.book_currency,
            accounts={a.id: a for a in self.accounts.values()},
            postings=tuple(self.postings),
            fx=tuple(self.fx),
            stale_after_days=self.stale_after_days,
        )

    def id(self, key: str) -> uuid.UUID:
        return self.accounts[key].id


def golden_household(*, with_suspense: bool = False) -> SnapshotBuilder:
    """Two months of synthetic household activity (see the golden tests for expected totals)."""
    b = SnapshotBuilder()
    # Reference rates (CRC per USD) on differing dates; 2026-02-13 has only buy/sell.
    for day, rate in [
        ("2025-12-31", "500"),
        ("2026-01-14", "500"),
        ("2026-01-19", "502"),
        ("2026-01-24", "503"),
        ("2026-02-02", "510"),
        ("2026-02-18", "511"),
        ("2026-02-23", "512"),
    ]:
        b.rate(day, rate)
    b.rate("2026-02-13", "505", PriceKind.BUY)
    b.rate("2026-02-13", "515", PriceKind.SELL)

    # Opening balances (never income).
    b.opening("2025-12-31", "bank_usd", "1000", "USD")
    b.opening("2025-12-31", "bank_crc", "500000", "CRC", book="1000")
    b.opening("2025-12-31", "card", "-200", "USD")
    b.opening("2025-12-31", "broker_cash", "500", "USD")
    # Salary.
    b.entry("2026-01-15", EntryType.INCOME, ("bank_usd", "3000", "USD"), ("salary", "-3000", "USD"))
    b.entry("2026-02-15", EntryType.INCOME, ("bank_usd", "3000", "USD"), ("salary", "-3000", "USD"))
    # Card purchases and a refund.
    b.entry(
        "2026-01-20", EntryType.STANDARD, ("consumption", "120", "USD"), ("card", "-120", "USD")
    )
    b.entry("2026-01-22", EntryType.STANDARD, ("consumption", "80", "USD"), ("card", "-80", "USD"))
    b.entry("2026-01-25", EntryType.STANDARD, ("card", "30", "USD"), ("consumption", "-30", "USD"))
    # Card repayment as a confirmed transfer (each leg against transfer clearing).
    b.entry(
        "2026-01-28",
        EntryType.TRANSFER,
        ("clearing_usd", "300", "USD"),
        ("bank_usd", "-300", "USD"),
    )
    b.entry(
        "2026-01-28", EntryType.TRANSFER, ("card", "300", "USD"), ("clearing_usd", "-300", "USD")
    )
    # Cross-currency transfer USD -> CRC (executed 510 CRC per USD; book amounts at that rate).
    b.entry(
        "2026-02-03",
        EntryType.TRANSFER,
        ("clearing_usd", "100", "USD"),
        ("bank_usd", "-100", "USD"),
    )
    b.entry(
        "2026-02-04",
        EntryType.TRANSFER,
        ("bank_crc", "51000", "CRC", "100"),
        ("clearing_crc", "-51000", "CRC", "-100"),
    )
    # Bank fee, taxes, investment income.
    b.entry("2026-02-05", EntryType.FEE, ("fees", "5", "USD"), ("bank_usd", "-5", "USD"))
    b.entry("2026-02-26", EntryType.STANDARD, ("taxes", "20", "USD"), ("bank_usd", "-20", "USD"))
    b.entry(
        "2026-02-25",
        EntryType.INCOME,
        ("broker_cash", "10", "USD"),
        ("invest_income", "-10", "USD"),
    )
    if with_suspense:
        b.entry(
            "2026-02-20",
            EntryType.STANDARD,
            ("suspense_usd", "50", "USD"),
            ("bank_usd", "-50", "USD"),
        )
    return b
