"""Import staging, duplicate review and approval against PostgreSQL. SYNTHETIC data only.

Session auth itself is covered by ``test_auth_flow.py``; ``require_auth`` is stubbed with an
owner of the test's workspace so the workspace is still resolved server-side.
"""

from __future__ import annotations

import threading
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.ingestion.approval import ApprovalResult, RowDecision, approve_import
from app.ingestion.examples import CRC_CHECKING, USD_CARD
from app.ingestion.raw_retention import RAW_EXPIRED_REF
from app.jobs.models import Job
from app.ledger.models import EntrySource, JournalEntry, Posting
from app.main import create_app
from app.market_data.models import FxRate, PriceKind
from app.portfolio.batch_sources import batch_source_for
from app.sources.models import ImportBatch, SourceEvent, SourceFile, StagedRow
from tests.support.api import api_client, client_for, login_as
from tests.support.db import recorded_statements
from tests.support.golden import assert_body
from tests.support.imports import (
    USD_NO_ID,
    card_csv,
    card_rows,
    drain,
    make_account,
    make_profile,
    upload,
)
from tests.support.ingestion_fixtures import crc_checking_csv

pytestmark = pytest.mark.integration
V1 = "/api/v1"


def _import(
    api: TestClient,
    factory: sessionmaker[Session],
    settings: Settings,
    data: bytes,
    account_id: uuid.UUID,
    profile_id: uuid.UUID,
) -> dict[str, Any]:
    code, body = upload(api, data, account_id=account_id, profile_id=profile_id)
    assert code == 201, body
    drain(factory, settings)
    got = api.get(f"{V1}/imports/{body['id']}")
    assert got.status_code == 200
    result: dict[str, Any] = got.json()
    return result


def _rows(api: TestClient, import_id: str, **params: str) -> list[dict[str, Any]]:
    resp = api.get(f"{V1}/imports/{import_id}/rows", params=params)
    assert resp.status_code == 200, resp.json()
    items: list[dict[str, Any]] = resp.json()["items"]
    return items


def _approve(api: TestClient, batch: dict[str, Any], **body: Any) -> tuple[int, dict[str, Any]]:
    resp = api.post(
        f"{V1}/imports/{batch['id']}/approve",
        json={"revision": batch["revision"], **body},
    )
    return resp.status_code, resp.json()


def _count(factory: sessionmaker[Session], model: Any, *where: Any) -> int:
    with transaction(factory) as s:
        return int(s.scalar(select(func.count()).select_from(model).where(*where)) or 0)


# --------------------------------------------------------------------------- upload + parse


