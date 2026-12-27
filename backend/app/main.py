"""FastAPI application factory.

Run locally: ``python -m uv run uvicorn app.main:create_app --factory --reload``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api.errors import register_domain_errors
from app.api.router import API_V1_PREFIX, api_v1, public_api
from app.auth.ratelimit import LoginRateLimiter
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, make_session_factory
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging
from app.core.middleware import RequestContextMiddleware
from app.core.redaction import settings_secrets


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(
        settings.log_level, json_output=settings.log_json, secrets=settings_secrets(settings)
    )
    engine = create_db_engine(settings)  # lazy: connects on first use

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        engine.dispose()

    app = FastAPI(
        title="Wealth Intelligence API",
        version=__version__,
        openapi_url=f"{API_V1_PREFIX}/openapi.json",
        docs_url="/api/docs" if settings.docs_enabled else None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.login_limiter = LoginRateLimiter(
        settings.login_max_failures, settings.login_window_seconds
    )
    register_error_handlers(app)
    register_domain_errors(app)
    app.add_middleware(RequestContextMiddleware)
    app.include_router(public_api)
    app.include_router(api_v1)
    return app
