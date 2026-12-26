"""/api/v1/market-data request validation that is decided before any database access.

The session dependency is stubbed (auth is covered by test_route_auth / test_auth_flow).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow

URL = "/api/v1/market-data"
ORIGIN = {"Origin": "http://testserver"}
CSV = b"date,base_currency,quote_currency,kind,rate,source\n2026-01-02,USD,CRC,mid,500,S\n"


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    now = utcnow()
    app.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )
    with TestClient(app, raise_server_exceptions=False, headers=ORIGIN) as client:
        yield client


def test_routes_require_a_session(client: TestClient) -> None:
    assert client.get(f"{URL}/fx", params={"pair": "USD/CRC"}).status_code == 401
    files = {"file": ("fx.csv", CSV, "text/csv")}
    assert client.post(f"{URL}/import", data={"kind": "fx"}, files=files).status_code in (401, 403)


def test_unknown_kind_is_rejected(api: TestClient) -> None:
    files = {"file": ("fx.csv", CSV, "text/csv")}
    response = api.post(f"{URL}/import", data={"kind": "prices"}, files=files)
    assert response.status_code == 422


def test_non_csv_extension_is_rejected(api: TestClient) -> None:
    files = {"file": ("fx.xlsx", CSV, "application/octet-stream")}
    response = api.post(f"{URL}/import", data={"kind": "fx"}, files=files)
    assert response.status_code == 415
    assert response.json()["code"] == "unsupported_extension"


def test_oversized_file_is_rejected(app: FastAPI, api: TestClient) -> None:
    app.state.settings = app.state.settings.model_copy(update={"import_max_file_bytes": 10})
    files = {"file": ("fx.csv", CSV, "text/csv")}
    response = api.post(f"{URL}/import", data={"kind": "fx"}, files=files)
    assert response.status_code == 413 and response.json()["code"] == "file_too_large"


def test_bccr_layout_requires_source_field(api: TestClient) -> None:
    files = {"file": ("fx.csv", b"Fecha;compra;venta\n02/01/2026;500,00;510,00\n", "text/csv")}
    response = api.post(f"{URL}/import", data={"kind": "fx", "layout": "bccr"}, files=files)
    assert response.status_code == 422 and response.json()["field"] == "source"


@pytest.mark.parametrize(
    "params",
    [
        {"pair": "USDCRC", "start": "2026-01-01", "end": "2026-01-31"},
        {"pair": "USD/USD", "start": "2026-01-01", "end": "2026-01-31"},
        {"pair": "USD/CRC", "start": "2026-02-01", "end": "2026-01-01"},
        {"pair": "USD/CRC", "start": "2000-01-01", "end": "2026-01-01"},
        {"pair": "USD/CRC", "start": "2026-01-01"},
        {"pair": "USD/CRC", "start": "2026-01-01", "end": "2026-01-31", "stale_after_days": -1},
    ],
)
def test_fx_query_validation(api: TestClient, params: dict[str, str | int]) -> None:
    assert api.get(f"{URL}/fx", params=params).status_code == 422


def test_rows_with_errors_reject_the_whole_file_without_storing(api: TestClient) -> None:
    body = CSV + b"2026-01-03,USD,CRC,mid,0,S\n2026-01-04,USD,CRC,bogus,500,S\n"
    files = {"file": ("fx.csv", body, "text/csv")}
    response = api.post(f"{URL}/import", data={"kind": "fx"}, files=files)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "rejected" and result["records_read"] == 3
    assert result["inserted"] == result["revised"] == result["unchanged"] == 0
    assert [(e["row"], e["column"], e["code"]) for e in result["errors"]] == [
        (3, "rate", "rate_not_positive"),
        (4, "kind", "invalid_kind"),
    ]
