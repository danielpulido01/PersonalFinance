"""Error shape and sanitization."""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Query
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError

from app.core.errors import AppError

ERROR_KEYS = {"code", "message", "field", "request_id"}


def _add_routes(app: FastAPI) -> None:
    @app.get("/api/v1/_test/boom")
    def boom() -> None:
        raise RuntimeError("secret account 123456789 balance 4242.00")

    @app.get("/api/v1/_test/app-error")
    def app_error() -> None:
        raise AppError("import_locked", "The import is locked.", status_code=409, field="batch_id")

    @app.get("/api/v1/_test/validate")
    def validate(limit: int = Query(le=100)) -> dict[str, int]:
        return {"limit": limit}


def test_not_found_has_error_shape(client: TestClient) -> None:
    response = client.get("/api/v1/does-not-exist")
    assert response.status_code == 404
    body = response.json()
    assert set(body) == ERROR_KEYS
    assert body["code"] == "not_found"
    assert body["request_id"] == response.headers["x-request-id"]
    assert response.headers["cache-control"] == "no-store"


def test_method_not_allowed(client: TestClient) -> None:
    response = client.post("/api/v1/health")
    assert response.status_code == 405
    assert response.json()["code"] == "method_not_allowed"


def test_unhandled_exception_is_sanitized(app: FastAPI, client: TestClient) -> None:
    _add_routes(app)
    response = client.get("/api/v1/_test/boom", headers={"X-Request-ID": "req-boom-0001"})
    assert response.status_code == 500
    body = response.json()
    assert body == {
        "code": "internal_error",
        "message": "An unexpected error occurred.",
        "field": None,
        "request_id": "req-boom-0001",
    }
    assert "123456789" not in response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"] == "req-boom-0001"


def test_app_error(app: FastAPI, client: TestClient) -> None:
    _add_routes(app)
    response = client.get("/api/v1/_test/app-error")
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "import_locked"
    assert body["message"] == "The import is locked."
    assert body["field"] == "batch_id"


def test_validation_error_reports_field_without_echoing_input(
    app: FastAPI, client: TestClient
) -> None:
    _add_routes(app)
    response = client.get("/api/v1/_test/validate", params={"limit": "99999999"})
    assert response.status_code == 422
    body = response.json()
    assert set(body) == ERROR_KEYS
    assert body["code"] == "validation_error"
    assert body["field"] == "limit"
    assert "99999999" not in response.text


class _Diagnostics:
    def __init__(self, constraint_name: str | None) -> None:
        self.constraint_name = constraint_name


class _DriverError(Exception):
    """Stands in for a psycopg error, which names the violated constraint in ``diag``."""

    def __init__(self, constraint_name: str | None) -> None:
        super().__init__("secret account 123456789 balance 4242.00")
        self.diag = _Diagnostics(constraint_name)


@pytest.mark.parametrize(
    ("kind", "constraint", "status", "code"),
    [
        (IntegrityError, "ledger_entry_balanced", 422, "ledger_invariant_violation"),
        (IntegrityError, "uq_account_workspace_id_label", 500, "internal_error"),
        (IntegrityError, None, 500, "internal_error"),
        (OperationalError, None, 500, "internal_error"),
        (OperationalError, "ledger_entry_balanced", 500, "internal_error"),
    ],
)
def test_database_errors(
    app: FastAPI,
    client: TestClient,
    kind: type[DBAPIError],
    constraint: str | None,
    status: int,
    code: str,
) -> None:
    @app.get("/api/v1/_test/database")
    def database() -> None:
        raise kind("INSERT secret", {}, _DriverError(constraint))

    response = client.get("/api/v1/_test/database", headers={"X-Request-ID": "req-db-0001"})
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert set(response.json()) == ERROR_KEYS
    assert response.json()["request_id"] == "req-db-0001"
    assert response.headers["cache-control"] == "no-store"
    assert "secret" not in response.text and "123456789" not in response.text


def test_integrity_error_without_driver_diagnostics(app: FastAPI, client: TestClient) -> None:
    @app.get("/api/v1/_test/database")
    def database() -> None:
        raise IntegrityError("INSERT", {}, Exception("no diag"))

    assert client.get("/api/v1/_test/database").status_code == 500
