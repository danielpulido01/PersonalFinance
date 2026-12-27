"""``/api/v1/finance``: deterministic cash-flow and net-worth reports (blueprint section 6).

* ``GET /finance/cash-flow?start&end&currency&account`` - income, consumption, fees, savings
  and transfers for a period, with a monthly breakdown.
* ``GET /finance/net-worth?as_of&currency`` - balances, debts and net worth as of a date.

``currency`` defaults to the workspace home currency (USD or CRC); ``as_of`` defaults to today
in the workspace time zone (injectable clock: :func:`get_today`). Both responses use the report
envelope of :mod:`app.finance.envelope`; partial results are labeled, unknown values are null.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.portfolio import staleness_policy
from app.auth.deps import AppSettings, CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.money import SUPPORTED_CURRENCIES
from app.finance.cashflow import CashFlowReport, cash_flow_report
from app.finance.networth import NetWorthReport, net_worth_report
from app.finance.repository import load_snapshot
from app.ledger.models import Account
from app.portfolio.market_values import ValuationMarketValues
from app.portfolio.valuation_service import compute_valuation

router = APIRouter(prefix="/finance", tags=["finance"])

#: Longest cash-flow period accepted in one request.
MAX_PERIOD_DAYS = 3660

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Account not found"},
}


def get_today(workspace: CurrentWorkspace) -> date:
    """Today in the workspace time zone (override in tests for a fixed clock)."""
    try:
        zone = ZoneInfo(workspace.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    return datetime.now(UTC).astimezone(zone).date()


Today = Annotated[date, Depends(get_today)]
CurrencyQuery = Annotated[
    str | None,
    Query(pattern=r"^[A-Z]{3}$", description="Report currency (USD or CRC); default home."),
]


def _currency(value: str | None, home: str) -> str:
    currency = value or home
    if currency not in SUPPORTED_CURRENCIES:
        raise AppError(
            "unsupported_currency",
            "The report currency is not supported.",
            status_code=422,
            field="currency",
        )
    return currency


@router.get(
    "/cash-flow",
    operation_id="getCashFlowReport",
    response_model=CashFlowReport,
    responses=_ERRORS,
)
def get_cash_flow(
    session: DbSession,
    workspace: CurrentWorkspace,
    settings: AppSettings,
    start: date,
    end: date,
    currency: CurrencyQuery = None,
    account: uuid.UUID | None = None,
) -> CashFlowReport:
    """Income, consumption, fees, taxes, savings and transfers between ``start`` and ``end``."""
    report_currency = _currency(currency, workspace.home_currency)
    if start > end:
        raise AppError(
            "invalid_period", "start must not be after end.", status_code=422, field="start"
        )
    if (end - start).days > MAX_PERIOD_DAYS:
        raise AppError("range_too_large", "The period is too long.", status_code=422)
    with session.begin():
        if account is not None:
            found = session.scalar(
                select(Account.id).where(
                    Account.workspace_id == workspace.id, Account.id == account
                )
            )
            if found is None:
                raise AppError("account_not_found", "The account was not found.", status_code=404)
        snapshot = load_snapshot(
            session,
            workspace.id,
            book_currency=workspace.book_currency,
            start=start,
            end=end,
            report_currency=report_currency,
            stale_after_days=settings.fx_stale_after_days,
        )
    return cash_flow_report(
        snapshot, start=start, end=end, report_currency=report_currency, account_id=account
    )


@router.get("/net-worth", operation_id="getNetWorthReport", response_model=NetWorthReport)
def get_net_worth(
    session: DbSession,
    workspace: CurrentWorkspace,
    settings: AppSettings,
    today: Today,
    as_of: date | None = None,
    currency: CurrencyQuery = None,
) -> NetWorthReport:
    """Balances, holdings at market value, debts and net worth as of ``as_of`` (default today),
    converted as of then. Holdings without a price are listed in ``missing_inputs``."""
    report_currency = _currency(currency, workspace.home_currency)
    day = as_of or today
    with session.begin():
        valuation = compute_valuation(
            session,
            workspace.id,
            day,
            report_currency,
            stale=staleness_policy(settings, None, None),
        )
        market_values = ValuationMarketValues(valuation)
        snapshot = load_snapshot(
            session,
            workspace.id,
            book_currency=workspace.book_currency,
            end=day,
            report_currency=report_currency,
            stale_after_days=settings.fx_stale_after_days,
            extra_currencies=market_values.currencies,
        )
    return net_worth_report(
        snapshot, as_of=day, report_currency=report_currency, market_values=market_values
    )
