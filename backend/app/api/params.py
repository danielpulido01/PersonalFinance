"""Parameters shared by the private routes: report currency, price/FX age and text without NUL."""

from __future__ import annotations

from typing import Annotated

from fastapi import Query
from pydantic import AfterValidator

from app.core.config import Settings
from app.core.errors import AppError
from app.core.money import SUPPORTED_CURRENCIES
from app.market_data.prices import DEFAULT_PRICE_STALE_AFTER_DAYS
from app.market_data.staleness import StalenessPolicy

#: Portfolio routes: the caller must name the currency.
RequiredCurrency = Annotated[str, Query(pattern=r"^[A-Z]{3}$", examples=["USD"])]
#: Finance routes: without one, the report uses the workspace home currency.
OptionalCurrency = Annotated[
    str | None,
    Query(pattern=r"^[A-Z]{3}$", description="Report currency (USD or CRC); default home."),
]
StaleAfterDays = Annotated[int | None, Query(ge=0, le=366)]


def _without_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL characters are not allowed")  # PostgreSQL text cannot hold them
    return value


#: Free text that is stored.
NoNul = AfterValidator(_without_nul)


def check_report_currency(currency: str) -> str:
    """``currency`` itself, or 422 when reports cannot be made in it."""
    if currency not in SUPPORTED_CURRENCIES:
        raise AppError(
            "unsupported_currency",
            "The report currency is not supported.",
            status_code=422,
            field="currency",
        )
    return currency


def staleness_policy(
    settings: Settings, price_days: int | None, fx_days: int | None
) -> StalenessPolicy:
    """The request's limits; the defaults where it gives none."""
    return StalenessPolicy(
        price_days=DEFAULT_PRICE_STALE_AFTER_DAYS if price_days is None else price_days,
        fx_days=settings.fx_stale_after_days if fx_days is None else fx_days,
    )
