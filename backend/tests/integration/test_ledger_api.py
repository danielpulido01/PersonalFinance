"""/api/v1/accounts and /api/v1/transactions against PostgreSQL. Synthetic data only.

Session auth itself is covered by ``test_auth_flow.py``; here ``require_auth`` is stubbed with
an owner of the test's workspace so the workspace is still resolved server-side.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.core.db import transaction
from app.core.models import AuditEvent, Workspace
from app.core.workspaces import create_workspace
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.service import post_entry
from app.main import create_app
from tests.support.ledger_db import Chart, build_chart

pytestmark = pytest.mark.integration
V1 = "/api/v1"


def _client(postgres_url: str, workspace_id: uuid.UUID) -> TestClient:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
    )
    app = create_app(settings)
    now = utcnow()
    app.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=workspace_id,
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )
    return TestClient(app, raise_server_exceptions=False, headers={"Origin": "http://testserver"})


@pytest.fixture
def api(postgres_url: str, new_workspace: Workspace) -> Iterator[TestClient]:
    with _client(postgres_url, new_workspace.id) as client:
        yield client


@pytest.fixture
def chart(session_factory: sessionmaker[Session], new_workspace: Workspace) -> Chart:
    return build_chart(session_factory, new_workspace.id)


def _entry(
    factory: sessionmaker[Session], chart: Chart, debit: str, credit: str, amount: str, day: str
) -> str:
    with transaction(factory) as s:
        entry = post_entry(
            s,
            chart.workspace_id,
            DraftEntry(
                effective_date=date.fromisoformat(day),
                description="Synthetic entry",
                postings=(
                    DraftPosting(chart[debit], Decimal(amount), "USD"),
                    DraftPosting(chart[credit], -Decimal(amount), "USD"),
                ),
            ),
        ).entry
        return str(entry.id)


def test_create_and_list_accounts_with_opening_balance(api: TestClient) -> None:
    body = {
        "label": "Synthetic checking",
        "type": "asset",
        "subtype": "checking",
        "currency": "USD",
        "opening_balance": {"amount": "1500.25", "effective_date": "2026-01-01"},
    }
    created = api.post(f"{V1}/accounts", json=body)
    assert created.status_code == 201, created.text
    account = created.json()
    assert account["currency"] == "USD" and account["opening_entry_id"]

    dup = api.post(f"{V1}/accounts", json=body)
    assert dup.status_code == 409 and dup.json()["code"] == "account_label_exists"

    listed = api.get(f"{V1}/accounts").json()
    by_label = {a["label"]: a for a in listed}
    assert by_label["Opening balance equity"]["type"] == "equity"
    assert not any(a["type"] == "income" for a in listed)

    txns = api.get(f"{V1}/transactions", params={"account_id": account["id"]}).json()
    (entry,) = txns["items"]
    assert entry["type"] == "opening_balance"
    amounts = {p["account_id"]: p["signed_amount_book"] for p in entry["postings"]}
    assert amounts[account["id"]] == "1500.25000000"
    assert amounts[by_label["Opening balance equity"]["id"]] == "-1500.25000000"


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            {
                "label": "Card 4111 1111 1111",
                "type": "liability",
                "subtype": "credit_card",
                "currency": "USD",
            },
            "label_looks_like_account_number",
        ),
        (
            {"label": "Synthetic card", "type": "liability", "subtype": "credit_card"},
            "currency_required",
        ),
        (
            {"label": "Synthetic x", "type": "income", "subtype": "checking", "currency": "USD"},
            "subtype_type_mismatch",
        ),
        (
            {
                "label": "Synthetic y",
                "type": "income",
                "subtype": "salary",
                "opening_balance": {"amount": "1", "effective_date": "2026-01-01"},
            },
            "opening_balance_not_allowed",
        ),
        (
            {
                "label": "Synthetic z",
                "type": "asset",
                "subtype": "checking",
                "currency": "CRC",
                "opening_balance": {"amount": "1000", "effective_date": "2026-01-01"},
            },
            "fx_rate_required",
        ),
        (
            {
                "label": "Synthetic f",
                "type": "asset",
                "subtype": "checking",
                "currency": "USD",
                "opening_balance": {"amount": 1.5, "effective_date": "2026-01-01"},
            },
            "validation_error",
        ),
    ],
)
def test_account_validation(api: TestClient, body: dict[str, Any], code: str) -> None:
    response = api.post(f"{V1}/accounts", json=body)
    assert response.status_code in (409, 422), response.text
    assert response.json()["code"] == code
    # Nothing was created by a rejected request (opening balance is atomic with the account).
    assert body["label"] not in {a["label"] for a in api.get(f"{V1}/accounts").json()}


def test_transactions_pagination_and_filters(
    api: TestClient, chart: Chart, session_factory: sessionmaker[Session]
) -> None:
    days = ["2026-01-05", "2026-01-10", "2026-01-10", "2026-02-01", "2026-03-01"]
    for i, day in enumerate(days):
        _entry(session_factory, chart, "expense", "card", f"{i + 1}.00", day)
    _entry(session_factory, chart, "cash", "income", "9.00", "2026-01-10")

    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2, "account_id": str(chart["card"])}
        if cursor:
            params["cursor"] = cursor
        page = api.get(f"{V1}/transactions", params=params).json()
        seen += [e["id"] for e in page["items"]]
        assert len(page["items"]) <= 2
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == 5 and len(set(seen)) == 5

    ranged = api.get(
        f"{V1}/transactions", params={"start_date": "2026-01-10", "end_date": "2026-02-01"}
    ).json()["items"]
    assert len(ranged) == 4
    assert [e["effective_date"] for e in ranged] == sorted(
        (e["effective_date"] for e in ranged), reverse=True
    )
    assert api.get(f"{V1}/transactions", params={"currency": "CRC"}).json()["items"] == []
    assert api.get(f"{V1}/transactions", params={"limit": 201}).status_code == 422
    bad = api.get(f"{V1}/transactions", params={"cursor": "not-a-cursor"})
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_cursor"
    inverted = api.get(
        f"{V1}/transactions", params={"start_date": "2026-02-01", "end_date": "2026-01-01"}
    )
    assert inverted.status_code == 422


def test_correction_endpoint_is_idempotent_and_audited(
    api: TestClient, chart: Chart, session_factory: sessionmaker[Session]
) -> None:
    entry_id = _entry(session_factory, chart, "expense", "card", "70.00", "2026-02-02")
    body = {
        "reason_code": "wrong_amount",
        "replacement": {
            "effective_date": "2026-02-02",
            "description": "Synthetic corrected purchase",
            "postings": [
                {"account_id": str(chart["expense"]), "amount": "7.00", "currency": "USD"},
                {"account_id": str(chart["card"]), "amount": "-7.00", "currency": "USD"},
            ],
        },
    }
    url = f"{V1}/transactions/{entry_id}/corrections"
    assert api.post(url, json=body).status_code == 422  # Idempotency-Key header is required

    headers = {"Idempotency-Key": "synthetic-corr-0001"}
    first = api.post(url, json=body, headers=headers)
    assert first.status_code == 201, first.text
    data = first.json()
    assert data["reversal"]["reversal_of"] == entry_id and not data["replayed"]
    assert {p["signed_amount_book"] for p in data["reversal"]["postings"]} == {
        "-70.00000000",
        "70.00000000",
    }
    replay = api.post(url, json=body, headers=headers)
    assert replay.status_code == 200 and replay.json()["replayed"]
    assert replay.json()["replacement"]["id"] == data["replacement"]["id"]

    other = api.post(url, json=body, headers={"Idempotency-Key": "synthetic-corr-0002"})
    assert other.status_code == 409 and other.json()["code"] == "entry_already_reversed"

    listed = {e["id"]: e for e in api.get(f"{V1}/transactions").json()["items"]}
    assert listed[entry_id]["status"] == "reversed"
    assert listed[entry_id]["reversed_by"] == data["reversal"]["id"]

    with session_factory() as s:
        audits = s.scalars(
            select(AuditEvent).where(AuditEvent.workspace_id == chart.workspace_id)
        ).all()
    reversed_audit = [a for a in audits if a.action == "journal_entry.reversed"]
    assert len(reversed_audit) == 1 and reversed_audit[0].reason_code == "wrong_amount"
    assert str(reversed_audit[0].entity_id) == entry_id


def test_corrections_are_workspace_scoped(
    api: TestClient, chart: Chart, session_factory: sessionmaker[Session], postgres_url: str
) -> None:
    entry_id = _entry(session_factory, chart, "expense", "card", "5.00", "2026-02-02")
    with session_factory() as s, s.begin():
        other_ws = create_workspace(s, name="Synthetic other workspace").id
    with _client(postgres_url, other_ws) as intruder:
        response = intruder.post(
            f"{V1}/transactions/{entry_id}/corrections",
            json={"reason_code": "duplicate"},
            headers={"Idempotency-Key": "synthetic-corr-x001"},
        )
        assert response.status_code == 404
        assert intruder.get(f"{V1}/transactions").json()["items"] == []
    void = api.post(
        f"{V1}/transactions/{entry_id}/corrections",
        json={"reason_code": "duplicate"},
        headers={"Idempotency-Key": "synthetic-corr-x002"},
    )
    assert void.status_code == 201 and void.json()["replacement"] is None
