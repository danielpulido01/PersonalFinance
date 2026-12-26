"""Pure portfolio valuation (blueprint 6 "Market value", 5.2 as-of rules). No I/O.

``market value = quantity x unadjusted dated quote x FX to the reporting currency``.

Inputs are gathered by :mod:`app.portfolio.valuation_service`; this module decides values,
quality flags, coverage and the input manifest hash, so a run is reproducible from its inputs.

Policy ``valuation-v1``
-----------------------
* **Quantity** (per broker security account and instrument; gathered by the service): the
  latest broker position snapshot dated ``<= as_of`` is the anchor and posted ledger quantity
  movements after the snapshot date roll it forward (``quantity_source`` ``snapshot`` /
  ``snapshot_rollforward``). Without a snapshot the posted ledger quantity is used
  (``ledger``) and flagged ``quantity_unverified``. When the ledger quantity on the snapshot
  date differs from the snapshot, the snapshot wins and ``quantity_discrepancy`` is flagged.
  Zero quantities are not valued (no line).
* **Price**: the latest imported unadjusted ``close`` dated ``<= as_of``
  (:func:`app.market_data.prices.lookup_price`) or the snapshot's broker-reported price, when
  that snapshot is more recent. A tie on the date prefers the imported price. A snapshot price is
  identified as ``price_source='broker_snapshot'`` and has no ``price_id``. Adjusted close is
  never used and future prices never are. Older than ``price_stale_after_days`` -> ``price_stale``.
* **FX**: reference basis via :func:`app.market_data.fx.resolve_rate` on ``as_of`` (never a
  future rate); stale beyond ``fx_stale_after_days`` -> ``fx_stale``.
* **Broker cash** is one line per ``broker_cash`` account valued at its posted ledger balance
  (never also through the security account or a snapshot) and compared with the latest closing
  balance snapshot ``<= as_of`` (``cash_discrepancy``).
* **Missing** price or FX keeps ``reporting_value=None`` with a ``quality_reason``; it is never
  replaced by zero. Totals: ``known_total`` sums valued lines; ``total`` is ``None`` unless every
  line is valued (status ``complete`` vs ``partial``).
* **Snapshot comparison**: on the snapshot date, ``snapshot quantity x imported close dated
  exactly that date`` is compared with the broker-reported market value (tolerance
  :data:`SNAPSHOT_VALUE_TOLERANCE` in the native currency); a difference flags
  ``snapshot_value_discrepancy``. No imported price on that date -> ``unverified``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Final, Literal

from app.core.money import DECIMAL_CONTEXT, decimal_to_str
from app.market_data.fx import (
    DEFAULT_STALE_AFTER_DAYS,
    ConvertedAmount,
    FxMissing,
    FxObservation,
    RateBasis,
    ResolvedRate,
    convert,
    quantize_amount,
    resolve_rate,
)
from app.market_data.prices import (
    DEFAULT_PRICE_STALE_AFTER_DAYS,
    PriceMissing,
    PriceObservation,
    lookup_price,
)

POLICY_VERSION: Final = "valuation-v1"
SNAPSHOT_VALUE_TOLERANCE: Final = Decimal("0.01")
BROKER_SNAPSHOT_SOURCE: Final = "broker_snapshot"

QuantitySource = Literal["snapshot", "snapshot_rollforward", "ledger"]
ComparisonStatus = Literal["matched", "discrepancy", "unverified"]

# Quality flags (stable codes). The first one that applies becomes ``quality_reason``.
PRICE_MISSING: Final = "price_missing"
PRICE_ONLY_FUTURE: Final = "price_only_future"
FX_MISSING: Final = "fx_missing"
PRICE_STALE: Final = "price_stale"
FX_STALE: Final = "fx_stale"
QUANTITY_DISCREPANCY: Final = "quantity_discrepancy"
QUANTITY_UNVERIFIED: Final = "quantity_unverified"
SNAPSHOT_VALUE_DISCREPANCY: Final = "snapshot_value_discrepancy"
CASH_DISCREPANCY: Final = "cash_discrepancy"
_REASON_ORDER: Final = (
    PRICE_MISSING,
    PRICE_ONLY_FUTURE,
    FX_MISSING,
    PRICE_STALE,
    FX_STALE,
    QUANTITY_DISCREPANCY,
    SNAPSHOT_VALUE_DISCREPANCY,
    CASH_DISCREPANCY,
    QUANTITY_UNVERIFIED,
)


@dataclass(frozen=True, slots=True)
class SnapshotRef:
    """A broker-reported position snapshot (``private.position_snapshot``)."""

    id: uuid.UUID
    as_of_date: date
    quantity: Decimal
    currency: str
    reported_price: Decimal | None = None
    reported_market_value: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PositionInput:
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    #: Posted ledger quantity through ``as_of``.
    ledger_quantity: Decimal
    snapshot: SnapshotRef | None = None
    #: Posted ledger quantity through the snapshot date (``None`` without a snapshot).
    ledger_quantity_at_snapshot: Decimal | None = None
    symbol: str | None = None
    account_label: str | None = None
    #: Instrument quote currency (used to label a line that has no price).
    quote_currency: str | None = None

    @property
    def quantity(self) -> Decimal:
        if self.snapshot is None or self.ledger_quantity_at_snapshot is None:
            return self.ledger_quantity
        return self.snapshot.quantity + (self.ledger_quantity - self.ledger_quantity_at_snapshot)

    @property
    def quantity_source(self) -> QuantitySource:
        if self.snapshot is None or self.ledger_quantity_at_snapshot is None:
            return "ledger"
        if self.ledger_quantity == self.ledger_quantity_at_snapshot:
            return "snapshot"
        return "snapshot_rollforward"


@dataclass(frozen=True, slots=True)
class CashSnapshotRef:
    id: uuid.UUID
    as_of_date: date
    amount: Decimal
    #: Posted ledger balance of the cash account through ``as_of_date``.
    ledger_at_snapshot: Decimal


@dataclass(frozen=True, slots=True)
class CashInput:
    account_id: uuid.UUID
    currency: str
    balance: Decimal  # posted ledger balance through as_of
    snapshot: CashSnapshotRef | None = None
    account_label: str | None = None


@dataclass(frozen=True, slots=True)
class ValuationInputs:
    as_of: date
    reporting_currency: str
    positions: Sequence[PositionInput]
    cash: Sequence[CashInput]
    prices: Sequence[PriceObservation]
    fx: Sequence[FxObservation]
    price_stale_after_days: int = DEFAULT_PRICE_STALE_AFTER_DAYS
    fx_stale_after_days: int = DEFAULT_STALE_AFTER_DAYS


@dataclass(frozen=True, slots=True)
class PriceUsed:
    value: Decimal
    currency: str
    price_date: date
    source: str
    age_days: int
    stale: bool
    price_id: uuid.UUID | None = None
    snapshot_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class FxUsed:
    rate: Decimal  # reporting currency per native unit
    rate_date: date | None
    age_days: int
    stale: bool
    derivation: str
    source: str | None
    observation_ids: tuple[uuid.UUID, ...]

    @property
    def rate_id(self) -> uuid.UUID | None:
        """A single stored observation (``valuation_item.rate_id``); none for midpoints."""
        return self.observation_ids[0] if len(self.observation_ids) == 1 else None


@dataclass(frozen=True, slots=True)
class Comparison:
    status: ComparisonStatus
    as_of_date: date
    reported: Decimal | None
    computed: Decimal | None
    reason: str | None = None

    @property
    def difference(self) -> Decimal | None:
        if self.reported is None or self.computed is None:
            return None
        return self.reported - self.computed

    def as_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "as_of_date": self.as_of_date.isoformat(),
            "reported": _s(self.reported),
            "computed": _s(self.computed),
            "difference": _s(self.difference),
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class ValuationLine:
    kind: Literal["security", "cash"]
    account_id: uuid.UUID
    native_currency: str
    native_value: Decimal | None
    reporting_value: Decimal | None
    flags: tuple[str, ...]
    instrument_id: uuid.UUID | None = None
    symbol: str | None = None
    account_label: str | None = None
    quantity: Decimal | None = None
    quantity_source: QuantitySource | None = None
    price: PriceUsed | None = None
    fx: FxUsed | None = None
    quantity_check: Comparison | None = None
    value_check: Comparison | None = None

    @property
    def quality_reason(self) -> str | None:
        return next((r for r in _REASON_ORDER if r in self.flags), None)

    @property
    def status(self) -> Literal["valued", "stale", "missing"]:
        if self.reporting_value is None:
            return "missing"
        return "stale" if PRICE_STALE in self.flags or FX_STALE in self.flags else "valued"

    def detail_json(self) -> dict[str, Any]:
        price = self.price
        fx = self.fx
        return {
            "kind": self.kind,
            "account_id": str(self.account_id),
            "instrument_id": str(self.instrument_id) if self.instrument_id else None,
            "quantity": _s(self.quantity),
            "quantity_source": self.quantity_source,
            "price": _s(price.value) if price else None,
            "price_date": price.price_date.isoformat() if price else None,
            "price_source": price.source if price else None,
            "price_id": str(price.price_id) if price and price.price_id else None,
            "snapshot_id": str(price.snapshot_id) if price and price.snapshot_id else None,
            "fx_rate": _s(fx.rate) if fx else None,
            "fx_rate_date": fx.rate_date.isoformat() if fx and fx.rate_date else None,
            "fx_observation_ids": [str(i) for i in fx.observation_ids] if fx else [],
            "flags": list(self.flags),
            "quantity_check": self.quantity_check.as_json() if self.quantity_check else None,
            "value_check": self.value_check.as_json() if self.value_check else None,
        }


@dataclass(frozen=True, slots=True)
class ValuationResult:
    as_of: date
    reporting_currency: str
    lines: tuple[ValuationLine, ...]
    input_manifest_hash: str
    policy_version: str = POLICY_VERSION
    missing_inputs: tuple[dict[str, Any], ...] = field(default=())

    @property
    def complete(self) -> bool:
        return all(line.reporting_value is not None for line in self.lines)

    @property
    def status(self) -> Literal["complete", "partial"]:
        return "complete" if self.complete else "partial"

    def _known(self, kind: str | None = None) -> Decimal:
        return sum(
            (
                line.reporting_value
                for line in self.lines
                if line.reporting_value is not None and (kind is None or line.kind == kind)
            ),
            Decimal(0),
        )

    @property
    def known_total(self) -> Decimal:
        return self._known()

    @property
    def known_holdings(self) -> Decimal:
        return self._known("security")

    @property
    def known_cash(self) -> Decimal:
        return self._known("cash")

    @property
    def total(self) -> Decimal | None:
        return self.known_total if self.complete else None

    def coverage(self) -> dict[str, Any]:
        """``valuation_run.coverage`` JSON (summary, missing/stale inputs, line details)."""
        lines = self.lines
        return {
            "policy_version": self.policy_version,
            "status": self.status,
            "lines_total": len(lines),
            "lines_valued": sum(1 for x in lines if x.reporting_value is not None),
            "lines_missing": sum(1 for x in lines if x.reporting_value is None),
            "lines_stale": sum(1 for x in lines if x.status == "stale"),
            "known_total": _s(self.known_total),
            "known_holdings": _s(self.known_holdings),
            "known_cash": _s(self.known_cash),
            "total": _s(self.total),
            "missing_inputs": list(self.missing_inputs),
            "stale_inputs": [
                {"account_id": str(x.account_id), "instrument_id": _id(x.instrument_id), "flag": f}
                for x in lines
                for f in x.flags
                if f in (PRICE_STALE, FX_STALE)
            ],
            "discrepancies": [
                {"account_id": str(x.account_id), "instrument_id": _id(x.instrument_id), "flag": f}
                for x in lines
                for f in x.flags
                if f in (QUANTITY_DISCREPANCY, SNAPSHOT_VALUE_DISCREPANCY, CASH_DISCREPANCY)
            ],
            "lines": [x.detail_json() for x in lines],
        }


def _s(value: Decimal | None) -> str | None:
    return decimal_to_str(value) if value is not None else None


def _id(value: uuid.UUID | None) -> str | None:
    return str(value) if value is not None else None


def _choose_price(
    p: PositionInput, inputs: ValuationInputs
) -> tuple[PriceUsed | None, PriceMissing | None]:
    imported = lookup_price(
        inputs.prices, p.instrument_id, inputs.as_of, stale_after_days=inputs.price_stale_after_days
    )
    snap = p.snapshot
    snap_price = (
        snap
        if snap is not None and snap.reported_price is not None and snap.as_of_date <= inputs.as_of
        else None
    )
    if isinstance(imported, PriceMissing):
        if snap_price is None:
            return None, imported
    elif snap_price is None or imported.price_date >= snap_price.as_of_date:
        obs = imported.observation
        return PriceUsed(
            value=obs.close,
            currency=obs.currency,
            price_date=obs.price_date,
            source=obs.source,
            age_days=imported.age_days,
            stale=imported.is_stale,
            price_id=obs.id,
        ), None
    if snap_price is None or snap_price.reported_price is None:  # pragma: no cover
        raise ValueError("no_price_candidate")
    age = (inputs.as_of - snap_price.as_of_date).days
    return PriceUsed(
        value=snap_price.reported_price,
        currency=snap_price.currency,
        price_date=snap_price.as_of_date,
        source=BROKER_SNAPSHOT_SOURCE,
        age_days=age,
        stale=age > inputs.price_stale_after_days,
        snapshot_id=snap_price.id,
    ), None


def _fx(
    amount: Decimal, currency: str, inputs: ValuationInputs
) -> tuple[ConvertedAmount | FxMissing, FxUsed | None]:
    rate = resolve_rate(
        inputs.fx,
        currency,
        inputs.reporting_currency,
        inputs.as_of,
        basis=RateBasis.REFERENCE,
        stale_after_days=inputs.fx_stale_after_days,
    )
    converted = convert(amount, currency, inputs.reporting_currency, rate)
    if not isinstance(rate, ResolvedRate):
        return converted, None
    return converted, FxUsed(
        rate=rate.rate,
        rate_date=rate.rate_date,
        age_days=rate.age_days,
        stale=rate.is_stale,
        derivation=rate.derivation.value,
        source=rate.source,
        observation_ids=rate.observation_ids,
    )


def _value_check(p: PositionInput, inputs: ValuationInputs) -> Comparison | None:
    snap = p.snapshot
    if snap is None or snap.reported_market_value is None:
        return None
    exact = [
        o
        for o in lookup_price_on(inputs.prices, p.instrument_id, snap.as_of_date)
        if o.currency == snap.currency
    ]
    if not exact:
        return Comparison(
            "unverified",
            snap.as_of_date,
            snap.reported_market_value,
            None,
            "no_imported_price_on_snapshot_date",
        )
    computed = quantize_amount(DECIMAL_CONTEXT.multiply(snap.quantity, exact[0].close))
    diff = abs(snap.reported_market_value - computed)
    status: ComparisonStatus = "matched" if diff <= SNAPSHOT_VALUE_TOLERANCE else "discrepancy"
    return Comparison(status, snap.as_of_date, snap.reported_market_value, computed)


def lookup_price_on(
    prices: Sequence[PriceObservation], instrument_id: uuid.UUID, day: date
) -> list[PriceObservation]:
    """Latest-revision observations of ``instrument_id`` dated exactly ``day`` (by source)."""
    found = lookup_price(prices, instrument_id, day, stale_after_days=0)
    if isinstance(found, PriceMissing) or found.price_date != day:
        return []
    return [found.observation]


def _value_position(p: PositionInput, inputs: ValuationInputs) -> ValuationLine:
    flags: list[str] = []
    quantity = p.quantity
    quantity_check = None
    if p.snapshot is None:
        flags.append(QUANTITY_UNVERIFIED)
    elif p.ledger_quantity_at_snapshot is not None:
        matched = p.ledger_quantity_at_snapshot == p.snapshot.quantity
        quantity_check = Comparison(
            "matched" if matched else "discrepancy",
            p.snapshot.as_of_date,
            p.snapshot.quantity,
            p.ledger_quantity_at_snapshot,
        )
        if not matched:
            flags.append(QUANTITY_DISCREPANCY)
    value_check = _value_check(p, inputs)
    if value_check is not None and value_check.status == "discrepancy":
        flags.append(SNAPSHOT_VALUE_DISCREPANCY)
    price, missing = _choose_price(p, inputs)
    native_currency = (
        price.currency
        if price
        else (p.snapshot.currency if p.snapshot else p.quote_currency or inputs.reporting_currency)
    )
    common = {
        "kind": "security",
        "account_id": p.account_id,
        "instrument_id": p.instrument_id,
        "symbol": p.symbol,
        "account_label": p.account_label,
        "quantity": quantity,
        "quantity_source": p.quantity_source,
        "quantity_check": quantity_check,
        "value_check": value_check,
    }
    if price is None:
        if missing is None:  # pragma: no cover - _choose_price returns one of both
            raise ValueError("no_price_result")
        flags.insert(
            0, PRICE_ONLY_FUTURE if missing.reason.value.startswith("only") else PRICE_MISSING
        )
        return ValuationLine(
            native_currency=native_currency,
            native_value=None,
            reporting_value=None,
            flags=tuple(flags),
            **common,  # type: ignore[arg-type]
        )
    if price.stale:
        flags.append(PRICE_STALE)
    native = quantize_amount(DECIMAL_CONTEXT.multiply(quantity, price.value))
    converted, fx = _fx(native, price.currency, inputs)
    reporting: Decimal | None = None
    if isinstance(converted, FxMissing):
        flags.insert(0, FX_MISSING)
    else:
        reporting = converted.amount
        if fx is not None and fx.stale:
            flags.append(FX_STALE)
    return ValuationLine(
        native_currency=price.currency,
        native_value=native,
        reporting_value=reporting,
        flags=tuple(flags),
        price=price,
        fx=fx,
        **common,  # type: ignore[arg-type]
    )


def _value_cash(c: CashInput, inputs: ValuationInputs) -> ValuationLine:
    flags: list[str] = []
    check = None
    if c.snapshot is not None:
        matched = c.snapshot.amount == c.snapshot.ledger_at_snapshot
        check = Comparison(
            "matched" if matched else "discrepancy",
            c.snapshot.as_of_date,
            c.snapshot.amount,
            c.snapshot.ledger_at_snapshot,
        )
        if not matched:
            flags.append(CASH_DISCREPANCY)
    converted, fx = _fx(c.balance, c.currency, inputs)
    reporting: Decimal | None = None
    if isinstance(converted, FxMissing):
        flags.insert(0, FX_MISSING)
    else:
        reporting = converted.amount
        if fx is not None and fx.stale:
            flags.append(FX_STALE)
    return ValuationLine(
        kind="cash",
        account_id=c.account_id,
        account_label=c.account_label,
        native_currency=c.currency,
        native_value=quantize_amount(c.balance),
        reporting_value=reporting,
        flags=tuple(flags),
        fx=fx,
        value_check=check,
    )


def _missing_inputs(
    lines: Sequence[ValuationLine], inputs: ValuationInputs
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for line in lines:
        if PRICE_MISSING in line.flags or PRICE_ONLY_FUTURE in line.flags:
            key = ("price", str(line.instrument_id))
            if key not in seen:
                seen.add(key)
                reason = (
                    "only_future_observations"
                    if PRICE_ONLY_FUTURE in line.flags
                    else ("no_observation")
                )
                out.append({"kind": "price", "instrument_id": key[1], "reason": reason})
        if FX_MISSING in line.flags:
            pair = f"{line.native_currency}/{inputs.reporting_currency}"
            if ("fx", pair) not in seen:
                seen.add(("fx", pair))
                out.append({"kind": "fx", "pair": pair, "as_of": inputs.as_of.isoformat()})
    return out


def manifest_hash(inputs: ValuationInputs, lines: Sequence[ValuationLine]) -> str:
    """SHA-256 of the canonical inputs that determined the result (sorted, decimals as text)."""
    payload = {
        "policy_version": POLICY_VERSION,
        "as_of": inputs.as_of.isoformat(),
        "reporting_currency": inputs.reporting_currency,
        "price_stale_after_days": inputs.price_stale_after_days,
        "fx_stale_after_days": inputs.fx_stale_after_days,
        "positions": sorted(
            [
                str(p.account_id),
                str(p.instrument_id),
                decimal_to_str(p.ledger_quantity),
                _s(p.ledger_quantity_at_snapshot),
                str(p.snapshot.id) if p.snapshot else None,
            ]
            for p in inputs.positions
        ),
        "cash": sorted(
            [
                str(c.account_id),
                c.currency,
                decimal_to_str(c.balance),
                str(c.snapshot.id) if c.snapshot else None,
                _s(c.snapshot.ledger_at_snapshot) if c.snapshot else None,
            ]
            for c in inputs.cash
        ),
        "prices": sorted(
            {str(x.price.price_id) for x in lines if x.price is not None and x.price.price_id}
        ),
        "fx": sorted({str(i) for x in lines if x.fx is not None for i in x.fx.observation_ids}),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def value_portfolio(inputs: ValuationInputs) -> ValuationResult:
    """Value every non-zero position and every broker cash account once (see module policy)."""
    lines: list[ValuationLine] = [
        _value_position(p, inputs)
        for p in sorted(inputs.positions, key=lambda p: (str(p.account_id), str(p.instrument_id)))
        if p.quantity != 0
    ]
    lines += [_value_cash(c, inputs) for c in sorted(inputs.cash, key=lambda c: str(c.account_id))]
    return ValuationResult(
        as_of=inputs.as_of,
        reporting_currency=inputs.reporting_currency,
        lines=tuple(lines),
        input_manifest_hash=manifest_hash(inputs, lines),
        missing_inputs=tuple(_missing_inputs(lines, inputs)),
    )
