"""Auth/session flow against a real migrated PostgreSQL (synthetic owner and workspace)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.auth import service
from app.auth.models import AuthSession, OwnerAccount
from app.auth.service import utcnow
from app.core.config import Settings
from app.core.workspaces import create_workspace
from app.main import create_app
from tests.support.api import error_of, make_settings

pytestmark = pytest.mark.integration

V1 = "/api/v1"
ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "synthetic-owner-passphrase"
SETUP = {
    "username": "owner",
    "password": PASSWORD,
    "workspace_name": "Synthetic household",
    "home_currency": "CRC",
}


OWNER_EXISTS = (409, "owner_exists", "The owner account is already set up.", None)


def _settings(postgres_url: str, **kw: object) -> Settings:
    return make_settings(database_url=postgres_url, **kw)


@pytest.fixture(autouse=True)
def _no_owner(session_factory: sessionmaker[Session]) -> Iterator[None]:
    """The owner is a singleton: every test starts (and ends) without one."""

    def wipe() -> None:
        with session_factory() as s, s.begin():
            s.execute(delete(AuthSession))
            s.execute(delete(OwnerAccount))

    wipe()
    yield
    wipe()


@pytest.fixture
def pg_client(postgres_url: str) -> Iterator[TestClient]:
    app = create_app(_settings(postgres_url, login_max_failures=3))
    with TestClient(app, raise_server_exceptions=False, headers=ORIGIN) as client:
        yield client


def _csrf(client: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": client.cookies.get("wi_csrf") or ""}


def _setup(client: TestClient) -> None:
    response = client.post(f"{V1}/auth/setup", json=SETUP)
    assert response.status_code == 201, response.text


def test_first_run_setup_logs_in_and_sets_hardened_cookies(pg_client: TestClient) -> None:
    status = pg_client.get(f"{V1}/auth/status").json()
    assert status == {"setup_required": True, "authenticated": False}

    response = pg_client.post(f"{V1}/auth/setup", json=SETUP)
    assert response.status_code == 201
    body = response.json()
    assert body["username"] == "owner"
    assert body["workspace"]["home_currency"] == "CRC"
    assert body["workspace"]["book_currency"] == "USD"
    assert PASSWORD not in response.text and "argon2" not in response.text

    cookies = response.headers.get_list("set-cookie")
    session_cookie = next(c for c in cookies if c.startswith("wi_session="))
    csrf_cookie = next(c for c in cookies if c.startswith("wi_csrf="))
    assert "HttpOnly" in session_cookie and "SameSite=strict" in session_cookie
    assert "Path=/api" in session_cookie and "Secure" not in session_cookie
    assert "HttpOnly" not in csrf_cookie and "SameSite=strict" in csrf_cookie

    assert pg_client.get(f"{V1}/auth/status").json() == {
        "setup_required": False,
        "authenticated": True,
    }
    assert pg_client.get(f"{V1}/auth/me").json()["username"] == "owner"


def test_setup_only_once(pg_client: TestClient) -> None:
    _setup(pg_client)
    again = pg_client.post(f"{V1}/auth/setup", json={**SETUP, "username": "intruder"})
    assert error_of(again) == OWNER_EXISTS


def test_two_first_setups_at_once(pg_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """The second one passes the check but breaks the singleton constraint."""
    _setup(pg_client)
    monkeypatch.setattr(service, "owner_exists", lambda _session: False)
    assert error_of(pg_client.post(f"{V1}/auth/setup", json=SETUP)) == OWNER_EXISTS


def test_setup_validates_password_length(pg_client: TestClient) -> None:
    response = pg_client.post(f"{V1}/auth/setup", json={**SETUP, "password": "short"})
    assert response.status_code == 422
    assert "short" not in response.text


def test_only_hashes_are_stored(
    pg_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _setup(pg_client)
    token = pg_client.cookies.get("wi_session")
    csrf = pg_client.cookies.get("wi_csrf")
    with session_factory() as s:
        owner = s.scalars(select(OwnerAccount)).one()
        row = s.scalars(select(AuthSession)).one()
    assert owner.password_hash.startswith("$argon2id$")
    assert PASSWORD not in owner.password_hash
    assert token and token not in row.token_hash
    assert csrf and csrf not in row.csrf_token_hash


def test_csrf_required_for_unsafe_methods(pg_client: TestClient) -> None:
    _setup(pg_client)
    missing = pg_client.post(f"{V1}/auth/logout")
    assert missing.status_code == 403 and missing.json()["code"] == "csrf_failed"
    wrong = pg_client.post(f"{V1}/auth/logout", headers={"X-CSRF-Token": "forged-token"})
    assert wrong.status_code == 403
    # Header matching a forged cookie (double-submit alone) is not enough: it must match the
    # token bound to the server-side session.
    pg_client.cookies.set("wi_csrf", "attacker-chosen", path="/")
    forged = pg_client.post(f"{V1}/auth/logout", headers={"X-CSRF-Token": "attacker-chosen"})
    assert forged.status_code == 403


@pytest.mark.parametrize("part", ["header", "header and cookie"])
def test_non_ascii_csrf_token_is_rejected(pg_client: TestClient, part: str) -> None:
    _setup(pg_client)
    token = "tok\u00e9n".encode("latin-1")
    headers: dict[str, str | bytes] = {"X-CSRF-Token": token}
    if part == "header and cookie":
        session = pg_client.cookies.get("wi_session") or ""
        pg_client.cookies.clear()
        headers["Cookie"] = f"wi_session={session}; wi_csrf=".encode() + token
    response = pg_client.post(f"{V1}/auth/logout", headers=headers)  # type: ignore[arg-type]
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "csrf_failed"


def test_logout_revokes_server_side_session(
    pg_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _setup(pg_client)
    token = pg_client.cookies.get("wi_session")
    response = pg_client.post(f"{V1}/auth/logout", headers=_csrf(pg_client))
    assert response.status_code == 204
    with session_factory() as s:
        assert s.scalar(select(func.count()).select_from(AuthSession)) == 0
    # Replaying the old cookie fails even if a client kept it.
    pg_client.cookies.set("wi_session", token or "", path="/api")
    assert pg_client.get(f"{V1}/auth/me").status_code == 401
    assert pg_client.get(f"{V1}/workspace").status_code == 401


def test_login_success_and_wrong_password(pg_client: TestClient) -> None:
    _setup(pg_client)
    pg_client.post(f"{V1}/auth/logout", headers=_csrf(pg_client))
    pg_client.cookies.clear()

    bad = pg_client.post(f"{V1}/auth/login", json={"username": "owner", "password": "nope-nope"})
    assert error_of(bad) == (
        401,
        "invalid_credentials",
        "The username or password is incorrect.",
        None,
    )
    unknown = pg_client.post(f"{V1}/auth/login", json={"username": "ghost", "password": PASSWORD})
    assert unknown.status_code == 401
    assert unknown.json()["message"] == bad.json()["message"]  # no username oracle

    good = pg_client.post(f"{V1}/auth/login", json={"username": "owner", "password": PASSWORD})
    assert good.status_code == 200
    assert pg_client.get(f"{V1}/workspace").json()["name"] == "Synthetic household"


def test_login_rate_limited(pg_client: TestClient) -> None:
    _setup(pg_client)
    pg_client.cookies.clear()
    for _ in range(3):
        r = pg_client.post(f"{V1}/auth/login", json={"username": "owner", "password": "wrong-pw"})
        assert r.status_code == 401
    throttled = pg_client.post(f"{V1}/auth/login", json={"username": "owner", "password": PASSWORD})
    assert error_of(throttled) == (429, "rate_limited", "Too many requests.", None)
    assert int(throttled.headers["Retry-After"]) > 0


def test_expired_sessions_are_rejected_and_deleted(
    pg_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _setup(pg_client)
    past = utcnow() - timedelta(seconds=1)
    with session_factory() as s, s.begin():
        s.execute(update(AuthSession).values(idle_expires_at=past, absolute_expires_at=past))
    assert pg_client.get(f"{V1}/auth/me").status_code == 401
    with session_factory() as s:
        assert s.scalar(select(func.count()).select_from(AuthSession)) == 0


def test_idle_expiry_slides_but_never_passes_absolute(
    pg_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _setup(pg_client)
    now = utcnow()
    with session_factory() as s, s.begin():
        s.execute(
            update(AuthSession).values(
                last_seen_at=now - timedelta(minutes=10),
                idle_expires_at=now + timedelta(minutes=1),
                absolute_expires_at=now + timedelta(minutes=5),
            )
        )
    assert pg_client.get(f"{V1}/auth/me").status_code == 200
    with session_factory() as s:
        row = s.scalars(select(AuthSession)).one()
    assert row.idle_expires_at == row.absolute_expires_at
    assert row.last_seen_at > now - timedelta(minutes=1)


def test_current_workspace_is_server_side(
    pg_client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    _setup(pg_client)
    with session_factory() as s, s.begin():
        other = create_workspace(s, name="Other synthetic workspace")
    response = pg_client.get(
        f"{V1}/workspace",
        params={"workspace_id": str(other.id)},
        headers={"X-Workspace-Id": str(other.id)},
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Synthetic household"
    assert response.json()["id"] != str(other.id)


def test_secure_cookie_flag_configurable(postgres_url: str) -> None:
    app = create_app(_settings(postgres_url, cookie_secure=True))
    with TestClient(app, headers=ORIGIN) as client:
        response = client.post(f"{V1}/auth/setup", json=SETUP)
    assert response.status_code == 201
    assert all("Secure" in c for c in response.headers.get_list("set-cookie"))
