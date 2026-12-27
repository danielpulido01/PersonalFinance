"""Rows of another workspace look exactly like rows that do not exist (issue #46).

Every private lookup by id that goes through ``app.core.scoped`` is requested from another
workspace: the route must answer with its usual not-found code, and with the same body as for a
random id, so the answer does not reveal that the row exists. The owner's request, made last,
proves that the row was there. SYNTHETIC data only.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.core.models import Workspace
from app.core.workspaces import create_workspace
from app.ingestion.examples import USD_CARD
from app.ingestion.models import SourceEvent, StagedRow
from app.ledger.models import EntrySource, TransferMatch
from tests.support.api import api_client
from tests.support.imports import card_csv, card_rows, drain, make_account, make_profile, upload

pytestmark = pytest.mark.integration
V1 = "/api/v1"


def _ok(response: httpx2.Response) -> Any:
    assert response.status_code in (200, 201), response.text
    return response.json()


@dataclass
class Side:
    """One workspace with one row of every kind that is looked up by id."""

    api: TestClient
    workspace_id: uuid.UUID
    ids: dict[str, str] = field(default_factory=dict)


def _event(ws: uuid.UUID, account: uuid.UUID, amount: str, **payload: Any) -> SourceEvent:
    return SourceEvent(
        workspace_id=ws,
        account_id=account,
        source_namespace="synthetic",
        row_fingerprint=uuid.uuid4().hex * 2,
        booked_date=date(2026, 3, 2),
        event_type="cash_transaction",
        canonical_payload={"amount": amount, "currency": "USD", **payload},
    )


def _populate(side: Side, factory: sessionmaker[Session], settings: Settings) -> None:
    api, ws, ids = side.api, side.workspace_id, side.ids
    account = make_account(factory, ws)
    profile = make_profile(factory, ws, USD_CARD)
    code, posted = upload(api, card_csv(card_rows(1)), account_id=account, profile_id=profile)
    assert code == 201, posted
    code, review = upload(api, card_csv(card_rows(2)), account_id=account, profile_id=profile)
    assert code == 201, review
    drain(factory, settings)
    revision = _ok(api.get(f"{V1}/imports/{posted['id']}"))["revision"]
    approved = _ok(api.post(f"{V1}/imports/{posted['id']}/approve", json={"revision": revision}))
    category = next(c for c in _ok(api.get(f"{V1}/categories")) if c["path"] == "Living / Dining")
    rule = _ok(
        api.post(
            f"{V1}/category-rules",
            json={"name": "Synthetic", "category_id": category["id"], "keywords": ["synthetic"]},
        )
    )
    valuation = _ok(
        api.post(f"{V1}/portfolio/valuations", json={"as_of": "2026-03-31", "currency": "USD"})
    )
    checking = make_account(factory, ws, card=False)
    with transaction(factory) as s:
        out = _event(ws, account, "-5.00")
        into = _event(ws, checking, "5.00")
        s.add_all([out, into])
        s.flush()
        match = TransferMatch(
            workspace_id=ws, event_a=out.id, event_b=into.id, match_score=Decimal("0.5")
        )
        s.add(match)
        s.flush()
        (entry,) = approved["entry_ids"]
        event = s.scalars(
            select(EntrySource.source_event_id).where(EntrySource.entry_id == uuid.UUID(entry))
        ).one()
        staged = s.scalars(
            select(StagedRow.id).where(StagedRow.batch_id == uuid.UUID(posted["id"]))
        ).first()
        ids["transfer"] = str(match.id)
    ids.update(
        account=str(account),
        profile=str(profile),
        batch=review["id"],
        revision=str(_ok(api.get(f"{V1}/imports/{review['id']}"))["revision"]),
        entry=entry,
        event=str(event),
        staged=str(staged),
        category=category["id"],
        rule=rule["id"],
        valuation=valuation["run_id"],
        job=posted["job"]["id"],
    )


@pytest.fixture
def sides(
    session_factory: sessionmaker[Session], settings_db: Settings, new_workspace: Workspace
) -> Iterator[tuple[Side, Side]]:
    with transaction(session_factory) as s:
        other = create_workspace(s, name="Synthetic other workspace").id
    with api_client(settings_db, new_workspace.id) as mine, api_client(settings_db, other) as api:
        owner, intruder = Side(mine, new_workspace.id), Side(api, other)
        _populate(owner, session_factory, settings_db)
        _populate(intruder, session_factory, settings_db)
        yield owner, intruder


@dataclass(frozen=True)
class Lookup:
    """A request by ``kind`` id. ``{id}`` is the id looked up; other names are the caller's."""

    kind: str
    method: str
    path: str
    code: str = "not_found"
    status: int = 404
    message: str = ""
    json: dict[str, Any] | None = None
    form: dict[str, str] | None = None

    def send(self, side: Side, row_id: str) -> httpx2.Response:
        names = {**side.ids, "id": row_id}

        def fill(value: Any) -> Any:
            if isinstance(value, dict):
                return {k: fill(v) for k, v in value.items()}
            if isinstance(value, list):
                return [fill(v) for v in value]
            return value.format(**names) if isinstance(value, str) else value

        kwargs: dict[str, Any] = {}
        if self.json is not None:
            kwargs["json"] = fill(self.json)
        if self.form is not None:
            kwargs["data"] = fill(self.form)
            kwargs["files"] = {"file": ("synthetic.csv", card_csv(card_rows(3)), "text/csv")}
        headers = {"Idempotency-Key": f"synthetic-{uuid.uuid4().hex}"}
        url = V1 + fill(self.path)
        return side.api.request(self.method, url, headers=headers, **kwargs)


