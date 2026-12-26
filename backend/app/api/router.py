"""The versioned API routers (prefix ``/api/v1``).

* ``api_v1`` - **authenticated by default**: router-level dependencies enforce the Origin check
  and a live session (+ CSRF token on unsafe methods) for every route included here. Feature
  modules expose their own ``APIRouter`` and are included into ``api_v1`` (one line each).
* ``public_api`` - the only unauthenticated routes: health and the auth endpoints (status,
  first-run setup, login). Still Origin-checked. Do not add feature routes here.

Include feature routers *before* ``create_app`` mounts the routers; FastAPI copies routes (and
the router-level dependencies) at include time. ``tests/unit/test_route_auth.py`` enumerates
every route and fails if anything outside the public allowlist is reachable without a session.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api import (
    auth,
    categories,
    finance,
    health,
    ibkr_sync,
    import_profiles,
    imports,
    jobs,
    market_data,
    portfolio,
    portfolio_performance,
    reconciliation,
    research,
    research_assistant,
    research_filings,
    research_macro,
    settings,
    transaction_review,
    transfers,
    workspace,
)
from app.auth.deps import require_auth, verify_origin
from app.core.errors import ErrorResponse
from app.ledger import routes as ledger_routes

API_V1_PREFIX = "/api/v1"

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {"model": ErrorResponse, "description": "Validation error"},
    500: {"model": ErrorResponse, "description": "Unexpected error"},
}

public_api = APIRouter(
    prefix=API_V1_PREFIX,
    dependencies=[Depends(verify_origin)],
    responses={
        **_ERROR_RESPONSES,
        403: {"model": ErrorResponse, "description": "Origin rejected"},
    },
)
public_api.include_router(health.router)
public_api.include_router(auth.router)

api_v1 = APIRouter(
    prefix=API_V1_PREFIX,
    dependencies=[Depends(verify_origin), Depends(require_auth)],
    responses={
        **_ERROR_RESPONSES,
        401: {"model": ErrorResponse, "description": "Authentication required"},
        403: {"model": ErrorResponse, "description": "Origin or CSRF check failed"},
    },
)

api_v1.include_router(workspace.router)
api_v1.include_router(import_profiles.router)
api_v1.include_router(research_macro.router)
api_v1.include_router(market_data.router)
api_v1.include_router(ledger_routes.accounts_router)
api_v1.include_router(ledger_routes.transactions_router)
api_v1.include_router(research.router)
api_v1.include_router(imports.router)
api_v1.include_router(jobs.router)
api_v1.include_router(research_filings.router)
api_v1.include_router(transfers.router)
api_v1.include_router(reconciliation.router)
api_v1.include_router(settings.router)
api_v1.include_router(ibkr_sync.sync_router)
api_v1.include_router(ibkr_sync.upload_router)
api_v1.include_router(categories.categories_router)
api_v1.include_router(categories.rules_router)
api_v1.include_router(transaction_review.router)
api_v1.include_router(research_assistant.router)
api_v1.include_router(portfolio.router)
api_v1.include_router(finance.router)
api_v1.include_router(portfolio_performance.router)
# Feature routers (one line each).
