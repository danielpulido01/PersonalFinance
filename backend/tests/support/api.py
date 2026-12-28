"""Settings, stubbed login and API client shared by the backend tests (SYNTHETIC data only).

The real login is covered by ``test_auth_flow.py`` and ``test_route_auth.py``. Everything else
stubs only the authenticated session with :func:`login_as`; the workspace is still resolved
server-side from that session. This is the only place under ``tests/`` that builds an
``AuthContext``.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response
from pydantic import SecretStr

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.core.errors import AppError
from app.main import create_app

#: Same origin as the app under ``TestClient``, so unsafe methods pass ``verify_origin``.
ORIGIN = "http://testserver"
#: Nothing listens here: a unit test that reaches for the database fails fast.
UNUSED_DATABASE_URL = "postgresql+psycopg://wi:wi@127.0.0.1:1/unused"


def make_settings(**overrides: Any) -> Settings:
    """Test settings; no ``.env`` is read. Any ``Settings`` field can be overridden.

    Integration tests pass ``database_url=postgres_url`` (a plain string is accepted).
    """
    values: dict[str, Any] = {
        "env": "test",
        "log_level": "WARNING",
        "database_url": SecretStr(UNUSED_DATABASE_URL),
        **overrides,
    }
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def login_as(app: FastAPI, workspace_id: uuid.UUID | None = None) -> None:
    """Stub the session of ``app`` with a synthetic owner of ``workspace_id``.

    Without a workspace every request gets a new random one, which matches no row: public
    (research, market data) routes must work without private data. Calling it again switches
    the workspace.
    """
    now = utcnow()
    app.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=workspace_id or uuid.uuid4(),
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )


def client_for(app: FastAPI) -> TestClient:
    """Client with the app's own ``Origin``; server errors come back as 500 responses."""
    return TestClient(app, raise_server_exceptions=False, headers={"Origin": ORIGIN})


def api_client(settings: Settings, workspace_id: uuid.UUID | None = None) -> TestClient:
    """Client of a new app logged in to ``workspace_id`` (see :func:`login_as`)."""
    app = create_app(settings)
    login_as(app, workspace_id)
    return client_for(app)


def assert_app_error(
    exc: AppError, status: int, code: str, message: str, field: str | None = None
) -> None:
    assert (exc.status_code, exc.code, exc.message, exc.field) == (status, code, message, field)


def error_of(response: Response) -> tuple[int, str, str, str | None]:
    """``(status, code, message, field)`` of an error response, checking the common body shape."""
    body = response.json()
    assert set(body) == {"code", "message", "field", "request_id"}, body
    assert body["request_id"] == response.headers["x-request-id"]
    return response.status_code, body["code"], body["message"], body["field"]
