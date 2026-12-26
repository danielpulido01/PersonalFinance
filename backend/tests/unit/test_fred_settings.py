"""FRED key setting: optional, empty means disabled, always treated as a secret."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.core.redaction import settings_secrets
from app.main import create_app
from tests.support.fred_fixtures import FAKE_KEY


def _settings(**kw: object) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr("postgresql+psycopg://wi:wi@127.0.0.1:1/unused"),
        **kw,
    )


@pytest.mark.parametrize("value", ["", "  "])
def test_empty_key_is_disabled(value: str) -> None:
    assert _settings(fred_api_key=value).fred_api_key is None


def test_key_is_secret_and_registered_for_redaction() -> None:
    settings = _settings(fred_api_key=FAKE_KEY)
    assert FAKE_KEY not in repr(settings)
    assert FAKE_KEY in settings_secrets(settings)


def test_sync_without_key_returns_fred_disabled() -> None:
    app = create_app(_settings())
    now = utcnow()
    app.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post(
            "/api/v1/research/macro/CPIAUCSL/sync",
            json={"start": "2024-01-01", "end": "2024-12-31"},
            headers={"Origin": "http://testserver"},
        )
    assert response.status_code == 503
    assert response.json()["code"] == "fred_disabled"
