"""Net worth hook for brokerage holdings (blueprint 6 "Net worth"; consumed by WI-11).

Net worth = external asset balances + brokerage market values + signed liabilities, all
converted as of the same date. To avoid double counting:

* ``broker_security`` accounts are **carrying** accounts (cost in the ledger). They are excluded
  from the balance sum; their holdings enter at market value from the valuation
  (:mod:`app.portfolio.valuation`).
* ``broker_cash`` accounts are valued **once**, as cash lines of the same valuation; they are
  excluded from the balance sum too.

:func:`brokerage_component` is the hook WI-11 plugs into its net worth report;
:func:`compute_net_worth` is a minimal as-of net worth over posted ledger balances that uses it
(TODO(WI-11): opening-anchor completeness, liabilities detail, report contract and API).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.money import decimal_to_str
from app.ledger import queries
from app.ledger.enums import AccountSubtype, AccountType
from app.ledger.models import Account
from app.market_data.fx_store import FxWindow, load_reference_fx
from app.market_data.reference_fx import ReferenceFx
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy
from app.portfolio.valuation import ValuationResult
from app.portfolio.valuation_service import compute_valuation

#: Subtypes whose ledger balances never enter net worth directly (valued by the valuation).
BROKERAGE_SUBTYPES: Final = frozenset({AccountSubtype.BROKER_SECURITY, AccountSubtype.BROKER_CASH})
CALCULATION_VERSION: Final = "net-worth-v0"


@dataclass(frozen=True)
class BrokerageComponent:
    valuation: ValuationResult
    #: Carrying (cost) accounts the net worth must exclude.
    excluded_account_ids: frozenset[uuid.UUID]
    #: Broker cash accounts already counted by the valuation.
    cash_account_ids: frozenset[uuid.UUID]

    @property
    def known_value(self) -> Decimal:
        return self.valuation.known_total

    @property
    def complete(self) -> bool:
        return self.valuation.complete


def brokerage_component(
    session: Session,
    ws: uuid.UUID,
    as_of: date,
    currency: str,
    *,
    stale: StalenessPolicy = DEFAULT_STALENESS,
) -> BrokerageComponent:
    valuation = compute_valuation(session, ws, as_of, currency, stale=stale)
    accounts = session.execute(
        select(Account.id, Account.subtype).where(
            Account.workspace_id == ws, Account.subtype.in_(list(BROKERAGE_SUBTYPES))
        )
    ).all()
    return BrokerageComponent(
        valuation=valuation,
        excluded_account_ids=frozenset(
            a for a, s in accounts if s == AccountSubtype.BROKER_SECURITY
        ),
        cash_account_ids=frozenset(a for a, s in accounts if s == AccountSubtype.BROKER_CASH),
    )


@dataclass(frozen=True)
class NetWorthItem:
    kind: Literal["account"]
    native_value: Decimal | None
    native_currency: str | None
    value: Decimal | None
    account_id: uuid.UUID | None = None
    quality_reason: str | None = None


@dataclass(frozen=True)
class NetWorthResult:
    as_of: date
    report_currency: str
    items: Sequence[NetWorthItem]
    brokerage: BrokerageComponent
    missing_inputs: Sequence[dict[str, Any]] = field(default_factory=tuple)

    @property
    def complete(self) -> bool:
        return self.brokerage.complete and all(i.value is not None for i in self.items)

    @property
    def known_total(self) -> Decimal:
        own = sum((i.value for i in self.items if i.value is not None), Decimal(0))
        return own + self.brokerage.known_value

    @property
    def total(self) -> Decimal | None:
        """``None`` when partial: a partial sum is never presented as net worth."""
        return self.known_total if self.complete else None

    def coverage(self) -> dict[str, Any]:
        return {
            "calculation_version": CALCULATION_VERSION,
            "status": "complete" if self.complete else "partial",
            "known_total": decimal_to_str(self.known_total),
            "total": decimal_to_str(self.total) if self.total is not None else None,
            "brokerage_input_manifest_hash": self.brokerage.valuation.input_manifest_hash,
            "missing_inputs": [
                *self.missing_inputs,
                *self.brokerage.valuation.missing_inputs,
            ],
        }


def compute_net_worth(
    session: Session, ws: uuid.UUID, as_of: date, currency: str
) -> NetWorthResult:
    """Asset and liability balances (excluding brokerage subtypes) + brokerage market value."""
    brokerage = brokerage_component(session, ws, as_of, currency)
    accounts = {
        a.id: a
        for a in session.scalars(
            select(Account).where(
                Account.workspace_id == ws,
                Account.type.in_([AccountType.ASSET, AccountType.LIABILITY]),
                Account.subtype.not_in(list(BROKERAGE_SUBTYPES)),
            )
        ).all()
    }
    balances = queries.balances(session, ws, accounts, through=as_of)
    native_currencies = {a.currency for a in accounts.values() if a.currency}
    fx = ReferenceFx(
        load_reference_fx(session, native_currencies, currency, as_of, window=FxWindow.AS_OF)
    )
    items: list[NetWorthItem] = []
    missing: list[dict[str, Any]] = []
    for account_id in sorted(balances, key=str):
        native = balances[account_id]
        ccy = accounts[account_id].currency
        if native == 0:
            continue
        if ccy is None:  # pragma: no cover - asset/liability accounts are denominated
            items.append(NetWorthItem("account", native, None, None, account_id, "no_currency"))
            continue
        result = fx.convert(native, ccy, currency, as_of)
        if result.missing is not None:
            missing.append(
                {
                    "kind": "fx",
                    "pair": result.pair,
                    "as_of": as_of.isoformat(),
                    "reason": str(result.missing),
                }
            )
            items.append(NetWorthItem("account", native, ccy, None, account_id, "fx_missing"))
            continue
        quality = "fx_stale" if result.is_stale else None
        items.append(NetWorthItem("account", native, ccy, result.amount, account_id, quality))
    return NetWorthResult(as_of, currency, items, brokerage, tuple(missing))
