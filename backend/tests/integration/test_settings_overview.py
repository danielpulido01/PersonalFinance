"""``GET /settings`` built from the provider table, against PostgreSQL (SYNTHETIC data only)."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.core.workspaces import create_workspace
from app.ingestion.enums import SourceType
from app.ingestion.ibkr_sync import SYNC_JOB_TYPE
from app.ingestion.models import ImportBatch, SourceEvent, SourceFile
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.providers import PROVIDERS
from tests.support.api import api_client
from tests.support.ledger_db import build_chart

pytestmark = pytest.mark.integration

URL = "/api/v1/settings"
FAKE = "fake-secret-value-synthetic"
IMPORTED_AT = datetime(2026, 4, 1, 12, tzinfo=UTC)
SYNCED_AT = datetime(2026, 5, 1, 12, tzinfo=UTC)


def _overview(client: TestClient) -> dict[str, Any]:
    response = client.get(URL)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _connector(client: TestClient, key: str) -> dict[str, Any]:
    [row] = [c for c in _overview(client)["connectors"] if c["connector"] == key]
    return dict(row)


def _seed_file(
    factory: sessionmaker[Session],
    ws: uuid.UUID,
    account_id: uuid.UUID,
    source_type: SourceType,
    booked: date,
) -> None:
    digest = hashlib.sha256(f"{ws}{source_type}".encode()).hexdigest()
    with transaction(factory) as s:
        file = SourceFile(
            workspace_id=ws,
            source_type=source_type,
            content_sha256=digest,
            encrypted_blob_ref=f"synthetic/{digest}",
            byte_size=1,
            imported_at=IMPORTED_AT,
        )
        s.add(file)
        s.flush()
        batch = ImportBatch(workspace_id=ws, file_id=file.id, parser_version="synthetic-1")
        s.add(batch)
        s.flush()
        s.add(
            SourceEvent(
                workspace_id=ws,
                account_id=account_id,
                import_batch_id=batch.id,
                source_namespace="synthetic",
                row_fingerprint=digest,
                booked_date=booked,
                event_type="synthetic",
            )
        )


def _seed_sync_job(factory: sessionmaker[Session], ws: uuid.UUID, state: JobState) -> None:
    with transaction(factory) as s:
        s.add(
            Job(
                workspace_id=ws,
                job_type=SYNC_JOB_TYPE,
                idempotency_key=f"synthetic:{uuid.uuid4()}",
                state=state,
                finished_at=SYNCED_AT,
            )
        )


def test_overview_lists_every_configured_provider_without_values(
    settings_db: Settings, ws: uuid.UUID
) -> None:
    fake = SecretStr(FAKE)
    settings = settings_db.model_copy(
        update={
            "sec_user_agent": f"{FAKE} test@example.com",
            "fred_api_key": fake,
            "ibkr_flex_token": fake,
            "ibkr_flex_query_id": fake,
            "anthropic_api_key": fake,
            "research_llm_enabled": True,
        }
    )
    with api_client(settings, ws) as client:
        overview = _overview(client)
        assert FAKE not in client.get(URL).text
    assert overview["local_only"]["outbound_providers"] == [p.name for p in PROVIDERS]
    configured = {s["name"] for s in overview["secrets"] if s["configured"]}
    assert configured >= {s.name for p in PROVIDERS for s in p.secrets}
    # The optional model supplies no stored data, so it has no freshness row.
    assert [c["connector"] for c in overview["connectors"]] == [
        "statement_imports",
        "fx_rates",
        "security_prices",
        "sec_edgar",
        "fred",
        "ibkr_flex",
    ]


def test_ibkr_connector_without_data_is_unknown(api: TestClient) -> None:
    row = _connector(api, "ibkr_flex")
    assert row["records"] == 0
    assert row["last_success_at"] is None and row["latest_data_date"] is None
    assert row["scope"] == "private"


def test_ibkr_files_are_counted_apart_from_other_statements(
    api: TestClient, session_factory: sessionmaker[Session], ws: uuid.UUID
) -> None:
    account_id = build_chart(session_factory, ws)["cash"]
    _seed_file(session_factory, ws, account_id, SourceType.BANK_CSV, date(2026, 2, 1))
    _seed_file(session_factory, ws, account_id, SourceType.IBKR_FLEX_XML, date(2026, 3, 1))
    ibkr, statements = _connector(api, "ibkr_flex"), _connector(api, "statement_imports")
    assert (ibkr["records"], ibkr["latest_data_date"]) == (1, "2026-03-01")
    assert (statements["records"], statements["latest_data_date"]) == (1, "2026-02-01")
    assert datetime.fromisoformat(ibkr["last_success_at"]) == IMPORTED_AT

    # A failed sync is not a success; a sync that added no new file is.
    _seed_sync_job(session_factory, ws, JobState.FAILED)
    row = _connector(api, "ibkr_flex")
    assert datetime.fromisoformat(row["last_success_at"]) == IMPORTED_AT
    _seed_sync_job(session_factory, ws, JobState.SUCCEEDED)
    row = _connector(api, "ibkr_flex")
    assert datetime.fromisoformat(row["last_success_at"]) == SYNCED_AT


def test_ibkr_connector_ignores_other_workspaces(
    api: TestClient, session_factory: sessionmaker[Session]
) -> None:
    with transaction(session_factory) as s:
        other = create_workspace(s, name="Synthetic other household").id
    account_id = build_chart(session_factory, other)["cash"]
    _seed_file(session_factory, other, account_id, SourceType.IBKR_FLEX_XML, date(2026, 3, 1))
    _seed_sync_job(session_factory, other, JobState.SUCCEEDED)
    row = _connector(api, "ibkr_flex")
    assert row["records"] == 0 and row["last_success_at"] is None
