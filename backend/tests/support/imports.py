"""Helpers for import staging integration tests (SYNTHETIC data only)."""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.core.db import transaction
from app.core.storage import generate_key
from app.ingestion.examples import USD_CARD
from app.ingestion.profile_service import create_profile_version
from app.ingestion.profiles import ImportProfileConfig
from app.jobs import runner
from app.jobs.registry import default_registry
from app.ledger.enums import AccountSubtype, AccountType
from app.ledger.service import create_account
from app.main import create_app
from tests.support.ingestion_fixtures import USD_CARD_HEADER, USD_CARD_ROWS

#: One synthetic key for the whole test session, so any worker run can read any test's blobs.
BLOB_KEY = generate_key()

#: The synthetic card layout without the transaction ID column mapped (fingerprint-only rows).
USD_NO_ID: ImportProfileConfig = ImportProfileConfig.model_validate(
    {
        **USD_CARD.model_dump(mode="json"),
        "columns": {**USD_CARD.columns.model_dump(mode="json"), "external_id": None},
    }
)


def import_settings(postgres_url: str, blob_dir: Path) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
        blob_dir=blob_dir,
        blob_key=SecretStr(BLOB_KEY),
        worker_lease_seconds=60,
    )


def api_client(settings: Settings, workspace_id: uuid.UUID) -> TestClient:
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


def card_csv(rows: Sequence[tuple[str, str, str, str, str, str]]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow(USD_CARD_HEADER)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def card_rows(*numbers: int) -> list[tuple[str, str, str, str, str, str]]:
    """Synthetic card rows by 1-based index into ``USD_CARD_ROWS``."""
    return [USD_CARD_ROWS[n - 1] for n in numbers]


def _alias_suffix() -> str:
    """Random letters only: digit runs would trip the account-number guard on labels."""
    return uuid.uuid4().hex[:8].translate(str.maketrans("0123456789", "ghijklmnop"))


def make_account(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    *,
    currency: str = "USD",
    card: bool = True,
) -> uuid.UUID:
    with transaction(factory) as s:
        return create_account(
            s,
            workspace_id,
            label=f"Synthetic {'card' if card else 'checking'} {_alias_suffix()}",
            type=AccountType.LIABILITY if card else AccountType.ASSET,
            subtype=AccountSubtype.CREDIT_CARD if card else AccountSubtype.CHECKING,
            currency=currency,
            actor="test",
        ).id


def make_profile(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, config: ImportProfileConfig
) -> uuid.UUID:
    with transaction(factory) as s:
        return create_profile_version(
            s,
            workspace_id=workspace_id,
            name=f"Synthetic {uuid.uuid4().hex[:6]}",
            configuration=config,
        ).id


def upload(
    client: TestClient,
    data: bytes,
    *,
    account_id: uuid.UUID,
    profile_id: uuid.UUID,
    filename: str = "synthetic.csv",
) -> tuple[int, dict[str, Any]]:
    response = client.post(
        "/api/v1/imports",
        files={"file": (filename, data, "text/csv")},
        data={"account_id": str(account_id), "profile_id": str(profile_id)},
    )
    return response.status_code, response.json()


def drain(factory: sessionmaker[Session], settings: Settings) -> int:
    """Run every due job (no heartbeat thread needed for short handlers)."""
    total = 0
    registry = default_registry()
    while processed := runner.run_once(factory, settings, registry, heartbeat=False):
        total += processed
    return total
