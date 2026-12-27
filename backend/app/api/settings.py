"""``/api/v1/settings``: overview, encrypted backup trigger, raw retention run and purge.

* ``GET /settings`` - local-only controls, secret configuration status (booleans, never values),
  source freshness per connector from stored data, backup/retention status, purge guidance.
* ``POST /settings/backup`` - enqueue a ``settings.backup`` job (202; one in flight at a time).
* ``POST /settings/retention/run`` - enqueue today's raw-source retention job (202).
* ``POST /settings/purge`` - irreversible: requires the exact confirmation phrase AND the owner's
  password. Deletes every private row (the session included) and private files, then clears the
  session cookies; the app returns to first-run setup.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import func, select
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.jobs import JobRead
from app.auth.cookies import clear_session_cookies
from app.auth.deps import CurrentAuth, CurrentWorkspace
from app.auth.models import OwnerAccount
from app.auth.passwords import verify_password
from app.auth.ratelimit import client_key, login_limiter
from app.backup.errors import BackupError
from app.backup.keys import check_backup_dir, load_backup_key
from app.backup.purge import CONFIRMATION_PHRASE, REMNANTS, purge_all
from app.backup.retention import (
    AUDITABILITY_WARNING,
    RAW_EXPIRED_REF,
    RETENTION_JOB_TYPE,
    enqueue_retention,
)
from app.backup.service import BACKUP_JOB_TYPE
from app.core.config import Settings
from app.core.db import DbSession
from app.core.deps import AppSettings, SessionFactory
from app.core.errors import AppError, ErrorResponse
from app.ingestion.models import SourceFile
from app.jobs.queue import enqueue_exclusive, latest_job
from app.providers import (
    ConnectorFreshness,
    SecretStatus,
    connector_freshness,
    outbound_provider_names,
    secret_statuses,
)

router = APIRouter(prefix="/settings", tags=["settings"])

PURGE_LIMIT_PREFIX = "purge:"


# ----------------------------------------------------------------------------- models


class LocalOnlyStatus(BaseModel):
    environment: str
    api_docs_enabled: bool
    secure_cookies: bool
    allowed_origins: list[str]
    telemetry_enabled: bool = False
    #: Configured external services the app may contact (only when the owner triggers it).
    outbound_providers: list[str]


class BackupStatus(BaseModel):
    key_configured: bool
    key_error: str | None
    location_ok: bool
    pg_exec_configured: bool
    last_backup_at: datetime | None
    last_backup_file: str | None
    last_job: JobRead | None


class RetentionStatus(BaseModel):
    raw_retention_days: int
    keep_forever: bool
    files_with_raw: int
    files_expired: int
    next_expiry: date | None
    warning: str
    last_job: JobRead | None


class PurgeInfo(BaseModel):
    confirmation_phrase: str
    remnants: list[str]


class SettingsOverview(BaseModel):
    local_only: LocalOnlyStatus
    secrets: list[SecretStatus]
    connectors: list[ConnectorFreshness]
    backup: BackupStatus
    retention: RetentionStatus
    purge: PurgeInfo


class PurgeRequest(BaseModel):
    confirmation: Annotated[str, Field(max_length=200)]
    password: SecretStr = Field(max_length=1024)
    delete_backups: bool = False


class PurgeResponse(BaseModel):
    purged: bool
    rows_deleted: int
    jobs_deleted: int
    blobs_deleted: int
    cache_files_deleted: int
    model_files_deleted: int
    backups_deleted: int
    remnants: list[str]


# ----------------------------------------------------------------------------- helpers


def _backup_status(db: DbSession, workspace_id: uuid.UUID, settings: Settings) -> BackupStatus:
    key_error: str | None = None
    try:
        load_backup_key(settings)
    except BackupError as exc:
        key_error = exc.code
    try:
        check_backup_dir(settings)
        location_ok = True
    except BackupError:
        location_ok = False
    last_ok = latest_job(db, workspace_id, BACKUP_JOB_TYPE, succeeded=True)
    last = latest_job(db, workspace_id, BACKUP_JOB_TYPE)
    return BackupStatus(
        key_configured=key_error is None,
        key_error=key_error,
        location_ok=location_ok,
        pg_exec_configured=bool(settings.backup_pg_exec),
        last_backup_at=last_ok.finished_at if last_ok else None,
        last_backup_file=last_ok.resource_id if last_ok else None,
        last_job=JobRead.of(last) if last else None,
    )


def _retention_status(
    db: DbSession, workspace_id: uuid.UUID, settings: Settings
) -> RetentionStatus:
    in_ws = SourceFile.workspace_id == workspace_id
    expired = db.scalar(
        select(func.count()).where(in_ws, SourceFile.encrypted_blob_ref == RAW_EXPIRED_REF)
    )
    with_raw = db.scalar(
        select(func.count()).where(in_ws, SourceFile.encrypted_blob_ref != RAW_EXPIRED_REF)
    )
    next_expiry = db.scalar(
        select(func.min(SourceFile.retention_until)).where(
            in_ws, SourceFile.encrypted_blob_ref != RAW_EXPIRED_REF
        )
    )
    last = latest_job(db, workspace_id, RETENTION_JOB_TYPE)
    return RetentionStatus(
        raw_retention_days=settings.raw_retention_days,
        keep_forever=settings.raw_retention_days == 0,
        files_with_raw=with_raw or 0,
        files_expired=expired or 0,
        next_expiry=next_expiry,
        warning=AUDITABILITY_WARNING,
        last_job=JobRead.of(last) if last else None,
    )


# ----------------------------------------------------------------------------- routes


@router.get("", operation_id="getSettingsOverview")
def get_settings_overview(
    workspace: CurrentWorkspace, db: DbSession, settings: AppSettings
) -> SettingsOverview:
    with db.begin():
        return SettingsOverview(
            local_only=LocalOnlyStatus(
                environment=settings.env,
                api_docs_enabled=settings.docs_enabled,
                secure_cookies=settings.cookie_secure,
                allowed_origins=list(settings.allowed_origins),
                outbound_providers=outbound_provider_names(settings),
            ),
            secrets=secret_statuses(settings),
            connectors=connector_freshness(db, workspace.id),
            backup=_backup_status(db, workspace.id, settings),
            retention=_retention_status(db, workspace.id, settings),
            purge=PurgeInfo(confirmation_phrase=CONFIRMATION_PHRASE, remnants=list(REMNANTS)),
        )


@router.post(
    "/backup",
    operation_id="startBackup",
    status_code=status.HTTP_202_ACCEPTED,
    responses={409: {"model": ErrorResponse, "description": "Backups are not configured"}},
)
def post_backup(workspace: CurrentWorkspace, db: DbSession, settings: AppSettings) -> JobRead:
    """Queue an encrypted backup (returns the in-flight job if one is already queued/running)."""
    try:
        load_backup_key(settings)
        check_backup_dir(settings)
    except BackupError as exc:
        raise AppError(
            exc.code, "Backups are not configured; see the backup guidance.", status_code=409
        ) from None
    with db.begin():
        job, _ = enqueue_exclusive(
            db, job_type=BACKUP_JOB_TYPE, workspace_id=workspace.id, max_attempts=1
        )
        return JobRead.of(job)


@router.post(
    "/retention/run",
    operation_id="runRawRetention",
    status_code=status.HTTP_202_ACCEPTED,
)
def post_retention_run(workspace: CurrentWorkspace, db: DbSession) -> JobRead:
    """Queue today's raw-source retention job (idempotent per workspace per day)."""
    # TODO(WI-24): schedule this daily from the worker instead of on demand only.
    with db.begin():
        job = enqueue_retention(db, workspace.id, datetime.now(UTC).date())
        db.flush()
        db.refresh(job)
        return JobRead.of(job)


