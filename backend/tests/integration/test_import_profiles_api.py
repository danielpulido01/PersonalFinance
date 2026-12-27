"""/api/v1/import-profiles against a migrated PostgreSQL (synthetic workspaces/profiles)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.core.models import AuditEvent, Workspace
from app.ingestion.examples import CRC_CHECKING, USD_CARD
from app.ingestion.models import ImportProfile
from app.ingestion.profile_service import create_profile_version, to_ref
from app.main import create_app

pytestmark = pytest.mark.integration


def _session_for(workspace_id: uuid.UUID) -> AuthContext:
    now = utcnow()
    return AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=workspace_id,
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )


@pytest.fixture
def app(postgres_url: str, new_workspace: Workspace) -> FastAPI:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
    )
    app = create_app(settings)
    # Login itself is covered by test_auth_flow.py. Here only the authenticated session is
    # stubbed; the workspace is still resolved server-side from that session.
    app.dependency_overrides[require_auth] = lambda: _session_for(new_workspace.id)
    return app


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(
        app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
    ) as client:
        yield client


def _body(name: str = "Synthetic card", config: Any = USD_CARD) -> dict[str, Any]:
    return {"name": name, "configuration": config.model_dump(mode="json")}


def test_create_versions_and_read_back(api: TestClient, new_workspace: Workspace) -> None:
    first = api.post("/api/v1/import-profiles", json=_body())
    assert first.status_code == 201, first.text
    v1 = first.json()
    assert v1["version"] == 1
    assert v1["format"] == "csv"
    assert v1["configuration"] == USD_CARD.model_dump(mode="json")

    changed = USD_CARD.model_copy(update={"delimiter": ";"})
    second = api.post("/api/v1/import-profiles", json=_body(config=changed))
    assert second.status_code == 201
    v2 = second.json()
    assert v2["version"] == 2 and v2["id"] != v1["id"]
    other = api.post("/api/v1/import-profiles", json=_body("Synthetic checking", CRC_CHECKING))
    assert other.json()["version"] == 1

    listing = api.get("/api/v1/import-profiles").json()
    assert [(p["name"], p["version"]) for p in listing] == [
        ("Synthetic card", 1),
        ("Synthetic card", 2),
        ("Synthetic checking", 1),
    ]
    latest = api.get("/api/v1/import-profiles?latest_only=true").json()
    assert [(p["name"], p["version"]) for p in latest] == [
        ("Synthetic card", 2),
        ("Synthetic checking", 1),
    ]
    named = api.get("/api/v1/import-profiles?name=Synthetic card").json()
    assert len(named) == 2

    # Old versions stay readable and unchanged.
    got = api.get(f"/api/v1/import-profiles/{v1['id']}")
    assert got.status_code == 200
    assert got.json()["configuration"]["delimiter"] == ","


def test_workspace_isolation_and_client_header_ignored(
    api: TestClient, app: FastAPI, new_workspace: Workspace, session_factory: sessionmaker[Session]
) -> None:
    from app.core.workspaces import create_workspace

    with session_factory() as session, session.begin():
        other = create_workspace(session, name="Other synthetic workspace")
    created = api.post("/api/v1/import-profiles", json=_body())
    profile_id = created.json()["id"]
    # A client-sent workspace header has no effect: the session's workspace wins.
    spoofed = {"X-Workspace-ID": str(other.id)}
    listing = api.get("/api/v1/import-profiles", headers=spoofed).json()
    assert [p["id"] for p in listing] == [profile_id]

    app.dependency_overrides[require_auth] = lambda: _session_for(other.id)
    response = api.get(f"/api/v1/import-profiles/{profile_id}")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    assert api.get("/api/v1/import-profiles").json() == []
    spoofed = {"X-Workspace-ID": str(new_workspace.id)}
    assert api.get("/api/v1/import-profiles", headers=spoofed).json() == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["configuration"].update(date_formats=["%Y"]),
        lambda b: b["configuration"].update(fixed_currency="EUR"),
        lambda b: b.update(name="   "),
        lambda b: b.update(extra=True),
    ],
)
def test_invalid_profiles_are_422(api: TestClient, new_workspace: Workspace, mutate: Any) -> None:
    body = _body()
    mutate(body)
    response = api.post("/api/v1/import-profiles", json=body)
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"


def test_stored_versions_are_immutable_in_the_database(
    new_workspace: Workspace, session_factory: sessionmaker[Session]
) -> None:
    with session_factory() as session, session.begin():
        profile = create_profile_version(
            session, workspace_id=new_workspace.id, name="Immutable", configuration=CRC_CHECKING
        )
        profile_id = profile.id
    with session_factory() as session, session.begin():
        stored = session.get_one(ImportProfile, profile_id)
        assert to_ref(stored).configuration == CRC_CHECKING
        audit = session.scalars(
            select(AuditEvent.action).where(AuditEvent.entity_id == profile_id)
        ).all()
        assert audit == ["import_profile.version_created"]
    with pytest.raises(DBAPIError), session_factory() as session, session.begin():
        session.execute(
            text("UPDATE private.import_profile SET configuration = '{}' WHERE id = :id"),
            {"id": profile_id},
        )


def test_openapi_lists_import_profile_routes(api: TestClient) -> None:
    spec = api.get("/api/v1/openapi.json").json()
    assert {"get", "post"} <= set(spec["paths"]["/api/v1/import-profiles"])
    assert "get" in spec["paths"]["/api/v1/import-profiles/{profile_id}"]
    assert "put" not in spec["paths"]["/api/v1/import-profiles/{profile_id}"]
