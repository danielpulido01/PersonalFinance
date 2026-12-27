"""Exact error responses of the upload, sync and profile routes, and which job errors retry.

SYNTHETIC data only, no network.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.ingestion.examples import USD_CARD
from app.ingestion.ibkr_sync import ibkr_sync_job
from app.ingestion.staging import parse_import_job
from app.jobs import queue, runner
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.jobs.registry import Handler, JobRegistry
from tests.support.api import api_client, error_of
from tests.support.imports import make_account, make_profile

pytestmark = pytest.mark.integration
V1 = "/api/v1"
XML = b"<FlexQueryResponse/>"

Upload = Callable[[TestClient, str, bytes], tuple[int, str, str, str | None]]


@pytest.fixture
def statement(session_factory: sessionmaker[Session], ws: uuid.UUID) -> dict[str, str]:
    return {
        "account_id": str(make_account(session_factory, ws)),
        "profile_id": str(make_profile(session_factory, ws, USD_CARD)),
    }


@pytest.fixture(params=["imports", "imports/ibkr-flex"])
def send(request: pytest.FixtureRequest, statement: dict[str, str]) -> Upload:
    """Uploads through one of the two routes that store a statement."""

    def _send(client: TestClient, suffix: str, data: bytes) -> tuple[int, str, str, str | None]:
        name = suffix or (".csv" if request.param == "imports" else ".xml")
        response = client.post(
            f"{V1}/{request.param}",
            files={"file": (f"synthetic{name}", data, "application/octet-stream")},
            data=statement if request.param == "imports" else None,
        )
        return error_of(response)

    return _send


def test_upload_file_errors(settings_db: Settings, ws: uuid.UUID, send: Upload) -> None:
    small = settings_db.model_copy(update={"import_max_file_bytes": 10})
    with api_client(small, ws) as api:
        assert send(api, "", b"") == (422, "empty_file", "The file is empty.", "file")
        status, code, message, field = send(api, "", b"%PDF-1.7")
        assert (status, code, field) == (422, "signature_mismatch", "file")
        assert message == "The file content does not match its extension."
        status, code, _message, field = send(api, ".txt", b"x")
        assert (status, code, field) == (422, "unsupported_extension", "file")
        status, code, message, field = send(api, "", b"<" + b"a" * 10)
        assert (status, code, field) == (413, "file_too_large", "file")
        assert message == "The file exceeds the maximum allowed size."


def test_upload_without_a_storage_key(settings_db: Settings, ws: uuid.UUID, send: Upload) -> None:
    without_key = settings_db.model_copy(update={"blob_key": None, "blob_key_file": None})
    with api_client(without_key, ws) as api:
        assert send(api, "", XML) == (
            503,
            "storage_unavailable",
            "Encrypted storage is not configured.",
            None,
        )


@pytest.mark.parametrize(
    ("start", "end", "code", "message"),
    [
        (
            "2026-04-30",
            "2026-04-01",
            "from_after_to",
            "from_date must not be after to_date.",
        ),
        (
            "2025-01-01",
            "2026-04-30",
            "period_too_long",
            "The period may span at most 365 days.",
        ),
        (
            "2026-04-01",
            "2999-01-01",
            "period_in_future",
            "to_date must not be in the future.",
        ),
    ],
)
def test_sync_period_errors(api: TestClient, start: str, end: str, code: str, message: str) -> None:
    response = api.post(f"{V1}/sync/ibkr", json={"from_date": start, "to_date": end})
    assert error_of(response) == (422, code, message, "to_date")


def test_unknown_import_profile(api: TestClient) -> None:
    response = api.get(f"{V1}/import-profiles/{uuid.uuid4()}")
    assert error_of(response) == (404, "not_found", "The import profile was not found.", None)


def test_profile_routes_never_see_a_missing_workspace(settings_db: Settings) -> None:
    """The workspace comes from the session, which is refused first."""
    with api_client(settings_db, uuid.uuid4()) as api:
        for path in ("", f"/{uuid.uuid4()}"):
            response = api.get(f"{V1}/import-profiles{path}")
            assert error_of(response) == (401, "unauthorized", "Authentication is required.", None)


@pytest.mark.parametrize("blob_key", [None, SecretStr("not-a-key")])
@pytest.mark.parametrize(
    ("handler", "resource_id"),
    [(parse_import_job, str(uuid.UUID(int=1))), (ibkr_sync_job, "2026-04-01:2026-04-30")],
)
def test_jobs_retry_while_storage_is_not_configured(
    session_factory: sessionmaker[Session],
    settings_db: Settings,
    ws: uuid.UUID,
    handler: Handler,
    resource_id: str,
    blob_key: SecretStr | None,
) -> None:
    """The errors that are a 503 for an upload must stay retryable in the worker."""
    broken = settings_db.model_copy(update={"blob_key": blob_key, "blob_key_file": None})
    job_type = f"synthetic.{uuid.uuid4().hex}"
    registry = JobRegistry()
    registry.add(job_type, handler)
    with transaction(session_factory) as s:
        job, _ = queue.enqueue(
            s,
            job_type=job_type,
            idempotency_key=job_type,
            resource_id=resource_id,
            workspace_id=ws,
        )
        job_id = job.id
    assert runner.run_once(session_factory, broken, registry, heartbeat=False) == 1
    with session_factory() as s:
        stored = s.get_one(Job, job_id)
        assert stored.state == JobState.QUEUED
        assert stored.error_code == ("blob_key_invalid" if blob_key else "blob_key_missing")
