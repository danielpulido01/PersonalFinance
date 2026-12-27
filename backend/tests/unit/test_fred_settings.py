"""FRED key setting: optional, empty means disabled, always treated as a secret."""

from __future__ import annotations

import pytest

from app.core.redaction import settings_secrets
from tests.support.api import api_client, make_settings
from tests.support.fred_fixtures import FAKE_KEY


@pytest.mark.parametrize("value", ["", "  "])
def test_empty_key_is_disabled(value: str) -> None:
    assert make_settings(fred_api_key=value).fred_api_key is None


def test_key_is_secret_and_registered_for_redaction() -> None:
    settings = make_settings(fred_api_key=FAKE_KEY)
    assert FAKE_KEY not in repr(settings)
    assert FAKE_KEY in settings_secrets(settings)


def test_sync_without_key_returns_fred_disabled() -> None:
    with api_client(make_settings()) as client:
        response = client.post(
            "/api/v1/research/macro/CPIAUCSL/sync",
            json={"start": "2024-01-01", "end": "2024-12-31"},
            headers={"Origin": "http://testserver"},
        )
    assert response.status_code == 503
    assert response.json()["code"] == "fred_disabled"
