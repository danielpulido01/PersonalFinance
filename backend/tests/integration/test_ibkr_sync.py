"""IBKR Flex Web Service sync + manual Flex XML upload against PostgreSQL.

SYNTHETIC data only: statements come from ``tests.support.ibkr_fixtures`` and Flex Web Service
responses from ``tests.support.ibkr_flex_ws_fixtures`` (respx; no network).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.models import Workspace
from app.ingestion import ibkr_sync
from app.ingestion.enums import SourceType
from app.ingestion.ibkr_flex_client import FlexRateLimiter, IbkrFlexClient, build_flex_client
from app.ingestion.models import ImportBatch, SourceFile, StagedRow
from app.jobs.enums import JobState
from app.jobs.models import Job
from tests.support import ibkr_fixtures as statements
from tests.support.ibkr_flex_ws_fixtures import (
    FAKE_QUERY_ID,
    FAKE_TOKEN,
    GET_URL,
    MALFORMED,
    REFERENCE_CODE,
    SEND_URL,
    pending,
    send_success,
    token_expired,
)
from tests.support.imports import api_client, drain, import_settings

pytestmark = pytest.mark.integration
V1 = "/api/v1"
PERIOD = {"from_date": "2026-04-01", "to_date": "2026-04-30"}


class _FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(scope="module")
def blob_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("ibkr-blobs")


@pytest.fixture
def plain_settings(postgres_url: str, blob_dir: Path) -> Settings:
    return import_settings(postgres_url, blob_dir)


@pytest.fixture
def flex_settings(plain_settings: Settings) -> Settings:
    return plain_settings.model_copy(
        update={
            "ibkr_flex_token": SecretStr(FAKE_TOKEN),
            "ibkr_flex_query_id": SecretStr(FAKE_QUERY_ID),
            "ibkr_flex_max_attempts": 3,
        }
    )


@pytest.fixture
def fake_time(monkeypatch: pytest.MonkeyPatch) -> _FakeTime:
    """Jobs build clients with a fake clock/sleep (no real waiting, no network)."""
    fake = _FakeTime()

    def factory(settings: Settings) -> IbkrFlexClient:
        limiter = FlexRateLimiter(clock=fake.clock, sleep=fake.sleep)
        return build_flex_client(settings, sleep=fake.sleep, limiter=limiter)

    monkeypatch.setattr(ibkr_sync, "client_factory", factory)
    return fake


@pytest.fixture
def ws(new_workspace: Workspace) -> uuid.UUID:
    return new_workspace.id


@pytest.fixture
def api(flex_settings: Settings, ws: uuid.UUID) -> Iterator[TestClient]:
    with api_client(flex_settings, ws) as client:
        yield client


@pytest.fixture
def manual_api(plain_settings: Settings, ws: uuid.UUID) -> Iterator[TestClient]:
    with api_client(plain_settings, ws) as client:
        yield client


def _mock_flex(
    get_side: list[httpx.Response], send_side: list[httpx.Response] | None = None
) -> None:
    respx.get(SEND_URL).mock(side_effect=send_side or [xml(send_success())])
    respx.get(GET_URL).mock(side_effect=get_side)


def xml(body: bytes) -> httpx.Response:
    return httpx.Response(200, content=body, headers={"Content-Type": "text/xml"})


def _start(api: TestClient, period: dict[str, str] = PERIOD) -> dict[str, Any]:
    response = api.post(f"{V1}/sync/ibkr", json=period)
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


def _job(factory: sessionmaker[Session], job_id: str) -> Job:
    with factory() as s:
        job = s.get(Job, uuid.UUID(job_id))
        assert job is not None
        s.expunge(job)
        return job


def _retire(factory: sessionmaker[Session], job_id: str) -> None:
    """Keep a retry-scheduled job from running in later tests."""
    with factory() as s, s.begin():
        s.execute(update(Job).where(Job.id == uuid.UUID(job_id)).values(state=JobState.CANCELLED))


def _source_files(factory: sessionmaker[Session], ws: uuid.UUID) -> list[SourceFile]:
    with factory() as s:
        return list(s.scalars(select(SourceFile).where(SourceFile.workspace_id == ws)))


# --------------------------------------------------------------------------- sync success


@respx.mock
def test_sync_success_stages_like_manual_upload(
    api: TestClient,
    manual_api: TestClient,
    session_factory: sessionmaker[Session],
    flex_settings: Settings,
    fake_time: _FakeTime,
    ws: uuid.UUID,
    blob_dir: Path,
) -> None:
    body = statements.success()
    _mock_flex([xml(pending()), xml(body)])

    started = _start(api)
    assert started["job"]["job_type"] == "ibkr.flex_sync"
    assert started["requested_from"] == "2026-04-01"
    assert started["import_id"] is None
    drain(session_factory, flex_settings)

    sync = api.get(f"{V1}/sync/ibkr/{started['job']['id']}").json()
    assert sync["job"]["state"] == "succeeded"
    assert sync["coverage"] == {
        "requested_from": "2026-04-01",
        "requested_to": "2026-04-30",
        "actual_from": "2026-04-01",
        "actual_to": "2026-04-30",
        "coverage": "complete",
        "missing_inputs": [],
    }
    imported = api.get(f"{V1}/imports/{sync['import_id']}").json()
    assert imported["status"] == "validated"  # broker staging (WI-15): nothing needs review
    assert imported["account_id"] is None
    assert imported["job"]["state"] == "succeeded"
    assert imported["period_start"] == "2026-04-01"
    assert imported["counters"]["rows"] > 0
    assert imported["counters"]["invalid"] == 0

    # Saved encrypted once: one source file, ciphertext on disk, never the plaintext.
    files = _source_files(session_factory, ws)
    assert len(files) == 1 and files[0].source_type == SourceType.IBKR_FLEX_XML
    assert files[0].byte_size == len(body)
    blobs = [p.read_bytes() for p in blob_dir.rglob("*") if p.is_file()]
    assert blobs and all(b"FlexQueryResponse" not in b for b in blobs)

    # Manual upload of the very same bytes is the same source and the same import.
    manual = manual_api.post(
        f"{V1}/imports/ibkr-flex",
        files={"file": ("synthetic_flex.xml", body, "application/xml")},
    )
    assert manual.status_code == 200, manual.text
    assert manual.json()["id"] == sync["import_id"]
    assert manual.json()["reimport"] is True
    assert len(_source_files(session_factory, ws)) == 1

    rows = api.get(f"{V1}/imports/{sync['import_id']}/rows").json()["items"]
    assert {r["status"] for r in rows} == {"valid"}
    with session_factory() as s:
        staged = list(
            s.scalars(select(StagedRow).where(StagedRow.batch_id == uuid.UUID(sync["import_id"])))
        )
    kinds = {r.normalized["event_type"] for r in staged}
    assert kinds == {"broker_trade", "broker_cash"}
    assert all(statements.ACCOUNT_ID not in str(r.normalized) for r in staged)  # aliased


@respx.mock
def test_sync_records_partial_coverage(
    api: TestClient,
    session_factory: sessionmaker[Session],
    flex_settings: Settings,
    fake_time: _FakeTime,
) -> None:
    _mock_flex([xml(statements.duplicated_executions())])
    started = _start(api, {"from_date": "2026-03-15", "to_date": "2026-05-10"})
    drain(session_factory, flex_settings)
    sync = api.get(f"{V1}/sync/ibkr/{started['job']['id']}").json()
    assert sync["coverage"]["coverage"] == "partial"
    assert sync["coverage"]["missing_inputs"] == ["period_start", "period_end"]


@respx.mock
def test_active_sync_is_reused(
    api: TestClient, session_factory: sessionmaker[Session], fake_time: _FakeTime
) -> None:
    first = _start(api)
    again = api.post(f"{V1}/sync/ibkr", json={"from_date": "2026-01-01", "to_date": "2026-01-31"})
    assert again.status_code == 200
    assert again.json()["reused"] is True
    assert again.json()["job"]["id"] == first["job"]["id"]
    _retire(session_factory, first["job"]["id"])


# --------------------------------------------------------------------------- failures


@respx.mock
def test_expired_token_fails_without_retry(
    api: TestClient,
    session_factory: sessionmaker[Session],
    flex_settings: Settings,
    fake_time: _FakeTime,
    ws: uuid.UUID,
) -> None:
    send = respx.get(SEND_URL).mock(return_value=xml(token_expired()))
    started = _start(api)
    drain(session_factory, flex_settings)
    job = _job(session_factory, started["job"]["id"])
    assert job.state == JobState.FAILED
    assert job.error_code == "ibkr_token_expired"
    assert send.call_count == 1
    assert _source_files(session_factory, ws) == []


@respx.mock
def test_too_many_attempts_is_retried_by_queue_then_capped(
    api: TestClient,
    session_factory: sessionmaker[Session],
    flex_settings: Settings,
    fake_time: _FakeTime,
    ws: uuid.UUID,
) -> None:
    _mock_flex([xml(pending())] * 3)
    started = _start(api)
    drain(session_factory, flex_settings)
    job = _job(session_factory, started["job"]["id"])
    assert job.state == JobState.QUEUED  # retry later with backoff
    assert job.error_code == "ibkr_flex_attempts_exhausted"
    assert job.attempts == 1 and job.max_attempts == ibkr_sync.SYNC_MAX_ATTEMPTS
    assert respx.get(GET_URL).call_count == flex_settings.ibkr_flex_max_attempts
    assert _source_files(session_factory, ws) == []
    _retire(session_factory, started["job"]["id"])


@respx.mock
def test_malformed_statement_fails(
    api: TestClient,
    session_factory: sessionmaker[Session],
    flex_settings: Settings,
    fake_time: _FakeTime,
    ws: uuid.UUID,
) -> None:
    _mock_flex([xml(statements.malformed())])
    started = _start(api)
    drain(session_factory, flex_settings)
    job = _job(session_factory, started["job"]["id"])
    assert job.state == JobState.FAILED
    assert job.error_code == "ibkr_flex_malformed_response"
    assert _source_files(session_factory, ws) == []


@respx.mock
def test_no_token_in_logs_during_sync(
    api: TestClient,
    session_factory: sessionmaker[Session],
    flex_settings: Settings,
    fake_time: _FakeTime,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _mock_flex([xml(pending()), xml(statements.success())], [xml(MALFORMED), xml(send_success())])
    started = _start(api)
    drain(session_factory, flex_settings)
    # The MALFORMED SendRequest fails the first job; run a second successful one.
    second = _start(api)
    drain(session_factory, flex_settings)
    assert _job(session_factory, started["job"]["id"]).state == JobState.FAILED
    assert _job(session_factory, second["job"]["id"]).state == JobState.SUCCEEDED
    assert any(r.name == "httpx" for r in caplog.records)
    for secret in (FAKE_TOKEN, FAKE_QUERY_ID, REFERENCE_CODE):
        assert secret not in caplog.text
        assert all(secret not in str(r.__dict__) for r in caplog.records)


# --------------------------------------------------------------------------- API guards


def test_sync_requires_configuration(manual_api: TestClient) -> None:
    response = manual_api.post(f"{V1}/sync/ibkr", json=PERIOD)
    assert response.status_code == 409
    assert response.json()["code"] == "ibkr_not_configured"


@pytest.mark.parametrize(
    ("period", "code"),
    [
        ({"from_date": "2026-04-30", "to_date": "2026-04-01"}, "from_after_to"),
        ({"from_date": "2025-01-01", "to_date": "2026-04-30"}, "period_too_long"),
        ({"from_date": "2026-04-01", "to_date": "2999-01-01"}, "period_in_future"),
    ],
)
def test_sync_period_is_bounded(api: TestClient, period: dict[str, str], code: str) -> None:
    response = api.post(f"{V1}/sync/ibkr", json=period)
    assert response.status_code == 422
    assert response.json()["code"] == code


def test_unknown_sync_is_404(api: TestClient) -> None:
    assert api.get(f"{V1}/sync/ibkr/{uuid.uuid4()}").status_code == 404


# --------------------------------------------------------------------------- manual fallback


def test_manual_upload_fallback_without_credentials(
    manual_api: TestClient,
    session_factory: sessionmaker[Session],
    plain_settings: Settings,
) -> None:
    created = manual_api.post(
        f"{V1}/imports/ibkr-flex",
        files={"file": ("statement.xml", statements.corporate_action(), "application/xml")},
    )
    assert created.status_code == 201, created.text
    assert created.json()["reimport"] is False
    drain(session_factory, plain_settings)
    imported = manual_api.get(f"{V1}/imports/{created.json()['id']}").json()
    assert imported["status"] == "review_required"
    with session_factory() as s:
        batch = s.get(ImportBatch, uuid.UUID(created.json()["id"]))
        assert batch is not None
        assert "unsupported_corporate_action" in {
            i["code"] for i in batch.counters["broker"]["issues"]
        }
        assert "sync" not in batch.counters
    # Profile-less broker batches are mapped to the ledger like profile-based ones (WI-15).
    approve = manual_api.post(
        f"{V1}/imports/{created.json()['id']}/approve",
        json={"revision": imported["revision"]},
    )
    assert approve.status_code == 201, approve.text
    assert approve.json()["status"] == "posted"
    assert approve.json()["accepted"] > 0


def test_manual_upload_malformed_xml_marks_batch_failed(
    manual_api: TestClient, session_factory: sessionmaker[Session], plain_settings: Settings
) -> None:
    created = manual_api.post(
        f"{V1}/imports/ibkr-flex",
        files={"file": ("statement.xml", statements.malformed(), "application/xml")},
    )
    assert created.status_code == 201
    drain(session_factory, plain_settings)
    imported = manual_api.get(f"{V1}/imports/{created.json()['id']}").json()
    assert imported["status"] == "failed"
    assert imported["file_error"] == "malformed_xml"


@pytest.mark.parametrize(
    ("filename", "data", "code"),
    [
        ("statement.csv", b"<FlexQueryResponse/>", "unsupported_extension"),
        ("statement.xml", b"PK\x03\x04binary", "signature_mismatch"),
        ("statement.xml", b"not xml at all", "signature_mismatch"),
    ],
)
def test_manual_upload_rejects_non_xml(
    manual_api: TestClient,
    session_factory: sessionmaker[Session],
    ws: uuid.UUID,
    filename: str,
    data: bytes,
    code: str,
) -> None:
    response = manual_api.post(
        f"{V1}/imports/ibkr-flex", files={"file": (filename, data, "application/xml")}
    )
    assert response.status_code == 422
    assert response.json()["code"] == code
    with session_factory() as s:
        assert s.scalar(select(func.count()).where(SourceFile.workspace_id == ws)) == 0
