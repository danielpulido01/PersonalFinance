"""What an approval stores and replays, for statement and broker imports (SYNTHETIC data only).

Both kinds go through one procedure. These tests hold on to the parts that are stored and
compared later (idempotency keys, digests, counters, audit trail) and to the parts that differ on
purpose (posting order, locks, which request fields apply).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.models import AuditEvent
from app.ingestion.examples import IBKR_FLEX, USD_CARD
from app.ingestion.models import ImportBatch, SourceEvent, StagedRow
from app.ingestion.profile_service import create_profile_version
from app.ledger.models import JournalEntry
from app.ledger.service import entry_id_for_key
from app.portfolio import broker_import
from tests.support import ibkr_fixtures as fx
from tests.support.imports import card_csv, card_rows, drain, make_account, make_profile, upload

pytestmark = pytest.mark.integration

V1 = "/api/v1"
Import = Callable[[bytes], dict[str, Any]]


@pytest.fixture
def statement(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> Import:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)

    def run(data: bytes) -> dict[str, Any]:
        code, body = upload(api, data, account_id=account, profile_id=profile)
        assert code == 201, body
        drain(session_factory, settings_db)
        result: dict[str, Any] = api.get(f"{V1}/imports/{body['id']}").json()
        return result

    return run


@pytest.fixture
def broker(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> Import:
    with session_factory() as s, s.begin():
        profile = create_profile_version(
            s, workspace_id=ws, name="Synthetic IBKR Flex", configuration=IBKR_FLEX
        ).id

    def run(data: bytes) -> dict[str, Any]:
        resp = api.post(
            f"{V1}/imports",
            files={"file": ("synthetic.xml", data, "application/xml")},
            data={"profile_id": str(profile)},
        )
        assert resp.status_code == 201, resp.text
        drain(session_factory, settings_db)
        result: dict[str, Any] = api.get(f"{V1}/imports/{resp.json()['id']}").json()
        return result

    return run


def _approve(api: TestClient, batch: dict[str, Any], **body: Any) -> tuple[int, dict[str, Any]]:
    resp = api.post(
        f"{V1}/imports/{batch['id']}/approve", json={"revision": batch["revision"], **body}
    )
    return resp.status_code, resp.json()


def _batch(s: Session, batch: dict[str, Any]) -> ImportBatch:
    return s.get_one(ImportBatch, uuid.UUID(batch["id"]))


def _staged(s: Session, batch: dict[str, Any]) -> dict[int, StagedRow]:
    rows = s.scalars(select(StagedRow).where(StagedRow.batch_id == uuid.UUID(batch["id"])))
    return {r.row_number: r for r in rows}


def _entries(s: Session, ws: uuid.UUID) -> set[uuid.UUID]:
    return set(s.scalars(select(JournalEntry.id).where(JournalEntry.workspace_id == ws)))


def _entry_dates(s: Session, entry_ids: list[str]) -> list[date]:
    return [s.get_one(JournalEntry, uuid.UUID(e)).effective_date for e in entry_ids]


def _audit(s: Session, batch: dict[str, Any]) -> list[tuple[str, str, str | None]]:
    rows = s.scalars(
        select(AuditEvent).where(
            AuditEvent.entity_type == "import_batch",
            AuditEvent.entity_id == uuid.UUID(batch["id"]),
        )
    )
    return sorted((r.action, r.actor, r.reason_code) for r in rows)


def test_statement_rows_post_in_file_order_under_their_row_key(
    api: TestClient, session_factory: sessionmaker[Session], ws: uuid.UUID, statement: Import
) -> None:
    batch = statement(card_csv(card_rows(4, 1, 3, 2)))  # not in date order
    assert (batch["status"], batch["revision"]) == ("validated", 2)
    code, result = _approve(api, batch, decisions=[{"row_number": 4, "action": "reject"}])
    assert (code, result["status"], result["revision"]) == (201, "posted", 3)
    assert (result["accepted"], result["skipped"], result["rejected"]) == (3, 0, 1)

    with session_factory() as s:
        # An entry's id is derived from its idempotency key.
        assert result["entry_ids"] == [
            str(entry_id_for_key(ws, f"import:{batch['id']}:row:{n}")) for n in (2, 3, 5)
        ]
        assert _entry_dates(s, result["entry_ids"]) == [
            date(2026, 4, 10),
            date(2026, 4, 2),
            date(2026, 4, 3),
        ]
        stored = _batch(s, batch)
        approval = dict(stored.counters["approval"])
        assert len(approval.pop("digest")) == 64
        assert approval == {
            "approved_revision": 2,
            "accepted": 3,
            "skipped": 0,
            "rejected": 1,
            "entry_ids": result["entry_ids"],
        }
        rows = _staged(s, batch)
        assert [rows[n].status for n in (2, 3, 4, 5)] == ["posted", "posted", "rejected", "posted"]
        assert all(rows[n].normalized["occurrence_in_file"] == 1 for n in rows)
        assert _audit(s, batch) == [
            ("import_batch.approved", "owner", None),
            ("import_batch.created", "owner", None),
            ("import_batch.parsed", "worker", None),
            ("import_batch.reconciled", "system", "unverified"),
        ]


def test_broker_events_post_in_date_order_under_their_event_key(
    api: TestClient, session_factory: sessionmaker[Session], ws: uuid.UUID, broker: Import
) -> None:
    batch = broker(fx.golden())
    assert (batch["status"], batch["revision"]) == ("validated", 2)
    code, result = _approve(api, batch)
    assert (code, result["revision"]) == (201, 3)

    with session_factory() as s:
        rows = _staged(s, batch)
        posted = [r for r in rows.values() if r.status == "posted"]
        assert len(posted) == 5
        for r in posted:
            key = f"broker:{r.normalized['source_event_id']}"
            assert r.normalized["entry_id"] == str(entry_id_for_key(ws, key))
        # Entries are listed in file order, but events are created in date order.
        assert result["entry_ids"] == [
            r.normalized["entry_id"] for _, r in sorted(rows.items()) if r.status == "posted"
        ]
        created = s.scalars(
            select(SourceEvent.booked_date)
            .where(SourceEvent.import_batch_id == uuid.UUID(batch["id"]))
            .order_by(text("xmin::text::bigint"), text("ctid"))
        ).all()
        assert len(created) == 6 and list(created) == sorted(created)
        file_order = [r.normalized["booked_date"] for _, r in sorted(rows.items())]
        assert file_order != sorted(file_order)
        assert all("occurrence_in_file" not in r.normalized for r in rows.values())

        stored = _batch(s, batch)
        approval = dict(stored.counters["approval"])
        assert len(approval.pop("digest")) == 64
        assert approval == {
            "approved_revision": 2,
            "accepted": 5,
            "skipped": 0,
            "rejected": 0,
            "needs_review": 1,
            "entry_ids": result["entry_ids"],
        }
        assert set(stored.counters["reconciliation"]) == {"status", "items"}
        assert stored.status == result["status"]
        assert _audit(s, batch) == [
            ("import_batch.approved", "owner", None),
            ("import_batch.created", "owner", None),
            ("import_batch.parsed", "worker", None),
        ]


@pytest.mark.parametrize("kind", ["statement", "broker"])
def test_replay_returns_the_stored_outcome_and_writes_nothing(
    api: TestClient,
    session_factory: sessionmaker[Session],
    ws: uuid.UUID,
    request: pytest.FixtureRequest,
    kind: str,
) -> None:
    run: Import = request.getfixturevalue(kind)
    batch = run(card_csv(card_rows(1, 2)) if kind == "statement" else fx.golden())
    body: dict[str, Any] = {"accept_suggestions": True}
    code, first = _approve(api, batch, **body)
    assert code == 201 and first["replayed"] is False
    with session_factory() as s:
        before = (_audit(s, batch), _entries(s, ws), _batch(s, batch).counters)
    code, again = _approve(api, batch, **body)
    assert code == 200 and again == {**first, "replayed": True}
    with session_factory() as s:
        assert (_audit(s, batch), _entries(s, ws), _batch(s, batch).counters) == before
    # The request is compared as sent, also where a field has no effect (broker).
    code, other = _approve(api, batch)
    assert (code, other["code"]) == (409, "already_approved")


def test_broker_approval_accepts_and_ignores_categories(
    api: TestClient, session_factory: sessionmaker[Session], broker: Import
) -> None:
    batch = broker(fx.golden())
    with session_factory() as s:
        first, second = sorted(_staged(s, batch))[:2]
    decisions = [
        {"row_number": first, "action": "accept", "category_id": str(uuid.uuid4())},
        {"row_number": second, "action": "reject", "category_id": str(uuid.uuid4())},
    ]
    code, result = _approve(api, batch, decisions=decisions, accept_suggestions=True)
    assert code == 201, result
    assert result["rejected"] == 1
    with session_factory() as s:
        assert all("category_id" not in r.normalized for r in _staged(s, batch).values())


def test_statement_approval_validates_categories(
    api: TestClient, session_factory: sessionmaker[Session], statement: Import
) -> None:
    batch = statement(card_csv(card_rows(1, 2)))
    unknown = {"row_number": 2, "action": "accept", "category_id": str(uuid.uuid4())}
    code, body = _approve(api, batch, decisions=[unknown])
    assert (code, body["code"], body["field"]) == (
        422,
        "unknown_category",
        "decisions.0.category_id",
    )
    assert body["message"] == "The category does not exist or is inactive."
    code, body = _approve(api, batch, decisions=[{**unknown, "action": "reject"}])
    assert (code, body["code"], body["field"]) == (422, "invalid_decision", "decisions.0")
    assert body["message"] == "Only accepted rows can be given a category."
    assert api.get(f"{V1}/imports/{batch['id']}").json()["status"] == "validated"


def test_broker_aliases_are_locked_in_sorted_order(
    api: TestClient, ws: uuid.UUID, broker: Import, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = [
        (fx._stmt(account), fx.sections(account=account, trades=(), cash_rows=(), positions=()))
        for account in (fx.ACCOUNT_ID, fx.SECOND_ACCOUNT_ID)
    ]
    batch = broker(fx.render(both))
    taken: list[str] = []
    real = broker_import.advisory_xact_lock

    def record(session: Session, key: str) -> None:
        taken.append(key)
        real(session, key)

    monkeypatch.setattr(broker_import, "advisory_xact_lock", record)
    code, body = _approve(api, batch)
    assert code == 201, body
    lanes = [k for k in taken if k.startswith(f"import_broker:{ws}:")]
    assert len(lanes) == 2 and lanes == sorted(lanes)


@pytest.mark.parametrize("kind", ["statement", "broker"])
def test_changed_review_stops_the_approval_and_is_saved_once(
    api: TestClient,
    session_factory: sessionmaker[Session],
    request: pytest.FixtureRequest,
    kind: str,
) -> None:
    """Two overlapping files, both read before either is approved."""
    run: Import = request.getfixturevalue(kind)
    if kind == "statement":
        files = card_csv(card_rows(1, 2)), card_csv(card_rows(2, 3))
    else:
        files = fx.success(), fx.success() + b"\n"
    first, second = (run(data) for data in files)
    assert second["revision"] == 2
    assert _approve(api, first)[0] == 201

    code, body = _approve(api, second)
    assert (code, body["code"]) == (409, "review_changed")
    refreshed = api.get(f"{V1}/imports/{second['id']}").json()
    assert (refreshed["status"], refreshed["revision"]) == ("review_required", 3)
    assert refreshed["counters"]["duplicates"] > 0
    with session_factory() as s:
        actions = [a for a in _audit(s, second) if "review" in a[0]]
        assert actions == [("import_batch.review_refreshed", "system", None)]
    code, result = _approve(api, refreshed)
    assert (code, result["revision"]) == (201, 4)
    assert result["skipped"] == refreshed["counters"]["duplicates"]


def test_a_broker_batch_stored_by_older_code_can_be_approved(
    api: TestClient, session_factory: sessionmaker[Session], broker: Import
) -> None:
    """Rows and counters as written before issue #53 are approved with the same result."""
    batch = broker(fx.stored_report())
    stored = fx.stored_batch()
    with session_factory() as s, s.begin():
        row = _batch(s, batch)
        row.counters = {**row.counters, "broker": stored["counters"]}
        staged = _staged(s, batch)
        assert sorted(staged) == [r["row_number"] for r in stored["rows"]]
        for old in stored["rows"]:
            current = staged[old["row_number"]]
            assert (current.external_id, current.fingerprint) == (
                old["external_id"],
                old["fingerprint"],
            )
            current.normalized = {
                **old["normalized"],
                "duplicate": current.normalized["duplicate"],
            }
    overlap = next(r["row_number"] for r in stored["rows"] if r["external_id"] == "7000099")
    code, result = _approve(api, batch, decisions=[{"row_number": overlap, "action": "skip"}])
    assert code == 201, result
    with session_factory() as s:
        rows = _staged(s, batch)
        kept = {
            r.external_id: r.normalized["review_reason"]
            for r in rows.values()
            if r.status == "needs_review"
        }
        # The action is the last row of the file, and still blocks the sale of the same day.
        assert kept == {
            "8000002": "unsupported_corporate_action",
            "5000002": "corporate_action_blocked",
        }
        assert rows[overlap].status == "skipped"
        assert all(
            r.status == "posted"
            for n, r in rows.items()
            if n != overlap and r.external_id not in kept
        )
        event = s.get_one(
            SourceEvent,
            uuid.UUID(
                next(r for r in rows.values() if r.external_id == "8000002").normalized[
                    "source_event_id"
                ]
            ),
        )
        assert (event.source_namespace, event.booked_date) == (
            "ibkr_corporate_action",
            date(2026, 4, 13),
        )
    items = api.get(f"{V1}/imports/{batch['id']}").json()["reconciliation"]["items"]
    checks = ("kind", "status", "reported", "computed", "pending", "reasons")
    assert [tuple(i[c] for c in checks) for i in items] == [
        ("position", "blocked", "6", "6.000000000000", None, ["unsupported_corporate_action"]),
        ("position", "matched", "5", "5.000000000000", None, []),
        (
            "cash",
            "discrepancy",
            "3979.16272",
            "3537.66272000",
            "439",
            ["balance_differs", "events_pending_review"],
        ),
    ]


