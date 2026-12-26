"""The single versioned API router.

Every feature module exposes its own ``APIRouter`` and is included here, into ``api_v1``
(prefix ``/api/v1``). Include feature routers *before* ``create_app`` mounts ``api_v1``; FastAPI
copies routes at include time. Keep this file to one ``include_router`` line per feature.

TODO(WI-03): attach authentication at this router level (``dependencies=[...]``), keeping
``/health`` public.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api import health, import_profiles
from app.core.errors import ErrorResponse

API_V1_PREFIX = "/api/v1"

api_v1 = APIRouter(
    prefix=API_V1_PREFIX,
    responses={
        422: {"model": ErrorResponse, "description": "Validation error"},
        500: {"model": ErrorResponse, "description": "Unexpected error"},
    },
)

api_v1.include_router(health.router)
api_v1.include_router(import_profiles.router)
# Feature routers (one line each), e.g.:
# api_v1.include_router(ledger_routes.router)  # TODO(WI-07)
