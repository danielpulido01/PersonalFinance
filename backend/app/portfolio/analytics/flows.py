"""Portfolio external flows (blueprint 6 "Portfolio external flows"). Pure, no I/O.

The **portfolio boundary** is the set of broker cash and broker security accounts. A posted
journal entry is classified by the *other* side of its portfolio legs:

* counter legs only on income/expense accounts (dividends, interest, withholding tax, fees,
  realized gain/loss) or none at all (trades, FX conversions between broker cash accounts) ->
  **internal**: the money never crossed the boundary, so it is part of the return, not a flow;
* any counter leg on a balance-sheet account outside the portfolio (bank cash, transfer
  clearing/suspense, opening equity, liabilities) -> **external flow**. A household transfer
  bank -> broker is internal for household cash flow but an external portfolio contribution.

The flow amount is the net of the entry's broker *cash* legs (positive = contribution into
the portfolio, negative = withdrawal), translated at the reference rate of the flow date. A
security leg in an external entry is an in-kind transfer: its value is not known from the
ledger (carrying cost is not market value), so the flow is ``in_kind_transfer_unsupported``
and its amount is unknown (``None``), never zero.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Final, Literal

from app.market_data.fx import FxObservation
from app.portfolio.analytics.common import translate

LegRole = Literal["portfolio_cash", "portfolio_security", "balance_sheet", "income_expense"]

FLOW_FX_MISSING: Final = "fx_missing"
FLOW_IN_KIND: Final = "in_kind_transfer_unsupported"


@dataclass(frozen=True, slots=True)
class EntryLeg:
    account_id: uuid.UUID
    role: LegRole
    currency: str
    amount: Decimal  # signed native, debit-positive


@dataclass(frozen=True, slots=True)
class EntryLegs:
    """All postings of one counted (posted or reversed) journal entry."""

    entry_id: uuid.UUID
    effective_date: date
    legs: Sequence[EntryLeg]


@dataclass(frozen=True, slots=True)
class ExternalFlow:
    entry_id: uuid.UUID
    flow_date: date
    #: Net broker cash change per native currency (+ into the portfolio).
    native: tuple[tuple[str, Decimal], ...]
    #: In the reporting currency at the flow-date reference rate; ``None`` when unknown.
    amount: Decimal | None
    reason: str | None = None
    fx_stale: bool = False
    fx_observation_ids: tuple[str, ...] = ()

    @property
    def direction(self) -> Literal["contribution", "withdrawal", "unknown"]:
        if self.amount is None:
            return "unknown"
        return "contribution" if self.amount > 0 else "withdrawal"


def is_external(entry: EntryLegs) -> bool:
    # MVP: any balance-sheet counterparty is external, including a liability such as a margin
    # loan (borrowing into the broker counts as a contribution). Leverage is rejected
    # elsewhere in the MVP, so this is acceptable until margin accounts are modelled.
    roles = {leg.role for leg in entry.legs}
    touches = bool(roles & {"portfolio_cash", "portfolio_security"})
    return touches and "balance_sheet" in roles


def classify_flows(
    entries: Sequence[EntryLegs],
    reporting_currency: str,
    fx: Sequence[FxObservation],
    *,
    fx_stale_after_days: int,
) -> list[ExternalFlow]:
    """External flows of ``entries`` (internal entries and zero-net entries are dropped)."""
    flows: list[ExternalFlow] = []
    for entry in sorted(entries, key=lambda e: (e.effective_date, str(e.entry_id))):
        if not is_external(entry):
            continue
        per_ccy: dict[str, Decimal] = defaultdict(Decimal)
        for leg in entry.legs:
            if leg.role == "portfolio_cash":
                per_ccy[leg.currency] += leg.amount
        native = tuple(sorted((c, a) for c, a in per_ccy.items() if a != 0))
        in_kind = any(leg.role == "portfolio_security" for leg in entry.legs)
        if in_kind:
            flows.append(
                ExternalFlow(entry.entry_id, entry.effective_date, native, None, FLOW_IN_KIND)
            )
            continue
        if not native:
            continue
        total = Decimal(0)
        stale = False
        ids: list[str] = []
        missing = False
        for ccy, amount in native:
            t = translate(
                amount,
                ccy,
                reporting_currency,
                entry.effective_date,
                fx,
                stale_after_days=fx_stale_after_days,
            )
            if t.amount is None:
                missing = True
                continue
            total += t.amount
            stale = stale or t.stale
            ids += t.observation_ids
        flows.append(
            ExternalFlow(
                entry.entry_id,
                entry.effective_date,
                native,
                None if missing else total,
                FLOW_FX_MISSING if missing else None,
                stale,
                tuple(ids),
            )
        )
    return flows


@dataclass(frozen=True, slots=True)
class FlowSummary:
    contributions: Decimal | None
    withdrawals: Decimal | None  # negative (money out)
    net: Decimal | None
    count: int
    unknown: int


def summarize_flows(flows: Sequence[ExternalFlow]) -> FlowSummary:
    """Net deposits less withdrawals; every total is ``None`` if any flow is unknown."""
    unknown = sum(1 for f in flows if f.amount is None)
    if unknown:
        return FlowSummary(None, None, None, len(flows), unknown)
    amounts = [f.amount for f in flows if f.amount is not None]
    contrib = sum((a for a in amounts if a > 0), Decimal(0))
    withdraw = sum((a for a in amounts if a < 0), Decimal(0))
    return FlowSummary(contrib, withdraw, contrib + withdraw, len(flows), 0)


def flows_by_date(flows: Sequence[ExternalFlow]) -> dict[date, Decimal | None]:
    """Net flow per date (``None`` for a date with any unknown flow)."""
    out: dict[date, Decimal | None] = {}
    for f in flows:
        if f.flow_date in out and out[f.flow_date] is None:
            continue
        if f.amount is None:
            out[f.flow_date] = None
        else:
            out[f.flow_date] = (out.get(f.flow_date) or Decimal(0)) + f.amount
    return out