# --------------------------------------------------------------------------- what a parse stores


def test_parsed_statement_rows_and_counters(
    session_factory: sessionmaker[Session], statement: Import
) -> None:
    good, bad, mismatch = card_rows(1, 2, 3)
    bad = (bad[0], "not a date", bad[2], "x", bad[4], bad[5])
    mismatch = (*mismatch[:4], "CRC", mismatch[5])
    batch = statement(card_csv([good, bad, mismatch, good]))
    with session_factory() as s:
        rows = _staged(s, batch)
        stored = _batch(s, batch)
        assert [(n, r.status, r.error_code) for n, r in sorted(rows.items())] == [
            (2, "valid", None),
            (3, "invalid", "invalid_date"),
            (4, "invalid", "account_currency_mismatch"),
            (5, "duplicate", None),
        ]
        assert rows[3].normalized == {
            "errors": [
                {"code": "invalid_date", "column": "Posted Date"},
                {"code": "invalid_decimal", "column": "Amount"},
            ]
        }
        assert (rows[3].fingerprint, rows[3].external_id) == (None, None)
        assert rows[4].normalized["errors"] == [
            {"code": "account_currency_mismatch", "column": "currency"}
        ]
        assert rows[4].fingerprint and rows[4].external_id == "TXN-SYN-0003"
        assert "duplicate" not in rows[4].normalized
        assert rows[2].normalized["duplicate"] is None
        assert rows[5].normalized["duplicate"] == {
            "reason": "external_id_repeated_in_file",
            "matched_source_event_id": None,
        }
        assert [rows[n].normalized["occurrence_in_file"] for n in (2, 5)] == [1, 2]
        ref = rows[2].raw_payload_ref or ""
        assert [r.raw_payload_ref for _, r in sorted(rows.items())] == [
            ref.replace("#row=2", f"#row={n}") for n in (2, 3, 4, 5)
        ]
        assert stored.counters == {
            "rows": 4,
            "valid": 1,
            "invalid": 2,
            "duplicates": 1,
            "duplicate_candidates": 0,
            "balances_reported": 0,
            "period_start": None,
            "period_end": None,
            "statement_balances": {},
        }
        assert (stored.status, stored.reconciliation_status, stored.revision) == (
            "review_required",
            "unverified",
            2,
        )


