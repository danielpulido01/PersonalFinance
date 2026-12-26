"""Economic FIFO lots, realized and unrealized P&L (blueprint 6). Pure, no I/O.

FIFO is for **economic analytics only** (no tax claims) and runs within one account and
instrument, oldest lot first (ties: input order).

* **Commissions** are allocated to economics, not to the ledger (MVP ledger expenses them): a
  buy's lot cost is ``gross cost + buy commission``; a sale's net proceeds are
  ``gross proceeds - sell commission``. Lot cost is split pro rata by quantity, the slice that
  empties a lot takes exactly the cost that is left (no rounding drift).
* **Event-time FX**: every amount is translated into the reporting currency at the reference
  rate of the trade date (acquisition rate for cost, disposal rate for proceeds; commission at
  its own currency's rate). Unrealized P&L therefore includes currency effects.
* **Unknown basis is never fabricated**: a sale beyond the open lots (opening position not in
  the imported history) creates an unknown-cost slice; a missing trade-date FX rate makes the
  lot cost/proceeds unknown; a corporate action blocks the account/instrument from its date
  (disposals on/after it and the open position, even when no trade follows the action - the
  ledger does not post unsupported actions, so quantities still agree but the basis is stale).
  Any of those makes the affected realized/unrealized figure ``None`` (N/A) with a reason.

Realized P&L = net proceeds - allocated cost (incl. allocated buy commissions).
Unrealized P&L = current market value - remaining basis, both in the reporting currency; the
market value comes from the valuation (WI-16), and the valued quantity must equal the FIFO
remaining quantity, otherwise the position has unexplained units and is N/A.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Final, Literal

from app.market_data.fx import FxObservation
from app.portfolio.analytics.common import Status, divide, multiply, translate
from app.portfolio.lots import money_round
from app.portfolio.valuation import ValuationLine

FIFO_METHOD: Final = "fifo_economic_event_fx"
FIFO_DISCLOSURE: Final = (
    "Economic FIFO within account and instrument, commissions allocated to cost and proceeds, "
    "amounts translated at trade-date reference rates. Not a tax calculation."
)

# Reasons (stable codes).
UNKNOWN_LOT_BASIS: Final = "unknown_lot_basis"
OPENING_LOT_UNKNOWN: Final = "opening_lot_not_in_history"
TRADE_FX_MISSING: Final = "trade_fx_missing"
CORPORATE_ACTION: Final = "unsupported_corporate_action"
QUANTITY_MISMATCH: Final = "lot_quantity_mismatch"
MARKET_VALUE_MISSING: Final = "market_value_missing"

Key = tuple[uuid.UUID, uuid.UUID]  # (security account, instrument)


@dataclass(frozen=True, slots=True)
class TradeInput:
    id: uuid.UUID
    account_id: uuid.UUID  # broker security account
    instrument_id: uuid.UUID
    trade_date: date
    side: Literal["buy", "sell"]
    quantity: Decimal  # > 0 units
    gross_amount: Decimal  # >= 0: buy cost / sell proceeds before commission
    currency: str
    commission: Decimal = Decimal(0)  # cost (> 0); a rebate is negative
    commission_currency: str | None = None


@dataclass(slots=True)
class Lot:
    trade_id: uuid.UUID | None  # None: unknown opening lot
    acquired_date: date | None
    original_quantity: Decimal
    remaining_quantity: Decimal
    cost_remaining: Decimal | None  # reporting currency; None = unknown basis
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class DisposalSlice:
    lot_trade_id: uuid.UUID | None
    quantity: Decimal
    allocated_cost: Decimal | None


@dataclass(frozen=True, slots=True)
class Disposal:
    trade_id: uuid.UUID
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    trade_date: date
    quantity: Decimal
    net_proceeds: Decimal | None
    allocated_cost: Decimal | None
    slices: tuple[DisposalSlice, ...]
    reason: str | None = None

    @property
    def realized(self) -> Decimal | None:
        if self.net_proceeds is None or self.allocated_cost is None:
            return None
        return self.net_proceeds - self.allocated_cost


@dataclass(frozen=True, slots=True)
class OpenPosition:
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    quantity: Decimal
    basis: Decimal | None
    lots: tuple[Lot, ...]
    blocked: bool = False
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class FifoResult:
    disposals: tuple[Disposal, ...]
    positions: Mapping[Key, OpenPosition]
    fx_observation_ids: tuple[str, ...] = ()


def _reporting(
    amount: Decimal,
    currency: str,
    day: date,
    reporting_currency: str,
    fx: Sequence[FxObservation],
    stale_after_days: int,
    ids: list[str],
) -> Decimal | None:
    t = translate(amount, currency, reporting_currency, day, fx, stale_after_days=stale_after_days)
    ids.extend(t.observation_ids)
    return t.amount


def run_fifo(
    trades: Sequence[TradeInput],
    reporting_currency: str,
    fx: Sequence[FxObservation],
    *,
    blocked_from: Mapping[Key, date] | None = None,
    fx_stale_after_days: int = 5,
    end: date | None = None,
) -> FifoResult:
    """Replay ``trades`` (whole history up to the report end) into lots and disposals.

    ``blocked_from`` maps an account/instrument to its first corporate action; entries dated
    after ``end`` (when given) are ignored. Every remaining key is blocked for disposals on or
    after its date and for its open position, whether or not a trade follows the action.
    """
    blocked_from = {k: d for k, d in (blocked_from or {}).items() if end is None or d <= end}
    ids: list[str] = []
    lots: dict[Key, list[Lot]] = defaultdict(list)
    blocked: set[Key] = set(blocked_from)
    disposals: list[Disposal] = []
    ordered = sorted(enumerate(trades), key=lambda it: (it[1].trade_date, it[0]))
    for _, t in ordered:
        if t.quantity <= 0 or t.gross_amount < 0:
            raise ValueError("trade quantity must be positive and gross amount non-negative")
        key = (t.account_id, t.instrument_id)
        block_day = blocked_from.get(key)
        trade_blocked = block_day is not None and t.trade_date >= block_day
        gross = _reporting(
            t.gross_amount,
            t.currency,
            t.trade_date,
            reporting_currency,
            fx,
            fx_stale_after_days,
            ids,
        )
        commission: Decimal | None = Decimal(0)
        if t.commission != 0:
            commission = _reporting(
                t.commission,
                t.commission_currency or t.currency,
                t.trade_date,
                reporting_currency,
                fx,
                fx_stale_after_days,
                ids,
            )
        known = gross is not None and commission is not None
        if t.side == "buy":
            cost = (gross or Decimal(0)) + (commission or Decimal(0)) if known else None
            lots[key].append(
                Lot(
                    t.id,
                    t.trade_date,
                    t.quantity,
                    t.quantity,
                    cost,
                    None if known else TRADE_FX_MISSING,
                )
            )
            continue
        net = (gross or Decimal(0)) - (commission or Decimal(0)) if known else None
        slices, reason = _take(lots[key], t.quantity)
        if trade_blocked:
            reason = CORPORATE_ACTION
        elif not known:
            reason = TRADE_FX_MISSING
        allocated: Decimal | None = None
        if all(s.allocated_cost is not None for s in slices) and reason is None:
            allocated = sum((s.allocated_cost or Decimal(0) for s in slices), Decimal(0))
        disposals.append(
            Disposal(
                trade_id=t.id,
                account_id=t.account_id,
                instrument_id=t.instrument_id,
                trade_date=t.trade_date,
                quantity=t.quantity,
                net_proceeds=net,
                allocated_cost=allocated,
                slices=tuple(slices),
                reason=reason,
            )
        )
    positions: dict[Key, OpenPosition] = {}
    for key in sorted({*lots, *blocked}, key=lambda k: (str(k[0]), str(k[1]))):
        key_lots = lots.get(key, [])
        open_lots = tuple(lot for lot in key_lots if lot.remaining_quantity > 0)
        qty = sum((lot.remaining_quantity for lot in open_lots), Decimal(0))
        if qty == 0 and key not in blocked:
            continue
        unknown = next(
            (lot.reason or UNKNOWN_LOT_BASIS for lot in open_lots if lot.cost_remaining is None),
            None,
        )
        is_blocked = key in blocked
        basis = (
            None
            if unknown or is_blocked
            else sum((lot.cost_remaining or Decimal(0) for lot in open_lots), Decimal(0))
        )
        positions[key] = OpenPosition(
            key[0],
            key[1],
            qty,
            basis,
            open_lots,
            is_blocked,
            CORPORATE_ACTION if is_blocked else unknown,
        )
    return FifoResult(tuple(disposals), positions, tuple(sorted(set(ids))))


def _take(lots: list[Lot], quantity: Decimal) -> tuple[list[DisposalSlice], str | None]:
    left = quantity
    slices: list[DisposalSlice] = []
    reason: str | None = None
    for lot in lots:
        if left == 0:
            break
        if lot.remaining_quantity <= 0:
            continue
        take = min(left, lot.remaining_quantity)
        cost: Decimal | None
        if lot.cost_remaining is None:
            cost = None
            reason = reason or lot.reason or UNKNOWN_LOT_BASIS
        elif take == lot.remaining_quantity:
            cost = lot.cost_remaining
        else:
            cost = money_round(divide(multiply(lot.cost_remaining, take), lot.remaining_quantity))
        if lot.cost_remaining is not None and cost is not None:
            lot.cost_remaining -= cost
        lot.remaining_quantity -= take
        slices.append(DisposalSlice(lot.trade_id, take, cost))
        left -= take
    if left > 0:
        # Sold more than the imported history holds: the opening lot's basis is unknown.
        slices.append(DisposalSlice(None, left, None))
        reason = reason or OPENING_LOT_UNKNOWN
    return slices, reason


@dataclass(frozen=True, slots=True)
class RealizedSummary:
    status: Status
    value: Decimal | None
    known_value: Decimal
    disposals: tuple[Disposal, ...]
    method: str = FIFO_METHOD
    reason: str | None = None

    @property
    def disposals_known(self) -> int:
        return sum(1 for d in self.disposals if d.realized is not None)


def realized_pnl(result: FifoResult, start: date, end: date) -> RealizedSummary:
    """Realized P&L of disposals traded in ``(start, end]``; N/A if any disposal is N/A."""
    inside = tuple(d for d in result.disposals if start < d.trade_date <= end)
    known = sum((d.realized for d in inside if d.realized is not None), Decimal(0))
    na = next((d.reason or UNKNOWN_LOT_BASIS for d in inside if d.realized is None), None)
    if na is not None:
        return RealizedSummary("unavailable", None, known, inside, reason=na)
    return RealizedSummary("available", known, known, inside)


@dataclass(frozen=True, slots=True)
class UnrealizedItem:
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    symbol: str | None
    quantity: Decimal | None  # valued quantity
    lot_quantity: Decimal  # FIFO remaining quantity
    market_value: Decimal | None
    basis: Decimal | None
    unrealized: Decimal | None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class UnrealizedSummary:
    status: Status
    value: Decimal | None
    known_value: Decimal
    items: tuple[UnrealizedItem, ...] = field(default=())
    method: str = FIFO_METHOD
    reason: str | None = None


def unrealized_pnl(result: FifoResult, lines: Sequence[ValuationLine]) -> UnrealizedSummary:
    """Unrealized P&L of every valued security line and every open FIFO position."""
    items: list[UnrealizedItem] = []
    seen: set[Key] = set()
    for line in lines:
        if line.kind != "security" or line.instrument_id is None:
            continue
        key = (line.account_id, line.instrument_id)
        seen.add(key)
        pos = result.positions.get(key)
        lot_qty = pos.quantity if pos else Decimal(0)
        basis = pos.basis if pos else None
        reason: str | None = None
        if pos is not None and pos.reason is not None:
            reason = pos.reason
        elif line.quantity is None or line.quantity != lot_qty:
            reason = OPENING_LOT_UNKNOWN if (line.quantity or 0) > lot_qty else QUANTITY_MISMATCH
        elif line.reporting_value is None:
            reason = MARKET_VALUE_MISSING
        unrealized = (
            line.reporting_value - basis
            if reason is None and line.reporting_value is not None and basis is not None
            else None
        )
        items.append(
            UnrealizedItem(
                line.account_id,
                line.instrument_id,
                line.symbol,
                line.quantity,
                lot_qty,
                line.reporting_value,
                basis,
                unrealized,
                reason,
            )
        )
    for key, pos in sorted(result.positions.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
        if key in seen or pos.quantity == 0:
            continue
        # FIFO holds units the valuation does not: quantities disagree.
        items.append(
            UnrealizedItem(
                key[0], key[1], None, None, pos.quantity, None, pos.basis, None, QUANTITY_MISMATCH
            )
        )
    known = sum((i.unrealized for i in items if i.unrealized is not None), Decimal(0))
    na = next((i.reason for i in items if i.unrealized is None), None)
    if na is not None:
        return UnrealizedSummary("unavailable", None, known, tuple(items), reason=na)
    return UnrealizedSummary("available", known, known, tuple(items))
