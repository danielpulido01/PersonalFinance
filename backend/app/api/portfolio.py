"""``/api/v1/portfolio``: holdings at market value and persisted valuation runs (WI-16).

* ``GET /portfolio/holdings?as_of&currency`` - read-only valuation: every non-zero position
  (quantity, price, price date/source, FX date, market value, quality) and each broker cash
  account once, with coverage, missing inputs and the input manifest hash.
* ``POST /portfolio/valuations`` - same computation, persisted as ``valuation_run`` +
  ``valuation_item`` rows. ``GET /portfolio/valuations/{id}`` reads one back.

Policy: :mod:`app.portfolio.valuation`. Missing values are ``null`` with a quality reason,
never zero; ``total`` is ``null`` unless the valuation is complete.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.auth.deps import AppSettings, CurrentWorkspace
from app.core.config import Settings
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.money import SUPPORTED_CURRENCIES, DecimalStr, MoneyStr
from app.market_data.prices import DEFAULT_PRICE_STALE_AFTER_DAYS
from app.market_data.staleness import StalenessPolicy
from app.portfolio.models import ValuationItem, ValuationRun
from app.portfolio.valuation import Comparison, ValuationLine, ValuationResult
from app.portfolio.valuation_service import compute_valuation, persist_valuation

router = APIRouter(prefix="/portfolio", tags=["portfolio"])

_Currency = Annotated[str, Query(pattern=r"^[A-Z]{3}$", examples=["USD"])]
_Stale = Annotated[int | None, Query(ge=0, le=366)]


class ComparisonRead(BaseModel):
    status: Literal["matched", "discrepancy", "unverified"]
    as_of_date: date
    reported: DecimalStr | None
    computed: DecimalStr | None
    difference: DecimalStr | None
    reason: str | None = None


class HoldingRead(BaseModel):
    kind: Literal["security", "cash"]
    account_id: uuid.UUID
    account_label: str | None
    instrument_id: uuid.UUID | None
    symbol: str | None
    quantity: DecimalStr | None
    quantity_source: Literal["snapshot", "snapshot_rollforward", "ledger"] | None
    price: DecimalStr | None
    price_currency: str | None
    price_date: date | None
    price_source: str | None = Field(
        description="Imported source name, or 'broker_snapshot' for a broker-reported price"
    )
    price_id: uuid.UUID | None
    price_age_days: int | None
    native_currency: str
    native_value: MoneyStr | None
    fx_rate: DecimalStr | None = Field(description="Report currency units per native unit")
    fx_rate_date: date | None
    fx_derivation: str | None
    fx_source: str | None
    fx_observation_ids: list[uuid.UUID]
    market_value: MoneyStr | None = Field(description="In the report currency; null if missing")
    status: Literal["valued", "stale", "missing"]
    quality: list[str]
    quality_reason: str | None
    quantity_check: ComparisonRead | None
    value_check: ComparisonRead | None


class HoldingsRead(BaseModel):
    as_of: date
    report_currency: str
    calculation_version: str
    status: Literal["complete", "partial"]
    input_manifest_hash: str
    known_total: MoneyStr
    known_holdings: MoneyStr
    known_cash: MoneyStr
    total: MoneyStr | None = Field(description="Null unless every line is valued")
    data_coverage: dict[str, Any]
    missing_inputs: list[dict[str, Any]]
    items: list[HoldingRead]
    run_id: uuid.UUID | None = None


class ValuationCreate(BaseModel):
    as_of: date
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    price_stale_after_days: int | None = Field(default=None, ge=0, le=366)
    fx_stale_after_days: int | None = Field(default=None, ge=0, le=366)


class ValuationItemRead(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    instrument_id: uuid.UUID | None
    native_value: MoneyStr | None
    native_currency: str
    rate_id: uuid.UUID | None
    price_id: uuid.UUID | None
    reporting_value: MoneyStr | None
    quality_reason: str | None


class ValuationRunRead(BaseModel):
    id: uuid.UUID
    as_of: date
    report_currency: str
    policy_version: str
    input_manifest_hash: str
    status: str
    computed_at: datetime | None
    coverage: dict[str, Any]
    items: list[ValuationItemRead]


def _cmp(c: Comparison | None) -> ComparisonRead | None:
    if c is None:
        return None
    return ComparisonRead(
        status=c.status,
        as_of_date=c.as_of_date,
        reported=c.reported,
        computed=c.computed,
        difference=c.difference,
        reason=c.reason,
    )


def _holding(line: ValuationLine) -> HoldingRead:
    price, fx = line.price, line.fx
    return HoldingRead(
        kind=line.kind,
        account_id=line.account_id,
        account_label=line.account_label,
        instrument_id=line.instrument_id,
        symbol=line.symbol,
        quantity=line.quantity,
        quantity_source=line.quantity_source,
        price=price.value if price else None,
        price_currency=price.currency if price else None,
        price_date=price.price_date if price else None,
        price_source=price.source if price else None,
        price_id=price.price_id if price else None,
        price_age_days=price.age_days if price else None,
        native_currency=line.native_currency,
        native_value=line.native_value,
        fx_rate=fx.rate if fx else None,
        fx_rate_date=fx.rate_date if fx else None,
        fx_derivation=fx.derivation if fx else None,
        fx_source=fx.source if fx else None,
        fx_observation_ids=list(fx.observation_ids) if fx else [],
        market_value=line.reporting_value,
        status=line.status,
        quality=list(line.flags),
        quality_reason=line.quality_reason,
        quantity_check=_cmp(line.quantity_check),
        value_check=_cmp(line.value_check),
    )


def _holdings(result: ValuationResult, run_id: uuid.UUID | None = None) -> HoldingsRead:
    coverage = result.coverage()
    coverage.pop("lines", None)
    return HoldingsRead(
        as_of=result.as_of,
        report_currency=result.reporting_currency,
        calculation_version=result.policy_version,
        status=result.status,
        input_manifest_hash=result.input_manifest_hash,
        known_total=result.known_total,
        known_holdings=result.known_holdings,
        known_cash=result.known_cash,
        total=result.total,
        data_coverage=coverage,
        missing_inputs=list(result.missing_inputs),
        items=[_holding(x) for x in result.lines],
        run_id=run_id,
    )


def _check_currency(currency: str) -> None:
    if currency not in SUPPORTED_CURRENCIES:
        raise AppError(
            "unsupported_currency",
            "The report currency is not supported.",
            status_code=422,
            field="currency",
        )


def staleness_policy(
    settings: Settings, price_days: int | None, fx_days: int | None
) -> StalenessPolicy:
    """The request's limits; the defaults where it gives none."""
    return StalenessPolicy(
        price_days=DEFAULT_PRICE_STALE_AFTER_DAYS if price_days is None else price_days,
        fx_days=settings.fx_stale_after_days if fx_days is None else fx_days,
    )


