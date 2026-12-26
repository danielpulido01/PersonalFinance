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
  carrying value. When a :class:`MarketValueSource` supplies market values for the account
  they replace it; otherwise the item is ``market_value_unavailable`` and the total partial.
  Broker cash is a normal cash account and is counted once. TODO(WI-16): plug the valuation
  service in as a ``MarketValueSource`` (and reuse ``_balances`` for carrying value there
  instead of rescanning postings per marked account).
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
    """Marked-to-market value of a brokerage security account (from WI-16 valuations)."""

    account_id: uuid.UUID
    value: Decimal
    currency: str
    price_date: date
    price_ids: tuple[uuid.UUID, ...] = ()
    stale: bool = False


class MarketValueSource(Protocol):
    def market_values(self, as_of: date) -> Sequence[MarketValue]: ...


class NoMarketValues:
    """Default until WI-16 valuations exist: no market values known."""

    def market_values(self, as_of: date) -> Sequence[MarketValue]:
        return ()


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
        description="Ledger-signed balance (or market value) in ``currency``; null if unknown."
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
    price_date: date | None = None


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


def net_worth_report(
    snapshot: FinanceSnapshot,
    *,
    as_of: date,
    report_currency: str,
    market_values: MarketValueSource | None = None,
) -> NetWorthReport:
    fx = PresentationFx(snapshot.fx, snapshot.stale_after_days)
    marks: dict[uuid.UUID, list[MarketValue]] = {}
    for mv in (market_values or NoMarketValues()).market_values(as_of):
        marks.setdefault(mv.account_id, []).append(mv)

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
            if account.id in marks:
                continue  # replaced by market value items below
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

    for account_id, values in sorted(marks.items(), key=lambda kv: str(kv[0])):
        marked = snapshot.accounts.get(account_id)
        if marked is None:
            continue
        used_accounts.add(account_id)
        carrying = sum(
            (
                p.amount_native
                for p in snapshot.postings
                if p.account_id == account_id and p.effective_date <= as_of
            ),
            Decimal(0),
        )
        for mv in values:
            price_ids.update(str(i) for i in mv.price_ids)
            conv = fx.amount(mv.value, mv.currency, report_currency, as_of)
            quality = conv.quality
            if conv.value is not None and mv.stale:
                quality = Quality.STALE_FX if quality is Quality.OK else quality
            if conv.value is None or quality is Quality.STALE_FX:
                missing.append(
                    MissingInput(
                        kind="fx_rate" if conv.value is None else "market_value",
                        reason=conv.reason or "stale",
                        account_id=account_id,
                        currency_pair=conv.pair,
                        date=as_of,
                        rate_date=conv.rate_date,
                    )
                )
            items.append(
                NetWorthItem(
                    account_id=account_id,
                    account_label=marked.label,
                    account_type=marked.type,
                    account_subtype=marked.subtype,
                    section="investments",
                    currency=mv.currency,
                    native_balance=mv.value,
                    movement_sum=carrying,
                    carrying_value=carrying,
                    reporting_value=conv.value,
                    included_in_total=conv.value is not None,
                    quality=quality,
                    reason=conv.reason,
                    posting_count=0,
                    last_posting_date=None,
                    rate_ids=list(conv.rate_ids),
                    rate_date=conv.rate_date,
                    price_ids=sorted(mv.price_ids),
                    price_date=mv.price_date,
                )
            )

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
            extra={**snapshot.extra_manifest, "prices": ",".join(sorted(price_ids))},
        ),
        totals=built,
        items=items,
    )