def test_upload_parse_preview_and_job_status(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    code, body = upload(api, card_csv(card_rows(1, 2, 3)), account_id=account, profile_id=profile)
    assert code == 201
    assert body["status"] == "uploaded" and body["reimport"] is False
    assert body["job"]["state"] == "queued"

    drain(session_factory, settings_db)
    job = api.get(f"{V1}/jobs/{body['job']['id']}").json()
    assert job["state"] == "succeeded" and job["attempts"] == 1
    assert_body("job", job)

    batch = api.get(f"{V1}/imports/{body['id']}").json()
    assert batch["status"] == "validated"
    assert batch["counters"]["rows"] == 3 and batch["counters"]["valid"] == 3
    assert batch["reconciliation"]["status"] == "unverified"  # no balances in a card file
    assert_body("import", batch)
    rows = _rows(api, body["id"])
    assert [r["external_id"] for r in rows] == ["TXN-SYN-0001", "TXN-SYN-0002", "TXN-SYN-0003"]
    assert Decimal(rows[0]["amount"]) == Decimal("-84.17")
    assert rows[0]["booked_date"] == "2026-04-02"

    # The source file is stored encrypted under an opaque ref; no file name, no raw bytes.
    with transaction(session_factory) as s:
        sf = s.scalars(select(SourceFile).where(SourceFile.workspace_id == ws)).one()
        assert len(sf.encrypted_blob_ref) == 32
        raw = (
            settings_db.blob_dir / sf.encrypted_blob_ref[:2] / sf.encrypted_blob_ref
        ).read_bytes()
        assert b"SYNTHETIC GROCERY" not in raw
        staged = s.scalars(select(StagedRow).where(StagedRow.workspace_id == ws)).all()
        assert all(
            r.raw_payload_ref and r.raw_payload_ref.startswith(sf.encrypted_blob_ref)
            for r in staged
        )
        job_row = s.get(Job, uuid.UUID(body["job"]["id"]))
        assert job_row is not None and job_row.resource_id == body["id"]

    # Jobs of other workspaces are invisible.
    assert api.get(f"{V1}/jobs/{uuid.uuid4()}").status_code == 404


def test_exact_file_reimport_is_a_noop(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    data = card_csv(card_rows(1, 2, 3))
    first = _import(api, session_factory, settings_db, data, account, profile)
    code, _ = _approve(api, first)
    assert code == 201

    code, again = upload(api, data, account_id=account, profile_id=profile)
    assert code == 200
    assert again["reimport"] is True and again["id"] == first["id"]
    assert again["status"] == "posted"
    drain(session_factory, settings_db)
    assert _count(session_factory, SourceFile, SourceFile.workspace_id == ws) == 1
    assert _count(session_factory, ImportBatch, ImportBatch.workspace_id == ws) == 1
    assert _count(session_factory, StagedRow, StagedRow.workspace_id == ws) == 3
    assert _count(session_factory, SourceEvent, SourceEvent.workspace_id == ws) == 3
    assert _count(session_factory, Job, Job.workspace_id == ws) == 1


def test_invalid_file_is_rejected_before_storage(
    api: TestClient, session_factory: sessionmaker[Session], ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    code, body = upload(api, b"PK\x03\x04not-a-csv", account_id=account, profile_id=profile)
    assert code == 422 and body["code"] == "signature_mismatch"
    code, body = upload(
        api, card_csv(card_rows(1)), account_id=account, profile_id=profile, filename="x.xlsm"
    )
    assert code == 422 and body["code"] == "macro_content"
    code, body = upload(api, card_csv(card_rows(1)), account_id=uuid.uuid4(), profile_id=profile)
    assert code == 404
    assert _count(session_factory, SourceFile, SourceFile.workspace_id == ws) == 0


def test_whole_file_error_fails_the_batch(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    batch = _import(
        api, session_factory, settings_db, b"Some,Other,Header\n1,2,3\n", account, profile
    )
    assert batch["status"] == "failed"
    assert batch["file_error"] == "missing_columns"
    assert batch["file_error_message"] == (
        "Columns required by the import profile are missing: "
        "Amount, Currency, Description, Posted Date, Transaction Date, Transaction ID."
    )
    code, body = _approve(api, batch)
    assert code == 409 and body["code"] == "import_not_ready"
    assert body["message"] == "This import cannot be approved in its current state."


def test_repeated_column_is_named(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    header, rest = card_csv(card_rows(1)).split(b"\n", 1)
    data = header + b",Amount\n" + rest
    batch = _import(api, session_factory, settings_db, data, account, profile)
    assert batch["file_error"] == "duplicate_columns"
    assert batch["file_error_message"] == (
        "A column mapped by the import profile appears twice: Amount."
    )


def test_file_uploaded_to_the_wrong_account_is_refused_for_another_one(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    wrong = make_account(session_factory, ws)
    right = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    data = card_csv(card_rows(1, 2))
    first = _import(api, session_factory, settings_db, data, wrong, profile)

    # Also once retention removed the raw file: a refused upload must not store it again.
    with transaction(session_factory) as s:
        s.execute(
            update(SourceFile)
            .where(SourceFile.workspace_id == ws)
            .values(encrypted_blob_ref=RAW_EXPIRED_REF)
        )
    blobs = {p for p in settings_db.blob_dir.rglob("*") if p.is_file()}
    code, body = upload(api, data, account_id=right, profile_id=profile)
    assert code == 409, body
    assert body["code"] == "import_account_mismatch" and body["field"] == "account_id"
    assert "different account" in body["message"]
    assert {p for p in settings_db.blob_dir.rglob("*") if p.is_file()} == blobs
    assert _count(session_factory, ImportBatch, ImportBatch.workspace_id == ws) == 1

    # The same account still gets its import back, and the way out named by the message works.
    code, again = upload(api, data, account_id=wrong, profile_id=profile)
    assert code == 200 and again["id"] == first["id"]
    new_version = make_profile(session_factory, ws, USD_CARD)
    corrected = _import(api, session_factory, settings_db, data, right, new_version)
    assert corrected["account_id"] == str(right)
    assert corrected["status"] == "validated" and corrected["counters"]["valid"] == 2


# --------------------------------------------------------------------------- duplicates


def test_overlapping_files_matched_by_stable_id(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    first = _import(
        api, session_factory, settings_db, card_csv(card_rows(1, 2, 3)), account, profile
    )
    assert _approve(api, first)[0] == 201

    second = _import(
        api, session_factory, settings_db, card_csv(card_rows(2, 3, 4, 5)), account, profile
    )
    assert second["status"] == "review_required"
    assert second["counters"]["duplicates"] == 2 and second["counters"]["valid"] == 2
    dups = {d["row_number"]: d for d in second["duplicate_candidates"]}
    assert {d["reason"] for d in dups.values()} == {"external_id_match"}
    assert all(d["matched_source_event_id"] for d in dups.values())

    code, result = _approve(api, second)
    assert code == 201
    assert (result["accepted"], result["skipped"], result["rejected"]) == (2, 2, 0)
    # Five distinct card transactions in total, each booked exactly once.
    assert _count(session_factory, SourceEvent, SourceEvent.workspace_id == ws) == 5
    with transaction(session_factory) as s:
        ids = sorted(
            s.scalars(select(SourceEvent.external_id).where(SourceEvent.workspace_id == ws))
        )
    assert ids == [f"TXN-SYN-000{n}" for n in range(1, 6)]
    skipped = _rows(api, second["id"], status="skipped")
    assert [r["external_id"] for r in skipped] == ["TXN-SYN-0002", "TXN-SYN-0003"]


def test_overlapping_files_without_ids_are_flagged_not_collapsed(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_NO_ID)
    first = _import(api, session_factory, settings_db, card_csv(card_rows(1, 2)), account, profile)
    assert _approve(api, first)[0] == 201

    second = _import(api, session_factory, settings_db, card_csv(card_rows(2, 3)), account, profile)
    assert second["counters"]["duplicate_candidates"] == 1
    [candidate] = second["duplicate_candidates"]
    assert (
        candidate["reason"] == "fingerprint_match" and candidate["status"] == "duplicate_candidate"
    )

    # Candidates are never auto-collapsed: an explicit decision is required.
    code, body = _approve(api, second)
    assert code == 422 and body["code"] == "decision_required"
    # Accepting a candidate is allowed (a real repeat): it becomes occurrence 2.
    code, result = _approve(
        api, second, decisions=[{"row_number": candidate["row_number"], "action": "accept"}]
    )
    assert code == 201 and result["accepted"] == 2
    with transaction(session_factory) as s:
        occurrences = sorted(
            s.scalars(select(SourceEvent.occurrence).where(SourceEvent.workspace_id == ws))
        )
    assert occurrences == [1, 1, 1, 2]


def test_identical_legitimate_rows_in_one_file_are_retained(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_NO_ID)
    row = card_rows(2)[0]
    batch = _import(api, session_factory, settings_db, card_csv([row, row, row]), account, profile)
    assert batch["status"] == "validated" and batch["counters"]["valid"] == 3
    rows = _rows(api, batch["id"])
    assert [r["occurrence_in_file"] for r in rows] == [1, 2, 3]

    code, result = _approve(api, batch)
    assert code == 201 and result["accepted"] == 3
    with transaction(session_factory) as s:
        events = s.scalars(
            select(SourceEvent)
            .where(SourceEvent.workspace_id == ws)
            .order_by(SourceEvent.occurrence)
        ).all()
    assert [e.occurrence for e in events] == [1, 2, 3]
    assert len({e.row_fingerprint for e in events}) == 1


def test_crc_statement_with_repeated_rows_and_fx_rollback(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    """Failure rolls back the whole approval; a retry with the rate then posts everything."""
    account = make_account(session_factory, ws, currency="CRC", card=False)
    profile = make_profile(session_factory, ws, CRC_CHECKING)
    batch = _import(api, session_factory, settings_db, crc_checking_csv(), account, profile)
    assert batch["status"] == "validated" and batch["counters"]["valid"] == 7
    assert batch["reconciliation"]["status"] == "pending"  # balances reported, not approved yet

    code, body = _approve(api, batch)
    assert code == 422 and body["code"] == "fx_rate_required"
    assert _count(session_factory, SourceEvent, SourceEvent.workspace_id == ws) == 0
    assert _count(session_factory, JournalEntry, JournalEntry.workspace_id == ws) == 0
    again = api.get(f"{V1}/imports/{batch['id']}").json()
    assert again["status"] == "validated" and again["revision"] == batch["revision"]
    assert {r["status"] for r in _rows(api, batch["id"])} == {"valid"}

    with transaction(session_factory) as s:
        rate = FxRate(
            base_currency="USD",
            quote_currency="CRC",
            rate_date=date(2026, 3, 1),
            price_kind=PriceKind.REFERENCE,
            rate=Decimal("505.00"),
            source=f"synthetic-{uuid.uuid4().hex[:8]}",
        )
        s.add(rate)
        s.flush()
        rate_id = rate.id
    code, result = _approve(api, batch, fx_rate_id=str(rate_id))
    assert code == 201 and result["accepted"] == 7
    with transaction(session_factory) as s:
        cafe = s.scalars(
            select(SourceEvent.occurrence)
            .where(
                SourceEvent.workspace_id == ws,
                SourceEvent.canonical_payload["description"].astext == "CAFE DEMO",
            )
            .order_by(SourceEvent.occurrence)
        ).all()
        assert list(cafe) == [1, 2]  # identical legitimate repeated purchase kept
        # Every entry balances exactly in book currency and is linked to its source event.
        sums = s.execute(
            select(Posting.entry_id, func.sum(Posting.signed_amount_book))
            .where(Posting.workspace_id == ws)
            .group_by(Posting.entry_id)
        ).all()
        assert len(sums) == 7 and all(total == 0 for _, total in sums)
        assert _count(session_factory, EntrySource, EntrySource.workspace_id == ws) == 7


# --------------------------------------------------------------------------- approval semantics


def test_approval_is_idempotent_and_revision_checked(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    batch = _import(
        api, session_factory, settings_db, card_csv(card_rows(1, 2, 3)), account, profile
    )

    stale = {**batch, "revision": batch["revision"] - 1}
    code, body = _approve(api, stale)
    assert code == 409 and body["code"] == "revision_conflict"
    assert body["message"] == "The import changed since it was loaded; reload it."
    assert body["field"] == "revision"

    decisions = [{"row_number": 2, "action": "reject"}]
    code, first = _approve(api, batch, decisions=decisions)
    assert code == 201 and first["replayed"] is False
    assert (first["accepted"], first["skipped"], first["rejected"]) == (2, 0, 1)
    assert first["status"] == "posted"

    code, replay = _approve(api, batch, decisions=decisions)
    assert code == 200 and replay["replayed"] is True
    assert replay["entry_ids"] == first["entry_ids"]
    code, body = _approve(api, batch)  # different decisions after approval
    assert code == 409 and body["code"] == "already_approved"
    assert body["message"] == "This import was already approved."

    assert _count(session_factory, JournalEntry, JournalEntry.workspace_id == ws) == 2
    rejected = _rows(api, batch["id"], status="rejected")
    assert [r["row_number"] for r in rejected] == [2]  # rejected rows stay visible
    posted = _rows(api, batch["id"], status="posted")
    assert all(r["entry_id"] and r["source_event_id"] for r in posted)


def test_invalid_rows_stay_visible_and_count_as_rejected(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    bad = ("04/02/2026", "13/45/2026", "BROKEN DATE ROW", "10.00", "USD", "TXN-SYN-BAD1")
    batch = _import(
        api, session_factory, settings_db, card_csv([*card_rows(1), bad]), account, profile
    )
    assert batch["status"] == "review_required" and batch["counters"]["invalid"] == 1
    [invalid] = _rows(api, batch["id"], status="invalid")
    assert invalid["error_code"] == "invalid_date" and invalid["row_number"] == 3

    code, body = _approve(api, batch, decisions=[{"row_number": 3, "action": "accept"}])
    assert code == 422 and body["code"] == "invalid_decision"
    code, result = _approve(api, batch)
    assert code == 201 and (result["accepted"], result["rejected"]) == (1, 1)
    assert [r["row_number"] for r in _rows(api, batch["id"], status="invalid")] == [3]


def test_rows_pagination(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    batch = _import(
        api, session_factory, settings_db, card_csv(card_rows(1, 2, 3, 4, 5)), account, profile
    )
    page = api.get(f"{V1}/imports/{batch['id']}/rows", params={"limit": 2}).json()
    seen = [r["row_number"] for r in page["items"]]
    while page["next_cursor"]:
        page = api.get(
            f"{V1}/imports/{batch['id']}/rows", params={"limit": 2, "cursor": page["next_cursor"]}
        ).json()
        seen += [r["row_number"] for r in page["items"]]
    assert seen == [2, 3, 4, 5, 6]
    bad = api.get(f"{V1}/imports/{batch['id']}/rows", params={"cursor": "%%%"})
    assert bad.status_code == 422


def test_concurrent_approvals_commit_once(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    batch = _import(
        api, session_factory, settings_db, card_csv(card_rows(1, 2, 3)), account, profile
    )
    batch_id = uuid.UUID(batch["id"])
    results: list[ApprovalResult] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def worker() -> None:
        try:
            barrier.wait(timeout=10)
            with transaction(session_factory) as s:
                results.append(
                    approve_import(
                        s,
                        ws,
                        batch_id,
                        source_for=batch_source_for,
                        revision=batch["revision"],
                        decisions=[],
                    )
                )
        except BaseException as exc:  # collected for the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert sorted(r.replayed for r in results) == [False, True, True, True]
    assert _count(session_factory, JournalEntry, JournalEntry.workspace_id == ws) == 3
    assert _count(session_factory, SourceEvent, SourceEvent.workspace_id == ws) == 3


def test_review_refreshes_when_another_batch_was_approved_first(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    """Two overlapping files staged before either is approved: the second must be re-reviewed."""
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_NO_ID)
    first = _import(api, session_factory, settings_db, card_csv(card_rows(1, 2)), account, profile)
    second = _import(api, session_factory, settings_db, card_csv(card_rows(2, 3)), account, profile)
    assert second["counters"]["duplicate_candidates"] == 0  # nothing booked yet
    assert _approve(api, first)[0] == 201

    code, body = _approve(api, second)
    assert code == 409 and body["code"] == "review_changed"
    refreshed = api.get(f"{V1}/imports/{second['id']}").json()
    assert refreshed["revision"] == second["revision"] + 1
    assert refreshed["status"] == "review_required"
    assert [d["reason"] for d in refreshed["duplicate_candidates"]] == ["fingerprint_match"]
    row = refreshed["duplicate_candidates"][0]["row_number"]
    code, result = _approve(api, refreshed, decisions=[{"row_number": row, "action": "skip"}])
    assert code == 201 and (result["accepted"], result["skipped"]) == (1, 1)
    assert _count(session_factory, SourceEvent, SourceEvent.workspace_id == ws) == 3


def test_api_isolated_per_workspace(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
) -> None:
    from app.core.workspaces import create_workspace

    with transaction(session_factory) as s:
        other = create_workspace(s, name="Synthetic other workspace").id
    account = make_account(session_factory, other)
    profile = make_profile(session_factory, other, USD_CARD)
    code, _ = upload(api, card_csv(card_rows(1)), account_id=account, profile_id=profile)
    assert code == 404  # the other workspace's account is not visible
    with api_client(settings_db, other) as other_api:
        _, body = upload(other_api, card_csv(card_rows(1)), account_id=account, profile_id=profile)
    assert api.get(f"{V1}/imports/{body['id']}").status_code == 404
    assert api.get(f"{V1}/imports/{body['id']}/rows").status_code == 404
    assert api.post(f"{V1}/imports/{body['id']}/approve", json={"revision": 1}).status_code == 404
    drain(session_factory, settings_db)


def test_approve_unknown_row_decision_rejected(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    batch = _import(api, session_factory, settings_db, card_csv(card_rows(1)), account, profile)
    code, body = _approve(api, batch, decisions=[{"row_number": 99, "action": "accept"}])
    assert code == 422 and body["code"] == "unknown_row"
    with transaction(session_factory) as s:
        assert (
            s.scalar(
                select(func.count()).select_from(SourceEvent).where(SourceEvent.workspace_id == ws)
            )
            == 0
        )
    _ = RowDecision  # public type used by service callers


# --------------------------------------------------------------------------- UI support (WI-06)


def test_import_history_lists_newest_first_and_is_workspace_scoped(
    api: TestClient,
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
) -> None:
    from app.core.workspaces import create_workspace

    account = make_account(session_factory, ws)
    other_account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    first = _import(api, session_factory, settings_db, card_csv(card_rows(1)), account, profile)
    second = _import(
        api, session_factory, settings_db, card_csv(card_rows(2, 3)), other_account, profile
    )

    resp = api.get(f"{V1}/imports")
    assert resp.status_code == 200
    items = resp.json()
    assert [i["id"] for i in items] == [second["id"], first["id"]]
    top = items[0]
    assert top["status"] == second["status"]
    assert top["reconciliation_status"] == second["reconciliation"]["status"]
    assert top["counters"]["rows"] == 2
    assert top["job"]["state"] == "succeeded"
    assert_body("imports", items)

    filtered = api.get(f"{V1}/imports", params={"account_id": str(account)}).json()
    assert [i["id"] for i in filtered] == [first["id"]]
    assert len(api.get(f"{V1}/imports", params={"limit": 1}).json()) == 1

    with transaction(session_factory) as s:
        other = create_workspace(s, name="Synthetic other workspace").id
    with api_client(settings_db, other) as other_api:
        assert other_api.get(f"{V1}/imports").json() == []


def test_import_history_runs_as_many_queries_for_many_imports_as_for_one(
    session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_CARD)
    app = create_app(settings_db)
    login_as(app, ws)
    statements: dict[int, list[str]] = {}
    with client_for(app) as api:
        uploads = []
        for n in range(1, 5):
            code, body = upload(api, card_csv(card_rows(n)), account_id=account, profile_id=profile)
            assert code == 201
            uploads.append(body)
        for limit in (1, 4):
            with recorded_statements(app.state.engine) as seen:
                items = api.get(f"{V1}/imports", params={"limit": limit}).json()
            assert len(items) == limit
            statements[limit] = seen
    assert len(statements[4]) == len(statements[1]), statements[4]

    # Every import still shows its own job.
    assert {i["id"]: i["job"] for i in items} == {u["id"]: u["job"] for u in uploads}


def test_duplicate_candidate_rows_include_the_matched_existing_event(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> None:
    account = make_account(session_factory, ws)
    profile = make_profile(session_factory, ws, USD_NO_ID)
    first = _import(api, session_factory, settings_db, card_csv(card_rows(1, 2)), account, profile)
    assert _approve(api, first)[0] == 201

    second = _import(api, session_factory, settings_db, card_csv(card_rows(2, 3)), account, profile)
    [candidate] = _rows(api, second["id"], status="duplicate_candidate")
    [original] = [r for r in _rows(api, first["id"]) if r["status"] == "posted"][1:]
    assert_body("import_row_duplicate", candidate)
    matched = candidate["duplicate"]["matched_event"]
    assert matched is not None
    assert matched["id"] == candidate["duplicate"]["matched_source_event_id"]
    assert matched["import_batch_id"] == first["id"]
    assert matched["amount"] == original["amount"] == candidate["amount"]
    assert matched["booked_date"] == original["booked_date"]
    assert matched["description"] == original["description"]
    assert matched["occurrence"] == 1
    assert isinstance(matched["amount"], str)