def test_parsed_broker_rows_and_counters(
    session_factory: sessionmaker[Session], broker: Import
) -> None:
    broken = fx.cash("7000098", "Other Fees", "abc", "20260403", "SYNTHETIC BROKEN ROW")
    batch = broker(fx.render([(fx._stmt(), fx.sections(cash_rows=[*fx.CASH, broken]))]))
    with session_factory() as s:
        rows = _staged(s, batch)
        stored = _batch(s, batch)
        (invalid,) = [r for r in rows.values() if r.status == "invalid"]
        assert invalid.normalized == {
            "errors": [
                {"code": "invalid_decimal", "column": "amount", "section": "CashTransactions"}
            ]
        }
        valid = next(r for r in rows.values() if r.status == "valid")
        assert valid.normalized["duplicate"] is None
        assert "occurrence_in_file" not in valid.normalized
        counters = dict(stored.counters)
        assert set(counters.pop("broker")) == {
            "sections_reported",
            "accounts",
            "instruments",
            "positions",
            "balances",
            "issues",
            "period_start",
            "period_end",
        }
        assert counters == {
            "rows": len(rows),
            "valid": len(rows) - 1,
            "invalid": 1,
            "duplicates": 0,
            "duplicate_candidates": 0,
            "issues": len(stored.counters["broker"]["issues"]),
            "balances_reported": len(stored.counters["broker"]["balances"]),
            "positions_reported": len(stored.counters["broker"]["positions"]),
            "period_start": "2026-04-01",
            "period_end": "2026-04-30",
        }
        assert (stored.status, stored.reconciliation_status, stored.revision) == (
            "review_required",
            "pending",
            2,
        )


def test_a_report_with_issues_needs_review_without_bad_or_repeated_rows(broker: Import) -> None:
    batch = broker(fx.corporate_action())
    counters = batch["counters"]
    assert (counters["invalid"], counters["duplicates"], counters["duplicate_candidates"]) == (
        0,
        0,
        0,
    )
    assert counters["issues"] > 0 and batch["status"] == "review_required"
