"""Exact cursor strings of the paged list routes, against PostgreSQL. SYNTHETIC data only.

A client may still hold a cursor from before an upgrade, so its bytes are pinned here with
literals, independently of the code that writes and reads them.
"""

from __future__ import annotations

import base64
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.ingestion.examples import USD_CARD
from tests.support.imports import card_csv, card_rows, drain, make_account, make_profile, upload

pytestmark = pytest.mark.integration
V1 = "/api/v1"
UNKNOWN_ID = "00000000-0000-4000-8000-000000000000"


def _token(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _get(api: TestClient, path: str, **params: Any) -> dict[str, Any]:
    resp = api.get(f"{V1}{path}", params=params)
    assert resp.status_code == 200, resp.json()
    body: dict[str, Any] = resp.json()
    return body


@pytest.fixture
def import_id(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> str:
    """An approved synthetic card import of three rows: staged rows, events and entries."""
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    code, body = upload(api, card_csv(card_rows(1, 2, 3)), account_id=account, profile_id=profile)
    assert code == 201, body
    drain(session_factory, settings_db)
    batch = _get(api, f"/imports/{body['id']}")
    approved = api.post(f"{V1}/imports/{batch['id']}/approve", json={"revision": batch["revision"]})
    assert approved.status_code == 201, approved.json()
    return str(batch["id"])


@pytest.mark.parametrize(
    ("path", "date_field", "id_field"),
    [
        ("/transactions", "effective_date", "id"),
        ("/transactions/review", "booked_date", "event_id"),
    ],
)
def test_date_and_id_cursor(
    api: TestClient, import_id: str, path: str, date_field: str, id_field: str
) -> None:
    everything = _get(api, path)["items"]
    assert len(everything) == 3
    first = _get(api, path, limit=2)
    last = first["items"][-1]
    cursor = _token(f'{{"d": "{last[date_field]}", "id": "{last[id_field]}"}}')
    assert first["next_cursor"] == cursor
    rest = _get(api, path, limit=2, cursor=cursor)
    assert first["items"] + rest["items"] == everything
    assert rest["next_cursor"] is None
    # A page that ends exactly on the last row has no next page.
    assert _get(api, path, limit=3)["next_cursor"] is None


def test_import_rows_cursor(api: TestClient, import_id: str) -> None:
    path = f"/imports/{import_id}/rows"
    first = _get(api, path, limit=2)
    assert [r["row_number"] for r in first["items"]] == [2, 3]
    assert first["next_cursor"] == "cjM"  # base64url of "r3"
    rest = _get(api, path, limit=2, cursor="cjM")
    assert [r["row_number"] for r in rest["items"]] == [4]
    assert rest["next_cursor"] is None
    assert _get(api, path, limit=3)["next_cursor"] is None


def _invalid(api: TestClient, path: str, cursor: str) -> None:
    resp = api.get(f"{V1}{path}", params={"cursor": cursor})
    assert resp.status_code == 422, (cursor, resp.json())
    body = resp.json()
    del body["request_id"]
    assert body == {
        "code": "invalid_cursor",
        "message": "The pagination cursor is invalid.",
        "field": "cursor",
    }


@pytest.mark.parametrize("path", ["/transactions", "/transactions/review"])
@pytest.mark.parametrize(
    "cursor",
    [
        "nope",
        "x",  # impossible base64 length
        "é",
        _token("[]"),
        _token('{"d": "2026-01-10"}'),
        _token(f'{{"d": "someday", "id": "{UNKNOWN_ID}"}}'),
        _token(f'{{"d": 5, "id": "{UNKNOWN_ID}"}}'),
        _token('{"d": "2026-01-10", "id": "not-a-uuid"}'),
        _token("r3"),
    ],
)
def test_invalid_date_and_id_cursor(api: TestClient, path: str, cursor: str) -> None:
    _invalid(api, path, cursor)


def test_invalid_import_rows_cursor(api: TestClient, import_id: str) -> None:
    for cursor in ("%%%", "x", "é", "_w", _token("3"), _token("r"), _token("rx")):
        _invalid(api, f"/imports/{import_id}/rows", cursor)


@pytest.mark.parametrize(
    ("path", "extra", "limit", "at_limit"),
    [
        ("/transactions", {}, 200, "invalid_cursor"),
        ("/transactions/review", {}, 200, "invalid_cursor"),
        # Accepted, and then the synthetic import id is not found.
        (f"/imports/{UNKNOWN_ID}/rows", {}, 100, "not_found"),
        ("/research/search", {"q": "tungsten"}, 512, "invalid_cursor"),
    ],
)
def test_cursor_length_limits(
    api: TestClient, path: str, extra: dict[str, str], limit: int, at_limit: str
) -> None:
    for length, code in ((limit + 1, "validation_error"), (limit, at_limit)):
        resp = api.get(f"{V1}{path}", params={**extra, "cursor": "A" * length})
        assert resp.json()["code"] == code, length