@router.get("/holdings", operation_id="getHoldings")
def get_holdings(
    db: DbSession,
    workspace: CurrentWorkspace,
    settings: AppSettings,
    as_of: date,
    currency: _Currency,
    price_stale_after_days: _Stale = None,
    fx_stale_after_days: _Stale = None,
) -> HoldingsRead:
    _check_currency(currency)
    with db.begin():
        result = compute_valuation(
            db,
            workspace.id,
            as_of,
            currency,
            stale=staleness_policy(settings, price_stale_after_days, fx_stale_after_days),
        )
    return _holdings(result)


@router.post("/valuations", operation_id="createValuation", status_code=status.HTTP_201_CREATED)
def create_valuation(
    body: ValuationCreate, db: DbSession, workspace: CurrentWorkspace, settings: AppSettings
) -> HoldingsRead:
    _check_currency(body.currency)
    with db.begin():
        result = compute_valuation(
            db,
            workspace.id,
            body.as_of,
            body.currency,
            stale=staleness_policy(settings, body.price_stale_after_days, body.fx_stale_after_days),
        )
        persisted = persist_valuation(db, workspace.id, result)
        run_id = persisted.run.id
    return _holdings(result, run_id)


@router.get(
    "/valuations/{run_id}",
    operation_id="getValuation",
    responses={404: {"model": ErrorResponse, "description": "Unknown valuation run"}},
)
def get_valuation(
    run_id: uuid.UUID, db: DbSession, workspace: CurrentWorkspace
) -> ValuationRunRead:
    with db.begin():
        run = db.scalars(
            workspace.scope(select(ValuationRun), ValuationRun).where(ValuationRun.id == run_id)
        ).first()
        if run is None:
            raise AppError("not_found", "The valuation run was not found.", status_code=404)
        items = db.scalars(
            workspace.scope(select(ValuationItem), ValuationItem)
            .where(ValuationItem.run_id == run.id)
            .order_by(ValuationItem.id)
        ).all()
        return ValuationRunRead(
            id=run.id,
            as_of=run.as_of_date,
            report_currency=run.reporting_currency,
            policy_version=run.policy_version,
            input_manifest_hash=run.input_manifest_hash,
            status=run.status,
            computed_at=run.computed_at,
            coverage=run.coverage,
            items=[
                ValuationItemRead(
                    id=i.id,
                    account_id=i.account_id,
                    instrument_id=i.instrument_id,
                    native_value=i.native_value,
                    native_currency=i.native_currency,
                    rate_id=i.rate_id,
                    price_id=i.price_id,
                    reporting_value=i.reporting_value,
                    quality_reason=i.quality_reason,
                )
                for i in items
            ],
        )
