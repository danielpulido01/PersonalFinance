"""/api/v1/import-profiles against a migrated PostgreSQL (synthetic workspaces/profiles)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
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


@pytest.fixture
def api(postgres_url: str) -> Iterator[TestClient]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
    )
    app = create_app(settings)
    # Auth itself is covered by test_auth_flow.py; here the session is stubbed so these tests
    # exercise the import-profile contract. TODO: derive the workspace from the session.
    now = utcnow()
    app.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )
    with TestClient(
        app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
    ) as client:
        yield client


def _headers(workspace: Workspace) -> dict[str, str]:
    return {"X-Workspace-ID": str(workspace.id)}


def _body(name: str = "Synthetic card", config: Any = USD_CARD) -> dict[str, Any]:
    return {"name": name, "configuration": config.model_dump(mode="json")}


def test_create_versions_and_read_back(api: TestClient, new_workspace: Workspace) -> None:
    headers = _headers(new_workspace)
    first = api.post("/api/v1/import-profiles", json=_body(), headers=headers)
    assert first.status_code == 201, first.text
    v1 = first.json()
    assert v1["version"] == 1
    assert v1["format"] == "csv"
    assert v1["configuration"] == USD_CARD.model_dump(mode="json")

    changed = USD_CARD.model_copy(update={"delimiter": ";"})
    second = api.post("/api/v1/import-profiles", json=_body(config=changed), headers=headers)
    assert second.status_code == 201
    v2 = second.json()
    assert v2["version"] == 2 and v2["id"] != v1["id"]
    other = api.post(
        "/api/v1/import-profiles", json=_body("Synthetic checking", CRC_CHECKING), headers=headers
    )
    assert other.json()["version"] == 1

    listing = api.get("/api/v1/import-profiles", headers=headers).json()
    assert [(p["name"], p["version"]) for p in listing] == [
        ("Synthetic card", 1),
        ("Synthetic card", 2),
        ("Synthetic checking", 1),
    ]
    latest = api.get("/api/v1/import-profiles?latest_only=true", headers=headers).json()
    assert [(p["name"], p["version"]) for p in latest] == [
        ("Synthetic card", 2),
        ("Synthetic checking", 1),
    ]
    named = api.get("/api/v1/import-profiles?name=Synthetic card", headers=headers).json()
    assert len(named) == 2

    # Old versions stay readable and unchanged.
    got = api.get(f"/api/v1/import-profiles/{v1['id']}", headers=headers)
    assert got.status_code == 200
    assert got.json()["configuration"]["delimiter"] == ","


def test_workspace_isolation_and_not_found(
    api: TestClient, new_workspace: Workspace, session_factory: sessionmaker[Session]
) -> None:
    from app.core.workspaces import create_workspace

    with session_factory() as session, session.begin():
        other = create_workspace(session, name="Other synthetic workspace")
    created = api.post("/api/v1/import-profiles", json=_body(), headers=_headers(new_workspace))
    profile_id = created.json()["id"]
    response = api.get(f"/api/v1/import-profiles/{profile_id}", headers=_headers(other))
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    assert api.get("/api/v1/import-profiles", headers=_headers(other)).json() == []
    missing = {"X-Workspace-ID": str(uuid.uuid4())}
    assert api.get("/api/v1/import-profiles", headers=missing).status_code == 404
    assert api.post("/api/v1/import-profiles", json=_body(), headers=missing).status_code == 404
    assert api.get("/api/v1/import-profiles").status_code == 422  # header required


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
    response = api.post("/api/v1/import-profiles", json=body, headers=_headers(new_workspace))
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
