"""Backup -> restore drill, wrong key / missing / tampered archives, purge and retention.

Every test seeds a SEPARATE fresh database on the session PostgreSQL container (synthetic data
only), so purging never touches other tests' data. ``pg_dump``/``pg_restore`` run inside that
container through ``docker exec -i`` (the same prefix mode the CLI offers for Compose), and
restores go into another freshly created, empty database.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.backup.archive import restore_backup
from app.backup.errors import (
    BackupDecryptionError,
    BackupNotFoundError,
    RestoreTargetNotEmptyError,
)
from app.backup.retention import expire_raw_sources
from app.backup.service import run_configured_backup, run_configured_restore
from app.core.config import Settings
from app.core.db import make_session_factory, transaction
from app.core.models import AuditEvent
from app.core.storage import BlobStore, decode_key, generate_key, write_key_file
from app.ingestion.enums import ImportStage
from app.ingestion.examples import USD_CARD
from app.ingestion.models import ImportBatch, SourceFile
from app.ingestion.raw_retention import RAW_EXPIRED_REF
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.ledger.accounts import create_account
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType
from app.ledger.models import JournalEntry
from app.ledger.service import post_entry, reverse_entry
from app.main import create_app
from app.research.models import Issuer, MacroSeries
from tests.support.api import error_of, make_settings
from tests.support.db import create_database, upgrade_head
from tests.support.golden import assert_body
from tests.support.imports import BLOB_KEY, card_csv, card_rows, drain, make_profile
from tests.support.ledger_db import DAY, build_chart

pytestmark = pytest.mark.integration

V1 = "/api/v1"
ORIGIN = {"Origin": "http://testserver"}
PASSWORD = "synthetic-owner-passphrase"
PHRASE = "DELETE ALL PRIVATE DATA"
SCHEMAS = ("private", "market", "research", "ops")


def _today() -> date:
    return datetime.now(UTC).date()


@dataclass
class Env:
    url: str
    engine: Engine
    factory: sessionmaker[Session]
    settings: Settings
    client: TestClient
    workspace_id: uuid.UUID


def _new_db(server_url: str, prefix: str) -> str:
    return create_database(server_url, f"{prefix}_{uuid.uuid4().hex[:10]}")


def _settings(url: str, root: Path, pg_exec: list[str], **kw: object) -> Settings:
    key_file = root / "keys" / "backup.key"
    if not key_file.exists():
        write_key_file(key_file)
    values: dict[str, object] = {
        "database_url": SecretStr(url),
        "blob_dir": root / "blobs",
        "public_blob_dir": root / "public",
        "blob_key": SecretStr(BLOB_KEY),
        "backup_dir": root / "backups",
        "backup_key_file": key_file,
        "backup_pg_exec": pg_exec,
        "private_cache_dir": root / "cache",
        "model_artifact_dir": root / "models",
        **kw,
    }
    return make_settings(**values)


@pytest.fixture
def pg_exec(postgres_container_id: str) -> list[str]:
    return ["docker", "exec", "-i", postgres_container_id]


@pytest.fixture
def env(postgres_url: str, tmp_path: Path, pg_exec: list[str]) -> Iterator[Env]:
    """A fresh migrated DB with a synthetic owner, ledger, import and public research rows."""
    url = _new_db(postgres_url, "wi_bk_src")
    upgrade_head(url)
    engine = create_engine(url, hide_parameters=True)
    factory = make_session_factory(engine)
    settings = _settings(url, tmp_path / "src", pg_exec)
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False, headers=ORIGIN) as client:
        setup = client.post(
            f"{V1}/auth/setup",
            json={
                "username": "owner",
                "password": PASSWORD,
                "workspace_name": "Synthetic household",
                "home_currency": "CRC",
            },
        )
        assert setup.status_code == 201, setup.text
        client.headers["X-CSRF-Token"] = client.cookies.get("wi_csrf") or ""
        workspace_id = uuid.UUID(setup.json()["workspace"]["id"])
        _seed(factory, client, settings, workspace_id)
        yield Env(url, engine, factory, settings, client, workspace_id)
    engine.dispose()


def _seed(
    factory: sessionmaker[Session], client: TestClient, settings: Settings, ws: uuid.UUID
) -> None:
    chart = build_chart(factory, ws)
    with transaction(factory) as s:
        entry = post_entry(
            s,
            ws,
            DraftEntry(
                effective_date=DAY,
                description="Synthetic salary",
                postings=(
                    DraftPosting(chart["cash"], Decimal("1234.56"), "USD"),
                    DraftPosting(chart["income"], Decimal("-1234.56"), "USD"),
                ),
            ),
        ).entry
    with transaction(factory) as s:
        reverse_entry(s, ws, entry.id)
    with transaction(factory) as s:
        account = create_account(
            s,
            ws,
            label="Synthetic import card",
            type=AccountType.LIABILITY,
            subtype=AccountSubtype.CREDIT_CARD,
            currency="USD",
            actor="test",
        ).id
    profile = make_profile(factory, ws, USD_CARD)
    response = client.post(
        f"{V1}/imports",
        files={"file": ("synthetic.csv", card_csv(card_rows(1, 2, 3)), "text/csv")},
        data={"account_id": str(account), "profile_id": str(profile)},
    )
    assert response.status_code == 201, response.text
    assert drain(factory, settings) >= 1
    with transaction(factory) as s:
        s.add(Issuer(cik="0000990001", name="Synthetic Widgets Corp"))
        s.add(MacroSeries(series_id="SYNTHETIC_SERIES", title="Synthetic macro series"))


def _fingerprints(engine: Engine) -> dict[str, tuple[int, str | None]]:
    """``schema.table -> (row count, md5 of all rows)`` for every application table."""
    out: dict[str, tuple[int, str | None]] = {}
    with engine.connect() as conn:
        tables = conn.execute(
            text(
                "SELECT schemaname, tablename FROM pg_catalog.pg_tables "
                "WHERE schemaname = ANY(:s) ORDER BY 1, 2"
            ),
            {"s": list(SCHEMAS)},
        ).all()
        for schema, table in tables:
            row = conn.execute(
                text(
                    f"SELECT count(*), md5(string_agg(t::text, '|' ORDER BY t::text)) "  # noqa: S608
                    f'FROM {schema}."{table}" t'
                )
            ).one()
            out[f"{schema}.{table}"] = (row[0], row[1])
        out["alembic"] = (
            0,
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one(),
        )
    return out


def _table_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM information_schema.tables WHERE table_schema = ANY(:s)"),
                {"s": list(SCHEMAS)},
            ).scalar_one()
        )


def _blob_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


# ------------------------------------------------------------------------- backup/restore


def test_backup_restore_round_trip(env: Env, postgres_url: str, tmp_path: Path) -> None:
    result = run_configured_backup(env.settings)
    assert result.path.parent == env.settings.backup_dir
    assert result.path.suffix == ".wibk"
    raw = result.path.read_bytes()
    assert b"Synthetic" not in raw and b"PGDMP" not in raw  # ciphertext only
    manifest = result.manifest
    assert manifest["alembic_revision"] is not None
    source_blobs = _blob_files(env.settings.blob_dir)
    assert len(source_blobs) == 1
    assert {f["path"] for f in manifest["files"]} == {
        "db/database.dump",
        *(f"blobs/{p.parent.name}/{p.name}" for p in source_blobs),
    }

    target_url = _new_db(postgres_url, "wi_bk_dst")
    target_engine = create_engine(target_url, hide_parameters=True)
    target_blobs = tmp_path / "restored-blobs"
    try:
        restored = run_configured_restore(
            env.settings, result.path, database_url=target_url, blob_dir=target_blobs
        )
        assert restored.blob_count == 1 and restored.blobs_written == 1
        assert restored.blob_key_matches is True
        assert _fingerprints(target_engine) == _fingerprints(env.engine)

        # The private blob restores byte-identical and still decrypts with the (unchanged) key.
        store_src = BlobStore(env.settings.blob_dir, decode_key(BLOB_KEY))
        store_dst = BlobStore(target_blobs, decode_key(BLOB_KEY))
        blob_id = source_blobs[0].name
        assert store_dst.get(blob_id) == store_src.get(blob_id)

        # Ledger invariants survive: posted entries stay immutable in the restored database.
        factory = make_session_factory(target_engine)
        with factory() as s:
            posted = s.scalars(select(JournalEntry).order_by(JournalEntry.created_at)).first()
            assert posted is not None
        with pytest.raises(DBAPIError), factory() as s, s.begin():
            s.execute(
                update(JournalEntry)
                .where(JournalEntry.id == posted.id)
                .values(description="tampered")
            )
    finally:
        target_engine.dispose()


def test_restore_with_wrong_key_fails_safely(env: Env, postgres_url: str, tmp_path: Path) -> None:
    result = run_configured_backup(env.settings)
    target_url = _new_db(postgres_url, "wi_bk_dst")
    target_engine = create_engine(target_url, hide_parameters=True)
    target_blobs = tmp_path / "restored-blobs"
    try:
        with pytest.raises(BackupDecryptionError):
            restore_backup(
                archive=result.path,
                backup_key=decode_key(generate_key()),
                database_url=target_url,
                blob_dir=target_blobs,
                pg_prefix=env.settings.backup_pg_exec,
            )
        assert _table_count(target_engine) == 0
        assert _blob_files(target_blobs) == []
    finally:
        target_engine.dispose()


def test_restore_missing_or_tampered_archive_fails_safely(
    env: Env, postgres_url: str, tmp_path: Path
) -> None:
    result = run_configured_backup(env.settings)
    target_url = _new_db(postgres_url, "wi_bk_dst")
    target_engine = create_engine(target_url, hide_parameters=True)
    target_blobs = tmp_path / "restored-blobs"
    try:
        with pytest.raises(BackupNotFoundError):
            run_configured_restore(
                env.settings,
                tmp_path / "missing.wibk",
                database_url=target_url,
                blob_dir=target_blobs,
            )
        data = bytearray(result.path.read_bytes())
        data[len(data) // 2] ^= 0x01
        tampered = tmp_path / "tampered.wibk"
        tampered.write_bytes(bytes(data))
        truncated = tmp_path / "truncated.wibk"
        truncated.write_bytes(result.path.read_bytes()[:-100])
        for archive in (tampered, truncated):
            with pytest.raises(BackupDecryptionError):
                run_configured_restore(
                    env.settings, archive, database_url=target_url, blob_dir=target_blobs
                )
        assert _table_count(target_engine) == 0
        assert _blob_files(target_blobs) == []
    finally:
        target_engine.dispose()


def test_restore_refuses_a_non_empty_database(env: Env) -> None:
    result = run_configured_backup(env.settings)
    before = _fingerprints(env.engine)
    with pytest.raises(RestoreTargetNotEmptyError):
        run_configured_restore(env.settings, result.path)
    assert _fingerprints(env.engine) == before


def test_backup_api_queues_job_that_writes_archive(env: Env) -> None:
    response = env.client.post(f"{V1}/settings/backup")
    assert response.status_code == 202, response.text
    job_id = response.json()["id"]
    assert_body("settings_backup_started", response.json())
    # A second click while one is queued returns the same job.
    assert env.client.post(f"{V1}/settings/backup").json()["id"] == job_id
    drain(env.factory, env.settings)
    job = env.client.get(f"{V1}/jobs/{job_id}").json()
    assert job["state"] == JobState.SUCCEEDED, job
    with env.factory() as s:
        name = s.get_one(Job, uuid.UUID(job_id)).resource_id
    assert name is not None and (env.settings.backup_dir / name).is_file()
    overview = env.client.get(f"{V1}/settings").json()
    assert overview["backup"]["last_backup_file"] == name
    assert_body("settings_backup", overview["backup"], random=[name])
    assert overview["backup"]["key_configured"] is True
    imports = next(c for c in overview["connectors"] if c["connector"] == "statement_imports")
    assert imports["records"] == 1 and imports["last_success_at"] is not None
    assert overview["purge"]["confirmation_phrase"] == PHRASE
    # Secrets are reported as booleans only.
    assert BLOB_KEY not in response.text + str(overview)


def test_backup_api_requires_a_backup_key(env: Env, tmp_path: Path, pg_exec: list[str]) -> None:
    settings = _settings(env.url, tmp_path / "nokey", pg_exec, backup_key_file=None)
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False, headers=ORIGIN) as client:
        client.cookies.update(env.client.cookies)
        client.headers["X-CSRF-Token"] = env.client.headers["X-CSRF-Token"]
        response = client.post(f"{V1}/settings/backup")
    assert error_of(response) == (
        409,
        "backup_key_missing",
        "Backups are not configured; see the backup guidance.",
        None,
    )


# ---------------------------------------------------------------------------------- purge


def _private_row_count(engine: Engine) -> int:
    total = 0
    with engine.connect() as conn:
        tables = conn.execute(
            text("SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'private'")
        ).scalars()
        for table in list(tables):
            total += conn.execute(
                text(f'SELECT count(*) FROM private."{table}"')  # noqa: S608
            ).scalar_one()
    return total


def test_purge_requires_phrase_and_password_and_removes_private_data_only(env: Env) -> None:
    before = _fingerprints(env.engine)
    assert _private_row_count(env.engine) > 0
    backup = run_configured_backup(env.settings)
    cache_file = env.settings.private_cache_dir / "categorizer" / "cache.bin"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_bytes(b"synthetic cache")
    public_file = env.settings.public_blob_dir / "sec" / "doc.htm"
    public_file.parent.mkdir(parents=True)
    public_file.write_bytes(b"synthetic public filing")

    wrong_phrase = env.client.post(
        f"{V1}/settings/purge", json={"confirmation": "delete", "password": PASSWORD}
    )
    assert error_of(wrong_phrase) == (
        400,
        "confirmation_mismatch",
        "Type the confirmation phrase exactly to purge.",
        "confirmation",
    )
    wrong_password = env.client.post(
        f"{V1}/settings/purge", json={"confirmation": PHRASE, "password": "not-the-password"}
    )
    assert error_of(wrong_password) == (
        401,
        "invalid_credentials",
        "The password is incorrect.",
        "password",
    )
    app: Any = env.client.app
    app.state.settings = env.settings.model_copy(
        update={"public_blob_dir": env.settings.blob_dir / "public"}
    )
    overlap = env.client.post(
        f"{V1}/settings/purge", json={"confirmation": PHRASE, "password": PASSWORD}
    )
    assert error_of(overlap) == (
        409,
        "purge_location_unsafe",
        "Purge refused: a private directory overlaps other data.",
        None,
    )
    app.state.settings = env.settings
    assert _fingerprints(env.engine) == before  # nothing happened

    response = env.client.post(
        f"{V1}/settings/purge", json={"confirmation": PHRASE, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["purged"] is True and body["rows_deleted"] > 0
    assert body["blobs_deleted"] == 1 and body["cache_files_deleted"] == 1
    assert body["backups_deleted"] == 0 and body["remnants"]
    assert "wi_session" in response.headers.get("set-cookie", "")

    assert _private_row_count(env.engine) == 0
    after = _fingerprints(env.engine)
    for name, value in before.items():
        if name.startswith(("research.", "market.")):
            assert after[name] == value, name  # public data untouched
    with env.factory() as s:
        assert s.scalar(select(func.count()).select_from(Job)) == 0  # workspace jobs only
        assert s.get(Issuer, "0000990001") is not None
    assert _blob_files(env.settings.blob_dir) == []
    assert _blob_files(env.settings.private_cache_dir) == []
    assert public_file.is_file()
    assert backup.path.is_file()  # owned backups are kept unless explicitly requested

    # The session died with the purge; the app is back at first-run setup.
    assert env.client.get(f"{V1}/settings").status_code == 401
    assert env.client.get(f"{V1}/auth/status").json()["setup_required"] is True


def test_purge_can_delete_owned_backups_on_request(env: Env) -> None:
    backup = run_configured_backup(env.settings)
    stray = env.settings.backup_dir / "notes.txt"
    stray.write_text("not a backup")
    response = env.client.post(
        f"{V1}/settings/purge",
        json={"confirmation": PHRASE, "password": PASSWORD, "delete_backups": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["backups_deleted"] == 1
    assert not backup.path.exists() and stray.exists()


# ------------------------------------------------------------------------------ retention


def test_retention_deletes_expired_raw_blobs_and_keeps_hashes(env: Env) -> None:
    with env.factory() as s:
        source = s.scalars(
            select(SourceFile).where(SourceFile.workspace_id == env.workspace_id)
        ).one()
        assert source.retention_until == source.imported_at.date() + timedelta(days=90)
        blob_id, sha = source.encrypted_blob_ref, source.content_sha256
        staged_before = s.scalar(text("SELECT count(*) FROM private.staged_row"))
    blob_path = env.settings.blob_dir / blob_id[:2] / blob_id
    assert blob_path.is_file()

    # Not yet expired: nothing happens.
    with transaction(env.factory) as s:
        result = expire_raw_sources(
            s,
            env.workspace_id,
            blob_dir=env.settings.blob_dir,
            retention_days=90,
            today=_today(),
        )
    assert result.expired == 0 and blob_path.is_file()

    # Through the API + worker after the retention date.
    with transaction(env.factory) as s:
        s.execute(
            update(SourceFile)
            .where(SourceFile.workspace_id == env.workspace_id)
            .values(retention_until=_today() - timedelta(days=1))
        )
    response = env.client.post(f"{V1}/settings/retention/run")
    assert response.status_code == 202, response.text
    drain(env.factory, env.settings)
    assert env.client.get(f"{V1}/jobs/{response.json()['id']}").json()["state"] == "succeeded"

    assert not blob_path.exists()
    with env.factory() as s:
        source = s.scalars(
            select(SourceFile).where(SourceFile.workspace_id == env.workspace_id)
        ).one()
        assert source.encrypted_blob_ref == RAW_EXPIRED_REF
        assert source.content_sha256 == sha  # lineage hash preserved
        assert s.scalar(text("SELECT count(*) FROM private.staged_row")) == staged_before
        assert (
            s.scalar(
                select(func.count()).where(
                    AuditEvent.workspace_id == env.workspace_id,
                    AuditEvent.action == "source_file.raw_expired",
                )
            )
            == 1
        )
    overview = env.client.get(f"{V1}/settings").json()["retention"]
    assert_body("settings_retention", overview)
    assert overview["files_expired"] == 1 and overview["files_with_raw"] == 0
    assert "auditability" in overview["warning"]

    # Idempotent: a second run finds nothing left to expire.
    with transaction(env.factory) as s:
        again = expire_raw_sources(
            s,
            env.workspace_id,
            blob_dir=env.settings.blob_dir,
            retention_days=90,
            today=_today(),
        )
    assert again.expired == 0


def test_retention_skips_files_still_waiting_to_be_parsed(env: Env) -> None:
    with transaction(env.factory) as s:
        s.execute(
            update(SourceFile)
            .where(SourceFile.workspace_id == env.workspace_id)
            .values(retention_until=_today() - timedelta(days=1))
        )
        s.execute(
            update(ImportBatch)
            .where(ImportBatch.workspace_id == env.workspace_id)
            .values(status=ImportStage.UPLOADED)
        )
    with transaction(env.factory) as s:
        result = expire_raw_sources(
            s,
            env.workspace_id,
            blob_dir=env.settings.blob_dir,
            retention_days=90,
            today=_today(),
        )
    assert result.expired == 0 and result.skipped_pending == 1
    assert len(_blob_files(env.settings.blob_dir)) == 1