_RULE = {"name": "Synthetic 2", "category_id": "{category}", "keywords": ["other"], "version": 1}
_ACCEPT = {"row_number": 2, "action": "accept", "category_id": "{id}"}
_IMPORT = "The import was not found."
_BATCH = "The import batch was not found."
_ACCOUNT = "The account was not found."
_PROFILE = "The import profile was not found."
_CATEGORY = "The category does not exist."
_EVENT = "The transaction was not found."
_RULE_MISSING = "The rule was not found."
_TRANSFER = "The transfer candidate was not found."

LOOKUPS = [
    Lookup("batch", "GET", "/imports/{id}", message=_IMPORT),
    Lookup("batch", "GET", "/imports/{id}/rows", message=_IMPORT),
    Lookup("batch", "POST", "/imports/{id}/approve", message=_BATCH, json={"revision": 1}),
    Lookup(
        "account",
        "POST",
        "/imports",
        message=_ACCOUNT,
        form={"account_id": "{id}", "profile_id": "{profile}"},
    ),
    Lookup(
        "profile",
        "POST",
        "/imports",
        message=_PROFILE,
        form={"account_id": "{account}", "profile_id": "{id}"},
    ),
    Lookup("profile", "GET", "/import-profiles/{id}", message=_PROFILE),
    Lookup("account", "GET", "/accounts/{id}/reconciliation", message=_ACCOUNT),
    Lookup(
        "account",
        "GET",
        "/finance/cash-flow?start=2026-03-01&end=2026-03-31&account={id}",
        code="account_not_found",
        message=_ACCOUNT,
    ),
    Lookup(
        "valuation",
        "GET",
        "/portfolio/valuations/{id}",
        message="The valuation run was not found.",
    ),
    Lookup("job", "GET", "/jobs/{id}", message="The job was not found."),
    Lookup("transfer", "POST", "/transfers/{id}/reject", message=_TRANSFER),
    Lookup("transfer", "POST", "/transfers/{id}/confirm", message=_TRANSFER),
    Lookup(
        "entry",
        "POST",
        "/transactions/{id}/corrections",
        message="The journal entry was not found.",
        json={"reason_code": "duplicate"},
    ),
    Lookup(
        "category",
        "PATCH",
        "/categories/{id}",
        code="category_not_found",
        message="The category was not found.",
        json={"name": "Synthetic renamed"},
    ),
    Lookup(
        "category",
        "POST",
        "/categories",
        code="unknown_category",
        status=422,
        message=_CATEGORY,
        json={"name": "Synthetic child", "parent_id": "{id}"},
    ),
    Lookup(
        "category",
        "POST",
        "/transactions/review/{event}/category",
        code="unknown_category",
        status=422,
        message=_CATEGORY,
        json={"category_id": "{id}"},
    ),
    Lookup(
        "category",
        "POST",
        "/imports/{batch}/approve",
        code="unknown_category",
        status=422,
        message="The category does not exist or is inactive.",
        json={"revision": "{revision}", "decisions": [_ACCEPT]},
    ),
    Lookup(
        "event",
        "POST",
        "/transactions/review/{id}/category",
        code="event_not_found",
        message=_EVENT,
        json={"category_id": "{category}"},
    ),
    Lookup(
        "event",
        "GET",
        "/transactions/review/{id}/lineage",
        code="event_not_found",
        message=_EVENT,
    ),
    Lookup("rule", "GET", "/category-rules/{id}", code="rule_not_found", message=_RULE_MISSING),
    Lookup(
        "rule",
        "PUT",
        "/category-rules/{id}",
        code="rule_not_found",
        message=_RULE_MISSING,
        json=_RULE,
    ),
    Lookup(
        "rule",
        "DELETE",
        "/category-rules/{id}?version=1",
        code="rule_not_found",
        message=_RULE_MISSING,
    ),
]


def _error(response: httpx2.Response) -> tuple[int, dict[str, Any]]:
    body = response.json()
    body.pop("request_id")
    return response.status_code, body


def test_other_workspaces_rows_are_not_found(sides: tuple[Side, Side]) -> None:
    owner, intruder = sides
    for lookup in LOOKUPS:
        row_id = owner.ids[lookup.kind]
        status, body = _error(lookup.send(intruder, row_id))
        assert (status, body["code"], body["message"]) == (
            lookup.status,
            lookup.code,
            lookup.message,
        ), lookup
        assert (status, body) == _error(lookup.send(intruder, str(uuid.uuid4()))), lookup
    # The same requests find the row for its owner (whatever else they then answer).
    for lookup in LOOKUPS:
        response = lookup.send(owner, owner.ids[lookup.kind])
        assert response.status_code < 500, (lookup, response.text)
        assert response.json().get("message") != lookup.message, (lookup, response.text)


def test_lineage_ignores_a_staged_row_of_another_workspace(
    sides: tuple[Side, Side], session_factory: sessionmaker[Session]
) -> None:
    owner, intruder = sides
    lineage = f"{V1}/transactions/review/{{}}/lineage"
    found = _ok(owner.api.get(lineage.format(owner.ids["event"])))
    assert found["staged_row_id"] == owner.ids["staged"] and found["row_number"] == 2
    with transaction(session_factory) as s:
        account = uuid.UUID(intruder.ids["account"])
        event = _event(intruder.workspace_id, account, "-1.00", staged_row_id=owner.ids["staged"])
        s.add(event)
        s.flush()
        event_id = event.id
    other = _ok(intruder.api.get(lineage.format(event_id)))
    assert other["staged_row_id"] is None and other["row_number"] is None
