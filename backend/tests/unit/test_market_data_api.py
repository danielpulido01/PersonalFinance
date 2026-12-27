"""/api/v1/market-data request validation that is decided before any database access.

The session dependency is stubbed (auth is covered by test_route_auth / test_auth_flow).
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.tabular.errors import FileErrorCode, file_error_message
from tests.support.api import client_for, error_of, login_as

URL = "/api/v1/market-data"
ORIGIN = {"Origin": "http://testserver"}
CSV = b"date,base_currency,quote_currency,kind,rate,source\n2026-01-02,USD,CRC,mid,500,S\n"


@pytest.fixture
def api(app: FastAPI) -> Iterator[TestClient]:
    login_as(app)
    with client_for(app) as client:
        yield client


def test_routes_require_a_session(client: TestClient) -> None:
    assert client.get(f"{URL}/fx", params={"pair": "USD/CRC"}).status_code == 401
    files = {"file": ("fx.csv", CSV, "text/csv")}
    assert client.post(f"{URL}/import", data={"kind": "fx"}, files=files).status_code in (401, 403)


def test_unknown_kind_is_rejected(api: TestClient) -> None:
    files = {"file": ("fx.csv", CSV, "text/csv")}
    response = api.post(f"{URL}/import", data={"kind": "bogus"}, files=files)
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


@pytest.mark.parametrize("kind", ["fx", "prices"])
@pytest.mark.parametrize(
    ("content", "status", "code"),
    [
        (b"", 400, "empty_file"),
        (b"%PDF-1.7 synthetic", 415, "signature_mismatch"),
        (b"date\x00\n", 415, "binary_content"),
        (b"\xff\n", 400, "invalid_encoding"),
        (b'"open\n', 400, "malformed_csv"),
        (b"# comment\n", 400, "missing_header"),
        (b"date\n2026-01-02\n", 400, "missing_columns"),
        (b"date,DATE\n", 400, "duplicate_columns"),
        (b"," * 256, 400, "too_many_columns"),
        (b"x" * 10_001, 400, "cell_too_large"),
        (b"\n" * 100_001, 400, "too_many_rows"),
    ],
)
def test_file_errors_keep_their_code_and_status(
    api: TestClient, kind: str, content: bytes, status: int, code: str
) -> None:
    files = {"file": ("feed.csv", content, "text/csv")}
    response = api.post(f"{URL}/import", data={"kind": kind}, files=files)
    assert error_of(response)[:2] == (status, code)
    # The missing or repeated column names follow the general message when they are known.
    assert response.json()["message"].startswith(
        file_error_message(FileErrorCode(code)).removesuffix(".")
    )
    assert response.json()["field"] == "file"


@pytest.mark.parametrize("kind", ["fx", "prices"])
def test_invalid_form_source_is_a_request_error(api: TestClient, kind: str) -> None:
    files = {"file": ("feed.csv", CSV, "text/csv")}
    data = {"kind": kind, "source": "bad\x01source"}
    response = api.post(f"{URL}/import", data=data, files=files)
    assert (response.status_code, response.json()["code"]) == (422, "invalid_source")
