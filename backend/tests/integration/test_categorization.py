"""Category rules, suggestions at import review, approval mapping and transaction review
against PostgreSQL (WI-09). SYNTHETIC data only.

Acceptance: rule reason visible; manual override recorded (and never overwritten by rules);
categorized transaction list with filters.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.core.workspaces import create_workspace
from app.ingestion.examples import USD_CARD
from app.intelligence.models import CategoryFeedback
from app.ledger.models import Account, JournalEntry, Posting
from tests.support.api import api_client, error_of
from tests.support.golden import assert_body
from tests.support.imports import (
    card_csv,
    card_rows,
    drain,
    make_account,
    make_profile,
    upload,
)

pytestmark = pytest.mark.integration
V1 = "/api/v1"
CATEGORY_EXISTS = (409, "category_exists", "A category with this name already exists.", None)


def _categories(api: TestClient) -> dict[str, dict[str, Any]]:
    resp = api.get(f"{V1}/categories")
    assert resp.status_code == 200, resp.json()
    return {c["path"]: c for c in resp.json()}


def _rule(api: TestClient, **body: Any) -> dict[str, Any]:
    resp = api.post(f"{V1}/category-rules", json=body)
    assert resp.status_code == 201, resp.json()
    out: dict[str, Any] = resp.json()
    return out


def _import(
    api: TestClient,
    factory: sessionmaker[Session],
    settings: Settings,
    ws: uuid.UUID,
    *rows: int,
) -> tuple[uuid.UUID, dict[str, Any]]:
    account = make_account(factory, ws)
    profile = make_profile(factory, ws, USD_CARD)
    code, body = upload(api, card_csv(card_rows(*rows)), account_id=account, profile_id=profile)
    assert code == 201, body
    drain(factory, settings)
    batch = api.get(f"{V1}/imports/{body['id']}").json()
    return account, batch


def _approve(api: TestClient, batch: dict[str, Any], **body: Any) -> dict[str, Any]:
    resp = api.post(
        f"{V1}/imports/{batch['id']}/approve", json={"revision": batch["revision"], **body}
    )
    assert resp.status_code == 201, resp.json()
    out: dict[str, Any] = resp.json()
    return out


def _staged(api: TestClient, batch: dict[str, Any]) -> dict[str, dict[str, Any]]:
    items = api.get(f"{V1}/imports/{batch['id']}/rows").json()["items"]
    return {r["description"]: r for r in items}


def _review(api: TestClient, **params: Any) -> list[dict[str, Any]]:
    resp = api.get(f"{V1}/transactions/review", params=params)
    assert resp.status_code == 200, resp.json()
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


def _by_desc(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {i["description"]: i for i in items}


# --------------------------------------------------------------------------- categories/rules


def test_default_tree_and_rule_crud_with_versions(api: TestClient) -> None:
    cats = _categories(api)
    assert cats["Living / Groceries"]["flow_group"] == "consumption"
    assert cats["Investment income / Dividends"]["flow_group"] == "investment_income"
    assert cats["Transfers / Card payment"]["flow_group"] == "transfer"
    assert len(_categories(api)) == len(cats)  # seeding is idempotent

    living = cats["Living"]["id"]
    child = api.post(f"{V1}/categories", json={"name": "Pets", "parent_id": living})
    assert child.status_code == 201 and child.json()["flow_group"] == "consumption"
    assert child.json()["path"] == "Living / Pets"
    dup = api.post(f"{V1}/categories", json={"name": "Pets", "parent_id": living})
    assert error_of(dup) == CATEGORY_EXISTS
    root = api.post(f"{V1}/categories", json={"name": "Synthetic root"})
    assert error_of(root) == (
        422,
        "flow_group_required",
        "A root category needs a flow group.",
        "flow_group",
    )

    groceries = cats["Living / Groceries"]["id"]
    bad = api.post(
        f"{V1}/category-rules",
        json={"name": "Card", "category_id": groceries, "keywords": ["4242 4242"]},
    )
    assert error_of(bad) == (
        422,
        "keyword_contains_digits",
        "Rules match words, never IDs, references or card numbers.",
        "keywords.0",
    )

    rule = _rule(api, name="Fresh market", category_id=groceries, keywords=["fresh market"])
    assert rule["version"] == 1 and rule["keywords"] == ["FRESH MARKET"]
    body = {"name": "Fresh market", "category_id": groceries, "keywords": ["fresh"], "version": 1}
    updated = api.put(f"{V1}/category-rules/{rule['id']}", json={**body, "priority": 5})
    assert updated.status_code == 200 and updated.json()["version"] == 2
    assert_body("category_rule", updated.json())
    stale = api.put(f"{V1}/category-rules/{rule['id']}", json=body)
    assert error_of(stale) == (
        409,
        "revision_conflict",
        "The rule changed since it was loaded; reload it.",
        "version",
    )
    gone = api.delete(f"{V1}/category-rules/{rule['id']}", params={"version": 2})
    assert gone.status_code == 200
    assert gone.json()["active"] is False and gone.json()["version"] == 3
    assert [r["id"] for r in api.get(f"{V1}/category-rules").json()] == [rule["id"]]
    assert_body("category_rules", api.get(f"{V1}/category-rules").json())


def test_category_and_rule_errors(api: TestClient) -> None:
    living = _categories(api)["Living"]["id"]
    pets = api.post(f"{V1}/categories", json={"name": "Pets", "parent_id": living}).json()["id"]
    plants = api.post(f"{V1}/categories", json={"name": "Plants", "parent_id": living}).json()["id"]
    taken = api.patch(f"{V1}/categories/{plants}", json={"name": "Pets"})
    assert error_of(taken) == CATEGORY_EXISTS

    first = _rule(api, name="First", category_id=pets, keywords=["pets"])
    _rule(api, name="Second", category_id=pets, keywords=["pets"])
    body = {"name": "Second", "category_id": pets, "keywords": ["pets"]}
    rule_exists = (409, "rule_exists", "A rule with this name already exists.", None)
    assert error_of(api.post(f"{V1}/category-rules", json=body)) == rule_exists
    renamed = api.put(f"{V1}/category-rules/{first['id']}", json={**body, "version": 1})
    assert error_of(renamed) == rule_exists
    subtype = {**body, "name": "Third", "account_subtype": "synthetic"}
    assert error_of(api.post(f"{V1}/category-rules", json=subtype)) == (
        422,
        "invalid_subtype",
        "Unknown account subtype.",
        "account_subtype",
    )
    unknown = {**body, "name": "Third", "category_id": str(uuid.uuid4())}
    assert error_of(api.post(f"{V1}/category-rules", json=unknown)) == (
        422,
        "unknown_category",
        "The category does not exist.",
        "category_id",
    )
    assert api.patch(f"{V1}/categories/{pets}", json={"active": False}).status_code == 200
    assert error_of(api.post(f"{V1}/category-rules", json={**body, "name": "Third"})) == (
        422,
        "inactive_category",
        "The category is inactive.",
        "category_id",
    )


# --------------------------------------------------------------------------- import + approval


def test_import_rows_show_suggestion_reason_and_approval_books_categories(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    cats = _categories(api)
    subs = cats["Living / Subscriptions"]["id"]
    dining = cats["Living / Dining"]["id"]
    rule = _rule(
        api,
        name="Synthetic streaming",
        category_id=subs,
        keywords=["demo streaming"],
        priority=10,
        account_subtype="credit_card",
        direction="outflow",
    )
    _account, batch = _import(api, session_factory, settings_db, ws, 1, 2, 3, 4)
    rows = _staged(api, batch)
    s2 = rows["DEMO STREAMING SERVICE"]["category_suggestion"]
    assert s2["method"] == "rule" and s2["rule_id"] == rule["id"] and s2["rule_version"] == 1
    assert s2["reason"].startswith('Rule "Synthetic streaming" (v1, priority 10) matched')
    assert (
        rows["SYNTHETIC GROCERY #12"]["category_suggestion"]["reason"]
        == 'Built-in keyword "GROCERY" (keywords-v1)'
    )
    assert (
        rows["SYNTHETIC GROCERY #12"]["category_suggestion"]["category_path"]
        == "Living / Groceries"
    )
    assert rows["FICTIONAL AIRLINE"]["category_suggestion"]["category_path"] == "Living / Travel"

    airline = rows["FICTIONAL AIRLINE"]["row_number"]
    bad = api.post(
        f"{V1}/imports/{batch['id']}/approve",
        json={
            "revision": batch["revision"],
            "decisions": [
                {"row_number": airline, "action": "accept", "category_id": str(uuid.uuid4())}
            ],
        },
    )
    assert bad.status_code == 422 and bad.json()["code"] == "unknown_category"

    result = _approve(
        api,
        batch,
        accept_suggestions=True,
        decisions=[{"row_number": airline, "action": "accept", "category_id": dining}],
    )
    assert result["accepted"] == 4
    rows = _staged(api, batch)
    assert rows["FICTIONAL AIRLINE"]["category_id"] == dining

    with transaction(session_factory) as s:
        legs = {
            entry_id: (acct.type, acct.subtype, p.category_id)
            for entry_id in result["entry_ids"]
            for p, acct in s.execute(
                select(Posting, Account)
                .join(Account, Account.id == Posting.account_id)
                .where(Posting.entry_id == uuid.UUID(entry_id), Account.subtype != "credit_card")
            )
        }
        e1, e2, e3, e4 = (uuid.UUID(x) for x in result["entry_ids"])
        assert legs[str(e1)] == (
            "expense",
            "consumption",
            uuid.UUID(cats["Living / Groceries"]["id"]),
        )
        assert legs[str(e2)][2] == uuid.UUID(subs)
        assert legs[str(e3)] == ("expense", "consumption", uuid.UUID(dining))
        # Card payment is a transfer category: stays on the review/suspense leg, tagged.
        assert legs[str(e4)] == (
            "asset",
            "suspense",
            uuid.UUID(cats["Transfers / Card payment"]["id"]),
        )
        methods = sorted(
            (f.method, str(f.proposed_category) == cats["Living / Travel"]["id"])
            for f in s.scalars(select(CategoryFeedback).where(CategoryFeedback.workspace_id == ws))
        )
    assert methods == [
        ("keyword_accepted", False),
        ("keyword_accepted", False),
        ("manual", True),  # the override records what was proposed
        ("rule_accepted", False),
    ]


# --------------------------------------------------------------------------- review


def test_review_list_filters_override_and_rules_never_overwrite_manual(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
) -> None:
    cats = _categories(api)
    account, batch = _import(api, session_factory, settings_db, ws, 1, 2, 3, 4, 5)
    other_account, other = _import(api, session_factory, settings_db, ws, 2)
    _approve(api, batch)  # no categories confirmed: everything stays in review
    _approve(api, other)

    items = _review(api)
    assert len(items) == 6
    assert {i["review_status"] for i in items} == {"suggested"}
    assert all(i["category_id"] is None and i["transfer_status"] is None for i in items)
    assert len(_review(api, uncategorized="true")) == 6
    assert len(_review(api, account_id=str(account))) == 5
    dated = _review(api, start_date="2026-04-08", end_date="2026-04-10")
    assert sorted(i["description"] for i in dated) == ["FICTIONAL AIRLINE", "PAYMENT - THANK YOU"]
    bad = api.get(
        f"{V1}/transactions/review", params={"start_date": "2026-05-01", "end_date": "2026-04-01"}
    )
    assert bad.status_code == 422

    mine = _by_desc(_review(api, account_id=str(account)))
    grocery = mine["SYNTHETIC GROCERY #12"]
    assert grocery["suggestion"]["reason"] == 'Built-in keyword "GROCERY" (keywords-v1)'
    assert grocery["lineage"]["import_batch_id"] == batch["id"]
    assert grocery["lineage"]["row_number"] == 2  # file line (after the header)

    # Manual override: Dining instead of the suggested Groceries.
    dining = cats["Living / Dining"]["id"]
    resp = api.post(
        f"{V1}/transactions/review/{grocery['event_id']}/category",
        json={"category_id": dining, "expected_entry_id": grocery["entry_id"]},
    )
    assert resp.status_code == 200, resp.json()
    out = resp.json()
    assert_body("transaction_categorized", out)
    assert out["method"] == "manual" and out["changed"] is True
    assert out["previous_entry_id"] == grocery["entry_id"] != out["entry_id"]
    stale = api.post(
        f"{V1}/transactions/review/{grocery['event_id']}/category",
        json={"category_id": dining, "expected_entry_id": grocery["entry_id"]},
    )
    assert error_of(stale) == (
        409,
        "revision_conflict",
        "The transaction changed since it was loaded; reload it.",
        "expected_entry_id",
    )

    with transaction(session_factory) as s:
        original = s.get(JournalEntry, uuid.UUID(grocery["entry_id"]))
        assert original is not None and original.status == "reversed"  # immutable + reversal
        fb = s.scalars(
            select(CategoryFeedback).where(
                CategoryFeedback.event_id == uuid.UUID(grocery["event_id"])
            )
        ).one()
        assert fb.method == "manual"
        assert str(fb.user_category) == dining
        assert str(fb.proposed_category) == cats["Living / Groceries"]["id"]
        assert fb.reviewed_at is not None

    living = _review(api, category_id=cats["Living"]["id"])  # includes subcategories
    assert [i["event_id"] for i in living] == [grocery["event_id"]]
    assert living[0]["category_path"] == "Living / Dining"
    assert living[0]["review_status"] == "manual"
    assert living[0]["flow_group"] == "consumption"

    # A high-priority rule now matches the overridden description...
    groceries = cats["Living / Groceries"]["id"]
    _rule(api, name="Grocery first", category_id=groceries, keywords=["grocery"], priority=0)
    resp = api.post(f"{V1}/transactions/review/apply-suggestions", json={})
    assert resp.status_code == 200, resp.json()
    applied = {a["event_id"] for a in resp.json()["applied"]}
    assert grocery["event_id"] not in applied
    assert len(applied) == 5  # every other (uncategorized) event got its suggestion
    # ...but the manual label is never overwritten.
    after = _by_desc(_review(api, account_id=str(account)))
    assert after["SYNTHETIC GROCERY #12"]["category_path"] == "Living / Dining"
    assert after["SYNTHETIC GROCERY #12"]["review_status"] == "manual"
    returned = after["RETURN: SYNTHETIC GROCERY #12"]
    assert returned["category_path"] == "Living / Groceries"  # user rule beat the keyword
    assert returned["review_status"] == "categorized"
    assert returned["feedback_method"] == "rule_accepted"
    assert _review(api, uncategorized="true") == []
    assert {i["review_status"] for i in _review(api, account_id=str(other_account))} == {
        "categorized"
    }

    # Accepting the current suggestion of an already-categorized event changes nothing.
    again = api.post(
        f"{V1}/transactions/review/{returned['event_id']}/category",
        json={"category_id": groceries},
    )
    assert again.status_code == 200 and again.json()["changed"] is False

    # Lineage: batch, row, original + reversal + replacement entries, feedback history.
    lin = api.get(f"{V1}/transactions/review/{grocery['event_id']}/lineage")
    assert lin.status_code == 200, lin.json()
    body = lin.json()
    assert body["import_batch_id"] == batch["id"] and body["row_number"] == 2
    assert_body("transaction_lineage", body, random=[body["account_label"]])
    assert body["source_type"] is not None and body["staged_row_status"] == "posted"
    kinds = sorted((e["type"], e["active"]) for e in body["entries"])
    assert kinds == [("reversal", False), ("standard", False), ("standard", True)]
    assert [f["method"] for f in body["feedback"]] == ["manual"]

    # Workspace isolation: another workspace cannot see or categorize this event.
    with transaction(session_factory) as s:
        stranger = create_workspace(s, name="Synthetic other workspace").id
    with api_client(settings_db, stranger) as other_api:
        assert other_api.get(f"{V1}/transactions/review").json()["items"] == []
        nope = other_api.get(f"{V1}/transactions/review/{grocery['event_id']}/lineage")
        assert nope.status_code == 404
        nope = other_api.post(
            f"{V1}/transactions/review/{grocery['event_id']}/category",
            json={"category_id": dining},
        )
        assert nope.status_code == 404


def test_review_pagination_cursor(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    _account, batch = _import(api, session_factory, settings_db, ws, 1, 2, 3)
    _approve(api, batch)
    first = api.get(f"{V1}/transactions/review", params={"limit": 2}).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = api.get(
        f"{V1}/transactions/review", params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()
    assert len(second["items"]) == 1 and second["next_cursor"] is None
    dates = [i["booked_date"] for i in first["items"] + second["items"]]
    assert dates == sorted(dates, reverse=True)
    bad = api.get(f"{V1}/transactions/review", params={"cursor": "nope"})
    assert bad.status_code == 422
