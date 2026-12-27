"""Net worth and balances as of a date (blueprint section 6: cash balance, net worth, debts).

* **Balance** of each asset/liability account (per currency) = sum of its postings with
  ``effective_date <= as_of`` (posted entries plus reversed originals and their reversals, so
  corrections net out). Ledger sign: assets positive, liabilities owed negative.
* **Opening anchor:** cash-like accounts (checking, savings, cash, credit card, loan, broker
  cash) need a booked opening balance on or before ``as_of`` (the reconciled anchor written by
  WI-08 or entered by the owner). Without it the movement sum is shown but the balance is
  ``missing_opening_balance``: ``reporting_value`` is null and the total is partial.
  The anchor is tracked per (account, currency), so a multi-currency cash account needs an
  opening balance per currency. An account with no postings at all through ``as_of`` (no
  opening, no activity) has no balance row and is omitted rather than flagged. A reversed
  (corrected) opening entry is never reported as the anchor.
* **Conversion:** native balance x reference rate as of ``as_of`` (latest observation on or
  before; stale labeled; missing -> null + reason, never zero).
* **Brokerage:** security carrying accounts (``broker_security``) are never added at ledger
  carrying value. The holdings supplied by a :class:`MarketValueSource` (the portfolio
  valuation, :mod:`app.portfolio.market_values`) replace it, as one item per account and price
  currency. A holding without a price is a ``market_value`` missing input and never 0: the item
  keeps the sum of the priced ones, or null without any, and is ``market_value_unavailable``. A
  stale price is used and labeled ``stale_price``. Both make the total partial.
  An account the source has no holding for is worth 0 when its carrying value is 0 too (all
  was sold); otherwise its cost is unexplained and it is ``market_value_unavailable``.
  Broker cash is a normal cash account and is counted once, at its ledger balance.
* **Suspense** balances (uncategorized counter legs) are included so the total stays
  consistent with the ledger, but flagged ``unreconciled`` and make the report partial.
  **Transfer clearing** balances (money in transit between confirmed legs) are included and
  labeled ``in_transit``.
* ``net_worth`` = assets + signed liabilities; ``debts`` = signed liabilities (<= 0 when owed).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from pydantic import BaseModel, Field

from app.core.money import DecimalStr
from app.finance.conversion import PresentationFx
from app.finance.envelope import (
    MissingInput,
    Quality,
    ReportEnvelope,
    ReportStatus,
    TotalBuilder,
    combine,
    manifest_hash,
)
from app.finance.inputs import AccountRef, FinanceSnapshot
from app.ledger.enums import AccountSubtype, AccountType, EntryType

ANCHORED_SUBTYPES = frozenset(
    {
        AccountSubtype.CHECKING,
        AccountSubtype.SAVINGS,
        AccountSubtype.CASH,
        AccountSubtype.CREDIT_CARD,
        AccountSubtype.LOAN,
        AccountSubtype.BROKER_CASH,
    }
)
CASH_SUBTYPES = frozenset(
    {
        AccountSubtype.CHECKING,
        AccountSubtype.SAVINGS,
        AccountSubtype.CASH,
        AccountSubtype.BROKER_CASH,
    }
)


@dataclass(frozen=True, slots=True)
class MarketValue:
    """Market value of one holding in a brokerage security account.

    ``value`` is ``None`` when the holding has no usable price; ``reason`` then says why.
    """

    account_id: uuid.UUID
    value: Decimal | None
    currency: str
    price_date: date | None = None
    price_ids: tuple[uuid.UUID, ...] = ()
    stale: bool = False
    instrument_id: uuid.UUID | None = None
    symbol: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if (self.value is None) != (self.reason is not None):
            raise ValueError("a market value needs either a value or a reason")


class MarketValueSource(Protocol):
    @property
    def manifest_hash(self) -> str:
        """Identifies the inputs behind the values (part of the report's manifest)."""
        ...

    def market_values(self, as_of: date) -> Sequence[MarketValue]:
        """Every holding on ``as_of``, including those without a price."""
        ...


class NetWorthItem(BaseModel):
    account_id: uuid.UUID
    account_label: str
    account_type: str
    account_subtype: str
    section: str = Field(
        description="cash / investments / other_assets / liabilities / in_transit / unreconciled"
    )
    currency: str
    native_balance: DecimalStr | None = Field(
        description="Ledger-signed balance (or market value) in ``currency``; null if unknown. "
        "With some holdings unpriced it is the value of the priced ones."
    )
    movement_sum: DecimalStr = Field(description="Sum of ledger postings through as_of.")
    carrying_value: DecimalStr | None = Field(
        default=None, description="Ledger carrying value of securities (never added)."
    )
    reporting_value: DecimalStr | None = Field(description="In report currency; null if unknown.")
    included_in_total: bool
    quality: Quality
    reason: str | None = None
    opening_anchor_entry_id: uuid.UUID | None = None
    opening_anchor_date: date | None = None
    posting_count: int
    last_posting_date: date | None
    rate_ids: list[uuid.UUID]
    rate_date: date | None = None
    price_ids: list[uuid.UUID] = Field(default_factory=list)
    price_date: date | None = Field(
        default=None, description="Date of the oldest price in the market value."
    )


class NetWorthReport(ReportEnvelope):
    items: list[NetWorthItem]


@dataclass
class _Balance:
    account: AccountRef
    currency: str
    total: Decimal = Decimal(0)
    count: int = 0
    last: date | None = None
    anchors: int = 0
    anchor_entry: uuid.UUID | None = None
    anchor_date: date | None = None
    posting_ids: list[uuid.UUID] = field(default_factory=list)


def _section(account: AccountRef) -> str:
    if account.subtype == AccountSubtype.SUSPENSE:
        return "unreconciled"
    if account.subtype == AccountSubtype.TRANSFER_CLEARING:
        return "in_transit"
    if account.type == AccountType.LIABILITY:
        return "liabilities"
    if account.subtype == AccountSubtype.BROKER_SECURITY:
        return "investments"
    if account.subtype in CASH_SUBTYPES:
        return "cash"
    return "other_assets"


def _balances(snapshot: FinanceSnapshot, as_of: date) -> list[_Balance]:
    out: dict[tuple[uuid.UUID, str], _Balance] = {}
    reversed_entries = {
        p.reverses_entry_id
        for p in snapshot.postings
        if p.reverses_entry_id is not None and p.effective_date <= as_of
    }
    for p in snapshot.postings:
        if p.effective_date > as_of:
            continue
        account = snapshot.accounts[p.account_id]
        if account.type not in (AccountType.ASSET, AccountType.LIABILITY):
            continue
        bal = out.get((account.id, p.currency))
        if bal is None:
            bal = out[(account.id, p.currency)] = _Balance(account, p.currency)
        bal.total += p.amount_native
        bal.count += 1
        bal.posting_ids.append(p.posting_id)
        bal.last = p.effective_date if bal.last is None else max(bal.last, p.effective_date)
        if p.entry_kind == EntryType.OPENING_BALANCE:
            bal.anchors += -1 if p.is_reversal else 1
            if (
                not p.is_reversal
                and p.entry_id not in reversed_entries
                and (bal.anchor_date is None or p.effective_date >= bal.anchor_date)
            ):
                bal.anchor_entry, bal.anchor_date = p.entry_id, p.effective_date
    return sorted(out.values(), key=lambda b: (_section(b.account), b.account.label, b.currency))


def _mark_key(key: tuple[uuid.UUID, str]) -> tuple[str, str]:
    return str(key[0]), key[1]


def _investment_item(
    account: AccountRef,
    currency: str,
    held: Sequence[MarketValue],
    balances: Sequence[_Balance],
    fx: PresentationFx,
    report_currency: str,
    as_of: date,
) -> tuple[NetWorthItem, list[MissingInput]]:
    """The holdings of one account priced in one currency, and what is missing or stale."""
    priced = [(mv, mv.value) for mv in held if mv.value is not None]
    # One currency and one date, so every holding gets the same rate; converting each one keeps
    # the sum equal to the portfolio valuation, which rounds per holding.
    converted = [fx.amount(value, currency, report_currency, as_of) for _, value in priced]
    amounts = [c.value for c in converted if c.value is not None]
    fx_known = len(amounts) == len(converted)
    fx_gap = next((c for c in converted if c.quality is not Quality.OK), None)
    unpriced = [mv for mv in held if mv.value is None]
    stale = [mv for mv, _ in priced if mv.stale]

    missing = [
        MissingInput(
            kind="market_value",
            reason=mv.reason or Quality.STALE_PRICE.value,
            account_id=account.id,
            date=as_of,
            instrument_id=mv.instrument_id,
            symbol=mv.symbol,
            price_date=mv.price_date,
        )
        for mv in (*unpriced, *stale)
    ]
    if fx_gap is not None:
        missing.append(
            MissingInput(
                kind="fx_rate",
                reason=fx_gap.reason or "missing",
                account_id=account.id,
                currency_pair=fx_gap.pair,
                date=as_of,
                rate_date=fx_gap.rate_date,
            )
        )

    quality, reason = Quality.OK, None
    if fx_gap is not None and not fx_known:
        quality, reason = fx_gap.quality, fx_gap.reason
    elif unpriced:
        quality = Quality.MARKET_VALUE_UNAVAILABLE
        reason = "some_holdings_unpriced" if priced else quality.value
    elif stale:
        quality, reason = Quality.STALE_PRICE, Quality.STALE_PRICE.value
    elif fx_gap is not None:
        quality, reason = fx_gap.quality, fx_gap.reason

    value = sum(amounts, Decimal(0)) if priced and fx_known else None
    cost = sum((b.total for b in balances), Decimal(0))
    return NetWorthItem(
        account_id=account.id,
        account_label=account.label,
        account_type=account.type,
        account_subtype=account.subtype,
        section=_section(account),
        currency=currency,
        native_balance=sum((v for _, v in priced), Decimal(0)) if priced else None,
        movement_sum=cost,
        carrying_value=cost,
        reporting_value=value,
        included_in_total=value is not None,
        quality=quality,
        reason=reason,
        posting_count=sum(b.count for b in balances),
        last_posting_date=max((b.last for b in balances if b.last), default=None),
        rate_ids=sorted({r for c in converted for r in c.rate_ids}),
        rate_date=next((c.rate_date for c in converted), None),
        price_ids=sorted({i for mv in held for i in mv.price_ids}),
        price_date=min((mv.price_date for mv, _ in priced if mv.price_date), default=None),
    ), missing


def net_worth_report(
    snapshot: FinanceSnapshot,
    *,
    as_of: date,
    report_currency: str,
    market_values: MarketValueSource | None = None,
) -> NetWorthReport:
    fx = PresentationFx(snapshot.fx, snapshot.stale_after_days)
    marks: dict[tuple[uuid.UUID, str], list[MarketValue]] = {}
    for mv in market_values.market_values(as_of) if market_values else ():
        marks.setdefault((mv.account_id, mv.currency), []).append(mv)
    marked_accounts = {account_id for account_id, _ in marks}
    carrying: dict[uuid.UUID, list[_Balance]] = {}

    items: list[NetWorthItem] = []
    missing: list[MissingInput] = []
    used_postings: list[uuid.UUID] = []
    used_accounts: set[uuid.UUID] = set()
    price_ids: set[str] = set()
    for bal in _balances(snapshot, as_of):
        account = bal.account
        used_postings += bal.posting_ids
        used_accounts.add(account.id)
        section = _section(account)
        anchored = bal.anchors > 0
        base: dict[str, Any] = {
            "account_id": account.id,
            "account_label": account.label,
            "account_type": account.type,
            "account_subtype": account.subtype,
            "section": section,
            "movement_sum": bal.total,
            "posting_count": bal.count,
            "last_posting_date": bal.last,
            "opening_anchor_entry_id": bal.anchor_entry if anchored else None,
            "opening_anchor_date": bal.anchor_date if anchored else None,
        }
        if account.subtype == AccountSubtype.BROKER_SECURITY:
            if account.id in marked_accounts:
                carrying.setdefault(account.id, []).append(bal)
                continue  # replaced by market value items below
            if market_values is not None and bal.total == 0:
                items.append(
                    NetWorthItem(
                        **base,
                        currency=bal.currency,
                        native_balance=Decimal(0),
                        carrying_value=Decimal(0),
                        reporting_value=Decimal(0),
                        included_in_total=True,
                        quality=Quality.OK,
                        rate_ids=[],
                    )
                )
                continue
            items.append(
                NetWorthItem(
                    **base,
                    currency=bal.currency,
                    native_balance=None,
                    carrying_value=bal.total,
                    reporting_value=None,
                    included_in_total=False,
                    quality=Quality.MARKET_VALUE_UNAVAILABLE,
                    reason="market_value_unavailable",
                    rate_ids=[],
                )
            )
            missing.append(
                MissingInput(
                    kind="market_value",
                    reason="market_value_unavailable",
                    account_id=account.id,
                    date=as_of,
                )
            )
            continue
        if account.subtype in ANCHORED_SUBTYPES and not anchored:
            items.append(
                NetWorthItem(
                    **base,
                    currency=bal.currency,
                    native_balance=None,
                    reporting_value=None,
                    included_in_total=False,
                    quality=Quality.MISSING_OPENING_BALANCE,
                    reason="missing_opening_balance",
                    rate_ids=[],
                )
            )
            missing.append(
                MissingInput(
                    kind="opening_balance",
                    reason="missing_opening_balance",
                    account_id=account.id,
                    date=as_of,
                )
            )
            continue
        conv = fx.amount(bal.total, bal.currency, report_currency, as_of)
        quality = conv.quality
        reason = conv.reason
        if conv.value is not None:
            if section == "unreconciled" and bal.total != 0:
                quality, reason = Quality.UNRECONCILED, "suspense_unreconciled"
                missing.append(
                    MissingInput(
                        kind="classification",
                        reason="suspense_unreconciled",
                        account_id=account.id,
                        date=as_of,
                    )
                )
            elif section == "in_transit" and bal.total != 0 and quality is Quality.OK:
                quality, reason = Quality.IN_TRANSIT, "transfer_in_transit"
        if conv.value is None or conv.quality is Quality.STALE_FX:
            missing.append(
                MissingInput(
                    kind="fx_rate",
                    reason=conv.reason or "missing",
                    account_id=account.id,
                    currency_pair=conv.pair,
                    date=as_of,
                    rate_date=conv.rate_date,
                )
            )
        items.append(
            NetWorthItem(
                **base,
                currency=bal.currency,
                native_balance=bal.total,
                reporting_value=conv.value,
                included_in_total=conv.value is not None,
                quality=quality,
                reason=reason,
                rate_ids=list(conv.rate_ids),
                rate_date=conv.rate_date,
            )
        )

    for (account_id, currency), held in sorted(marks.items(), key=lambda kv: _mark_key(kv[0])):
        marked = snapshot.accounts[account_id]
        used_accounts.add(account_id)
        for mv in held:
            price_ids.update(str(i) for i in mv.price_ids)
        item, gaps = _investment_item(
            marked, currency, held, carrying.get(account_id, []), fx, report_currency, as_of
        )
        items.append(item)
        missing += gaps

    totals = {k: TotalBuilder() for k in ("assets", "liabilities", "cash", "investments")}
    for item in items:
        is_liability = item.account_type == AccountType.LIABILITY
        flag = Quality.UNRECONCILED if item.quality is Quality.UNRECONCILED else item.quality
        value = item.reporting_value if item.included_in_total else None
        totals["liabilities" if is_liability else "assets"].add(value, quality=flag)
        if item.section in ("cash", "investments"):
            totals[item.section].add(value, quality=flag)
    built = {k: b.total() for k, b in totals.items()}
    built["net_worth"] = combine((1, built["assets"]), (1, built["liabilities"]))
    built["debts"] = built["liabilities"]
    partial = bool(missing)
    rate_ids = {r for i in items for r in i.rate_ids}
    counts = {q.value: sum(1 for i in items if i.quality is q) for q in Quality}
    return NetWorthReport(
        report="net_worth",
        as_of=as_of,
        report_currency=report_currency,
        status=ReportStatus.PARTIAL if partial else ReportStatus.COMPLETE,
        data_coverage={
            "status": "partial" if partial else "complete",
            "accounts": len({i.account_id for i in items}),
            "items": len(items),
            "items_in_total": sum(1 for i in items if i.included_in_total),
            **{f"items_{k}": v for k, v in counts.items() if v},
            "stale_after_days": snapshot.stale_after_days,
        },
        missing_inputs=missing,
        input_manifest_hash=manifest_hash(
            report="net_worth",
            params={
                "as_of": as_of.isoformat(),
                "report_currency": report_currency,
                "book_currency": snapshot.book_currency,
                "stale_after_days": str(snapshot.stale_after_days),
            },
            posting_ids=used_postings,
            account_ids=used_accounts,
            rate_ids=rate_ids,
            extra={
                **snapshot.extra_manifest,
                "prices": ",".join(sorted(price_ids)),
                **({"market_values": market_values.manifest_hash} if market_values else {}),
            },
        ),
        totals=built,
        items=items,
    )
