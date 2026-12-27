"""Workspace time zone: set at setup, changed later, and used for "today" (synthetic owner)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, tzinfo
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.models import AuthSession, OwnerAccount
from app.core.models import AuditEvent, Workspace
from app.core.workspaces import create_workspace
from app.main import create_app
from tests.support.api import client_for, make_settings

pytestmark = pytest.mark.integration

V1 = "/api/v1"
SETUP = {
    "username": "owner",
    "password": "synthetic-owner-passphrase",
    "workspace_name": "Synthetic household",
}
#: 2 July in UTC, still 21:00 on 1 July in Costa Rica (UTC-6).
NOW = datetime(2026, 7, 2, 3, 0, tzinfo=UTC)


class _FixedClock(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
        return NOW.astimezone(tz)


@pytest.fixture
def client(
    postgres_url: str, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """No owner yet (it is a singleton), and a fixed clock for "today"."""

    def wipe() -> None:
        with session_factory() as s, s.begin():
            s.execute(delete(AuthSession))
            s.execute(delete(OwnerAccount))

    wipe()
    monkeypatch.setattr("app.api.finance.datetime", _FixedClock)
    with client_for(create_app(make_settings(database_url=postgres_url))) as test_client:
        yield test_client
    wipe()


def _setup(client: TestClient, **extra: str) -> dict[str, Any]:
    response = client.post(f"{V1}/auth/setup", json={**SETUP, **extra})
    assert response.status_code == 201, response.text
    client.headers["X-CSRF-Token"] = client.cookies.get("wi_csrf") or ""
    workspace: dict[str, Any] = response.json()["workspace"]
    return workspace


def _today(client: TestClient) -> str:
    response = client.get(f"{V1}/finance/net-worth")
    assert response.status_code == 200, response.text
    return str(response.json()["as_of"])


def _changes(factory: sessionmaker[Session], workspace_id: str) -> list[str]:
    with factory() as s:
        events = s.scalars(select(AuditEvent).where(AuditEvent.workspace_id == workspace_id))
        return [e.actor for e in events if e.action == "workspace.timezone_changed"]


def test_setup_without_a_time_zone_keeps_utc(client: TestClient) -> None:
    assert _setup(client)["timezone"] == "UTC"
    assert _today(client) == "2026-07-02"


def test_setup_time_zone_decides_today(client: TestClient) -> None:
    assert _setup(client, timezone="America/Costa_Rica")["timezone"] == "America/Costa_Rica"
    assert client.get(f"{V1}/auth/me").json()["workspace"]["timezone"] == "America/Costa_Rica"
    assert _today(client) == "2026-07-01"


def test_time_zone_can_be_changed_later(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    before = _setup(client)
    response = client.patch(f"{V1}/workspace", json={"timezone": "America/Costa_Rica"})
    assert response.status_code == 200, response.text
    assert response.json() == {**before, "timezone": "America/Costa_Rica"}
    assert client.get(f"{V1}/workspace").json() == response.json()
    assert _today(client) == "2026-07-01"
    assert _changes(session_factory, before["id"]) == ["owner"]

    # Saving the same zone again changes nothing and is not recorded as a change.
    again = client.patch(f"{V1}/workspace", json={"timezone": "America/Costa_Rica"})
    assert again.status_code == 200
    assert _changes(session_factory, before["id"]) == ["owner"]


@pytest.mark.parametrize(
    "name", ["", "Mars/Olympus", "America", "localtime", "Factory", "../UTC", "UTC-6", "x" * 300]
)
def test_unknown_time_zones_are_rejected(client: TestClient, name: str) -> None:
    refused = client.post(f"{V1}/auth/setup", json={**SETUP, "timezone": name})
    assert refused.status_code == 422, refused.text
    assert refused.json()["field"] == "timezone"
    _setup(client)
    changed = client.patch(f"{V1}/workspace", json={"timezone": name})
    assert changed.status_code == 422, changed.text
    assert changed.json()["field"] == "timezone"
    assert client.get(f"{V1}/workspace").json()["timezone"] == "UTC"


@pytest.mark.parametrize("body", [{}, {"timezone": "UTC", "home_currency": "CRC"}])
def test_change_accepts_only_the_time_zone(client: TestClient, body: dict[str, str]) -> None:
    _setup(client)
    assert client.patch(f"{V1}/workspace", json=body).status_code == 422


def test_change_needs_a_csrf_token_and_stays_in_the_own_workspace(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _setup(client)
    with session_factory() as s, s.begin():
        other_id = create_workspace(s, name="Other synthetic workspace").id
    body = {"timezone": "Asia/Tokyo"}
    assert client.patch(f"{V1}/workspace", json=body).status_code == 200
    with session_factory() as s:
        assert s.get_one(Workspace, other_id).timezone == "UTC"
    del client.headers["X-CSRF-Token"]
    refused = client.patch(f"{V1}/workspace", json={"timezone": "UTC"})
    assert refused.status_code == 403
    assert client.get(f"{V1}/workspace").json()["timezone"] == "Asia/Tokyo"
