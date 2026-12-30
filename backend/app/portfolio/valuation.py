"""Pure portfolio valuation (blueprint 6 "Market value", 5.2 as-of rules). No I/O.

``market value = quantity x unadjusted dated quote x FX to the reporting currency``.

Inputs are gathered by :mod:`app.portfolio.valuation_service`; this module decides values,
quality flags, coverage and the input manifest hash, so a run is reproducible from its inputs.

Policy ``valuation-v3``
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
  never used and future prices never are. Older than ``stale.price_days`` -> ``price_stale``.
* **FX**: reference basis via :class:`app.market_data.reference_fx.ReferenceFx` on ``as_of``
  (never a future rate); stale beyond ``stale.fx_days`` -> ``fx_stale``.
* **Broker cash** is one line per ``broker_cash`` account valued at its posted ledger balance
  (never also through the security account or a snapshot) and compared with the latest closing
  balance snapshot ``<= as_of`` (``cash_discrepancy``).
* **Missing** price or FX keeps ``reporting_value=None`` with a ``quality_reason``; it is never
  replaced by zero. Totals: ``known_total`` sums valued lines; ``total`` is ``None`` unless every
  line is valued.
* **Status**: ``complete`` when every line is valued with a price and a rate that are not stale,
  otherwise ``partial``. A stale input changes the status, never the total (v1 stayed
  ``complete``; stored runs keep the status they were saved with).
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

from app.core.missing_inputs import MissingFxRate, MissingPrice, ValuationMissingInput
from app.core.money import DECIMAL_CONTEXT, decimal_to_str
from app.market_data.fx import FxObservation, MissingReason, ResolvedRate, quantize_amount
from app.market_data.prices import PriceMissing, PriceObservation, lookup_price
from app.market_data.reference_fx import ReferenceFx
from app.market_data.staleness import DEFAULT_STALENESS, StalenessPolicy
from app.portfolio.coverage import (
    ComparisonRead,
    FlaggedLine,
    ValuationCoverage,
    ValuationLineDetail,
)

POLICY_VERSION: Final = "valuation-v3"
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
    stale: StalenessPolicy = DEFAULT_STALENESS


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


def read_comparison(c: Comparison | None) -> ComparisonRead | None:
    return None if c is None else ComparisonRead.model_validate(c)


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
    fx_missing_reason: MissingReason | None = None

    @property
    def quality_reason(self) -> str | None:
        return next((r for r in _REASON_ORDER if r in self.flags), None)

    @property
    def status(self) -> Literal["valued", "stale", "missing"]:
        if self.reporting_value is None:
            return "missing"
        return "stale" if PRICE_STALE in self.flags or FX_STALE in self.flags else "valued"

    def detail(self) -> ValuationLineDetail:
        price = self.price
        fx = self.fx
        return ValuationLineDetail(
            kind=self.kind,
            account_id=self.account_id,
            instrument_id=self.instrument_id,
            quantity=self.quantity,
            quantity_source=self.quantity_source,
            price=price.value if price else None,
            price_date=price.price_date if price else None,
            price_source=price.source if price else None,
            price_id=price.price_id if price else None,
            snapshot_id=price.snapshot_id if price else None,
            fx_rate=fx.rate if fx else None,
            fx_rate_date=fx.rate_date if fx else None,
            fx_observation_ids=list(fx.observation_ids) if fx else [],
            flags=list(self.flags),
            quantity_check=read_comparison(self.quantity_check),
            value_check=read_comparison(self.value_check),
        )


@dataclass(frozen=True, slots=True)
class ValuationResult:
    as_of: date
    reporting_currency: str
    lines: tuple[ValuationLine, ...]
    input_manifest_hash: str
    policy_version: str = POLICY_VERSION
    missing_inputs: tuple[ValuationMissingInput, ...] = field(default=())

    @property
    def fully_valued(self) -> bool:
        """Every line has a value, stale or not. Decides whether there is a total."""
        return all(line.reporting_value is not None for line in self.lines)

    @property
    def uses_stale_inputs(self) -> bool:
        return any(line.status == "stale" for line in self.lines)

    @property
    def status(self) -> Literal["complete", "partial"]:
        return "complete" if self.fully_valued and not self.uses_stale_inputs else "partial"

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
        return self.known_total if self.fully_valued else None

    def coverage(self) -> ValuationCoverage:
        lines = self.lines
        return ValuationCoverage(
            policy_version=self.policy_version,
            status=self.status,
            lines_total=len(lines),
            lines_valued=sum(1 for x in lines if x.reporting_value is not None),
            lines_missing=sum(1 for x in lines if x.reporting_value is None),
            lines_stale=sum(1 for x in lines if x.status == "stale"),
            known_total=self.known_total,
            known_holdings=self.known_holdings,
            known_cash=self.known_cash,
            total=self.total,
            missing_inputs=list(self.missing_inputs),
            stale_inputs=self._flagged(PRICE_STALE, FX_STALE),
            discrepancies=self._flagged(
                QUANTITY_DISCREPANCY, SNAPSHOT_VALUE_DISCREPANCY, CASH_DISCREPANCY
            ),
        )

    def _flagged(self, *flags: str) -> list[FlaggedLine]:
        return [
            FlaggedLine(account_id=x.account_id, instrument_id=x.instrument_id, flag=f)
            for x in self.lines
            for f in x.flags
            if f in flags
        ]

    def stored_coverage(self) -> dict[str, Any]:
        """``valuation_run.coverage`` JSON: the coverage and the inputs of every line."""
        return {
            **self.coverage().model_dump(mode="json"),
            "lines": [x.detail().model_dump(mode="json") for x in self.lines],
        }


def _s(value: Decimal | None) -> str | None:
    return decimal_to_str(value) if value is not None else None


def _choose_price(
    p: PositionInput, inputs: ValuationInputs
) -> tuple[PriceUsed | None, PriceMissing | None]:
    imported = lookup_price(
        inputs.prices, p.instrument_id, inputs.as_of, stale_after_days=inputs.stale.price_days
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
        stale=age > inputs.stale.price_days,
        snapshot_id=snap_price.id,
    ), None


def _fx_used(rate: ResolvedRate | None) -> FxUsed | None:
    if rate is None:
        return None
    return FxUsed(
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


def _value_position(p: PositionInput, inputs: ValuationInputs, fx: ReferenceFx) -> ValuationLine:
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
    converted = fx.convert(native, price.currency, inputs.reporting_currency, inputs.as_of)
    if converted.missing is not None:
        flags.insert(0, FX_MISSING)
    elif converted.is_stale:
        flags.append(FX_STALE)
    return ValuationLine(
        native_currency=price.currency,
        native_value=native,
        reporting_value=converted.amount,
        flags=tuple(flags),
        price=price,
        fx=_fx_used(converted.rate),
        fx_missing_reason=converted.missing,
        **common,  # type: ignore[arg-type]
    )


def _value_cash(c: CashInput, inputs: ValuationInputs, fx: ReferenceFx) -> ValuationLine:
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
    converted = fx.convert(c.balance, c.currency, inputs.reporting_currency, inputs.as_of)
    if converted.missing is not None:
        flags.insert(0, FX_MISSING)
    elif converted.is_stale:
        flags.append(FX_STALE)
    return ValuationLine(
        kind="cash",
        account_id=c.account_id,
        account_label=c.account_label,
        native_currency=c.currency,
        native_value=quantize_amount(c.balance),
        reporting_value=converted.amount,
        flags=tuple(flags),
        fx=_fx_used(converted.rate),
        fx_missing_reason=converted.missing,
        value_check=check,
    )


def _missing_inputs(
    lines: Sequence[ValuationLine], inputs: ValuationInputs
) -> list[ValuationMissingInput]:
    out: list[ValuationMissingInput] = []
    seen: set[tuple[str, str]] = set()
    for line in lines:
        if line.instrument_id and (PRICE_MISSING in line.flags or PRICE_ONLY_FUTURE in line.flags):
            key = ("price", str(line.instrument_id))
            if key not in seen:
                seen.add(key)
                future = PRICE_ONLY_FUTURE in line.flags
                out.append(
                    MissingPrice(
                        kind="price",
                        instrument_id=line.instrument_id,
                        reason="only_future_observations" if future else "no_observation",
                    )
                )
        if FX_MISSING in line.flags:
            pair = f"{line.native_currency}/{inputs.reporting_currency}"
            if ("fx_rate", pair) not in seen:
                seen.add(("fx_rate", pair))
                out.append(
                    MissingFxRate(
                        kind="fx_rate",
                        currency_pair=pair,
                        date=inputs.as_of,
                        reason=str(line.fx_missing_reason),
                    )
                )
    return out


def manifest_hash(inputs: ValuationInputs, lines: Sequence[ValuationLine]) -> str:
    """SHA-256 of the canonical inputs that determined the result (sorted, decimals as text)."""
    payload = {
        "policy_version": POLICY_VERSION,
        "as_of": inputs.as_of.isoformat(),
        "reporting_currency": inputs.reporting_currency,
        "price_stale_after_days": inputs.stale.price_days,
        "fx_stale_after_days": inputs.stale.fx_days,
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
    fx = ReferenceFx(inputs.fx, inputs.stale.fx_days)
    lines: list[ValuationLine] = [
        _value_position(p, inputs, fx)
        for p in sorted(inputs.positions, key=lambda p: (str(p.account_id), str(p.instrument_id)))
        if p.quantity != 0
    ]
    lines += [
        _value_cash(c, inputs, fx) for c in sorted(inputs.cash, key=lambda c: str(c.account_id))
    ]
    return ValuationResult(
        as_of=inputs.as_of,
        reporting_currency=inputs.reporting_currency,
        lines=tuple(lines),
        input_manifest_hash=manifest_hash(inputs, lines),
        missing_inputs=tuple(_missing_inputs(lines, inputs)),
    )
