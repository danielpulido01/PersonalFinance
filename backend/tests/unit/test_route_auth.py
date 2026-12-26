"""Every API route requires a session except an explicit public allowlist.

Enumerates the routes of the real application, so a feature router added later (included into
``api_v1``) is covered automatically. No database is needed: unauthenticated requests are
rejected before any query.
"""

from __future__ import annotations

import re
import uuid

import pytest
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient

from app.api.router import API_V1_PREFIX, api_v1, public_api
from app.auth.deps import require_auth, verify_origin

PUBLIC_ROUTES = {
    ("GET", f"{API_V1_PREFIX}/health"),
    ("GET", f"{API_V1_PREFIX}/auth/status"),
    ("POST", f"{API_V1_PREFIX}/auth/setup"),
    ("POST", f"{API_V1_PREFIX}/auth/login"),
}
# Framework routes that expose no private data (schema and docs UI).
FRAMEWORK_PATHS = {f"{API_V1_PREFIX}/openapi.json", "/api/docs", "/docs/oauth2-redirect"}
ORIGIN = {"Origin": "http://testserver"}


def _api_routes(app: FastAPI) -> list[tuple[str, str, Dependant]]:
    """(method, full path, dependant) of every API route, through nested included routers."""
    out = []
    for ctx in iter_route_contexts(app.routes):
        if isinstance(ctx.original_route, APIRoute):
            assert ctx.path is not None and ctx.methods is not None
            for method in sorted(ctx.methods):
                out.append((method, ctx.path, ctx.dependant))
    return out


def _calls(dependant: Dependant) -> set[object]:
    found: set[object] = set()
    for dep in dependant.dependencies:
        found.add(dep.call)
        found |= _calls(dep)
    return found


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)


def test_only_framework_and_api_routes_exist(app: FastAPI) -> None:
    for ctx in iter_route_contexts(app.routes):
        path = ctx.path or ""
        if isinstance(ctx.original_route, APIRoute):
            assert path.startswith(f"{API_V1_PREFIX}/"), path
        else:
            assert path in FRAMEWORK_PATHS, path


def test_public_allowlist_is_exact(app: FastAPI) -> None:
    unauthenticated = {
        (method, path)
        for method, path, dependant in _api_routes(app)
        if require_auth not in _calls(dependant)
    }
    assert unauthenticated == PUBLIC_ROUTES


def test_every_route_checks_origin(app: FastAPI) -> None:
    for _method, path, dependant in _api_routes(app):
        assert verify_origin in _calls(dependant), path


def test_routers_carry_the_guards() -> None:
    assert [d.dependency for d in api_v1.dependencies] == [verify_origin, require_auth]
    assert [d.dependency for d in public_api.dependencies] == [verify_origin]


def test_there_are_protected_routes_to_check(app: FastAPI) -> None:
    protected = [r for r in _api_routes(app) if (r[0], r[1]) not in PUBLIC_ROUTES]
    assert len(protected) >= 3  # /auth/me, /auth/logout, /workspace (+ every feature route)


def test_unauthenticated_requests_are_rejected(client: TestClient, app: FastAPI) -> None:
    checked = 0
    for method, path, _route in _api_routes(app):
        if (method, path) in PUBLIC_ROUTES:
            continue
        response = client.request(method, _concrete(path), headers=ORIGIN, json={})
        assert response.status_code == 401, (method, path, response.status_code)
        assert response.json()["code"] == "unauthorized"
        checked += 1
    assert checked >= 3


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Referer": "http://evil.example/page"},
    ],
)
def test_unsafe_requests_need_an_allowed_origin(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.post(
        f"{API_V1_PREFIX}/auth/login", json={"username": "x", "password": "y"}, headers=headers
    )
    assert response.status_code == 403
    assert response.json()["code"] == "origin_rejected"


def test_referer_from_allowed_origin_is_accepted(client: TestClient) -> None:
    # Passes the origin check and then fails authentication (no session), not origin.
    response = client.post(
        f"{API_V1_PREFIX}/auth/logout", headers={"Referer": "http://127.0.0.1:8080/settings"}
    )
    assert response.status_code == 401


def test_safe_methods_skip_origin_check(client: TestClient) -> None:
    response = client.get(f"{API_V1_PREFIX}/health", headers={"Origin": "http://evil.example"})
    assert response.status_code == 200