@router.post(
    "/purge",
    operation_id="purgePrivateData",
    responses={
        400: {"model": ErrorResponse, "description": "Confirmation phrase mismatch"},
        401: {"model": ErrorResponse, "description": "Password incorrect"},
        409: {"model": ErrorResponse, "description": "Unsafe purge configuration"},
        429: {"description": "Throttled"},
    },
)
def post_purge(
    body: PurgeRequest,
    request: Request,
    response: Response,
    auth: CurrentAuth,
    db: DbSession,
    settings: AppSettings,
    factory: SessionFactory,
) -> PurgeResponse:
    """IRREVERSIBLY delete all private data. Needs the exact phrase and the owner's password."""
    if body.confirmation != CONFIRMATION_PHRASE:
        raise AppError(
            "confirmation_mismatch",
            "Type the confirmation phrase exactly to purge.",
            status_code=400,
            field="confirmation",
        )
    limiter = login_limiter(request)
    client = PURGE_LIMIT_PREFIX + client_key(request)
    retry_after = limiter.retry_after(client)
    if retry_after is not None:
        raise StarletteHTTPException(429, headers={"Retry-After": str(retry_after)})
    with db.begin():
        owner = db.get_one(OwnerAccount, auth.owner_id)
        ok = verify_password(owner.password_hash, body.password.get_secret_value())
    if not ok:
        limiter.record_failure(client)
        raise AppError(
            "invalid_credentials", "The password is incorrect.", status_code=401, field="password"
        )
    limiter.reset(client)
    try:
        report = purge_all(factory, settings, delete_backups=body.delete_backups)
    except BackupError as exc:
        raise AppError(
            exc.code, "Purge refused: a private directory overlaps other data.", status_code=409
        ) from None
    clear_session_cookies(response, settings)
    return PurgeResponse(
        purged=True,
        rows_deleted=report.total_rows,
        jobs_deleted=report.jobs_deleted,
        blobs_deleted=report.blobs_deleted,
        cache_files_deleted=report.cache_files_deleted,
        model_files_deleted=report.model_files_deleted,
        backups_deleted=report.backups_deleted,
        remnants=list(REMNANTS),
    )
