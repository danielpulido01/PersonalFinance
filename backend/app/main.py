"""FastAPI application factory.

Run locally: ``python -m uv run uvicorn app.main:create_app --factory --reload``.
"""

from __future__ import annotations

from fastapi import FastAPI

from app import __version__
from app.api.router import API_V1_PREFIX, api_v1
from app.core.config import Settings, get_settings
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_output=settings.log_json)

    app = FastAPI(
        title="Wealth Intelligence API",
        version=__version__,
        openapi_url=f"{API_V1_PREFIX}/openapi.json",
        docs_url="/api/docs" if settings.docs_enabled else None,
        redoc_url=None,
    )
    app.state.settings = settings
    register_error_handlers(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(api_v1)
    return app
