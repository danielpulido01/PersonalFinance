"""IBKR Activity Flex: on-demand Flex Web Service sync and the manual XML upload fallback.

* ``POST /api/v1/sync/ibkr`` - enqueue a read-only sync for a bounded period (worker job).
* ``GET /api/v1/sync/ibkr/{job_id}`` - job status, the staged import and requested vs actual
  coverage once the statement was fetched.
* ``POST /api/v1/imports/ibkr-flex`` - manual upload of a Flex XML file; the same staging and
  parse pipeline as a synced statement (works without any Flex credentials).

Credentials are never accepted through the API: they come from a secret file/env only.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.api.imports import ImportCreated, import_fields
from app.api.jobs import JobRead
from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.deps import AppSettings
from app.core.errors import AppError, error_responses
from app.core.storage import open_blob_store
from app.ingestion.ibkr_flex_client import flex_configured
from app.ingestion.ibkr_staging import stage_ibkr_xml, validate_ibkr_xml_upload
from app.ingestion.ibkr_sync import (
    MAX_SYNC_DAYS,
    SYNC_JOB_TYPE,
    parse_period,
    request_sync,
    validate_period,
)
from app.ingestion.models import ImportBatch
from app.ingestion.raw_retention import retention_until_for
from app.jobs.models import Job
from app.jobs.queue import get_job
from app.jobs.registry import PermanentJobError

sync_router = APIRouter(prefix="/sync", tags=["sync"])
upload_router = APIRouter(prefix="/imports", tags=["imports"])


class IbkrSyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_date: date = Field(description="First day of the requested period (inclusive).")
    to_date: date = Field(
        description=f"Last day (inclusive, not in the future); at most {MAX_SYNC_DAYS} days."
    )


class SyncCoverage(BaseModel):
    requested_from: date
    requested_to: date
    actual_from: date | None = Field(description="Earliest period start the statement reports.")
    actual_to: date | None
    coverage: Literal["complete", "partial", "unknown"]
    missing_inputs: list[str]


class IbkrSyncRead(BaseModel):
    job: JobRead
    requested_from: date
    requested_to: date
    reused: bool = Field(
        default=False, description="True when a sync was already queued or running."
    )
    import_id: uuid.UUID | None = Field(
        default=None, description="The staged import once the statement was fetched."
    )
    coverage: SyncCoverage | None = None


def _sync_read(db: DbSession, job: Job, *, reused: bool = False) -> IbkrSyncRead:
    try:
        req_from, req_to = parse_period(job.resource_id)
    except PermanentJobError:  # pragma: no cover - resource ids are written by request_sync
        raise AppError("not_found", "The sync was not found.", status_code=404) from None
    batch = db.scalars(
        select(ImportBatch)
        .where(
            ImportBatch.workspace_id == job.workspace_id,
            ImportBatch.counters["sync"]["job_id"].astext == str(job.id),
        )
        .limit(1)
    ).first()
    cov: SyncCoverage | None = None
    if batch is not None:
        sync: dict[str, Any] = batch.counters["sync"]
        cov = SyncCoverage.model_validate(sync)
    return IbkrSyncRead(
        job=JobRead.model_validate(job),
        requested_from=req_from,
        requested_to=req_to,
        reused=reused,
        import_id=batch.id if batch is not None else None,
        coverage=cov,
    )


@sync_router.post(
    "/ibkr",
    operation_id="startIbkrSync",
    status_code=status.HTTP_202_ACCEPTED,
    responses={
        200: {"model": IbkrSyncRead, "description": "A sync is already queued or running"},
        **error_responses((409, "Flex Web Service not configured")),
    },
)
def start_ibkr_sync(
    body: IbkrSyncIn,
    workspace: CurrentWorkspace,
    settings: AppSettings,
    db: DbSession,
    response: Response,
) -> IbkrSyncRead:
    """Enqueue a read-only Flex statement fetch for a bounded period (manual upload remains
    available when the Flex Web Service is not configured)."""
    validate_period(body.from_date, body.to_date, today=datetime.now(UTC).date())
    if not flex_configured(settings):
        raise AppError(
            "ibkr_not_configured",
            "The IBKR Flex Web Service is not configured; upload the Flex XML file instead.",
            status_code=409,
        )
    with db.begin():
        job, reused = request_sync(db, workspace.id, from_date=body.from_date, to_date=body.to_date)
        out = _sync_read(db, job, reused=reused)
    if reused:
        response.status_code = status.HTTP_200_OK
    return out


@sync_router.get(
    "/ibkr/{job_id}",
    operation_id="getIbkrSync",
    responses=error_responses(404),
)
def get_ibkr_sync(job_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession) -> IbkrSyncRead:
    with db.begin():
        job = get_job(db, job_id, workspace_id=workspace.id, job_type=SYNC_JOB_TYPE)
        if job is None:
            raise AppError("not_found", "The sync was not found.", status_code=404)
        return _sync_read(db, job)


@upload_router.post(
    "/ibkr-flex",
    operation_id="uploadIbkrFlexXml",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": ImportCreated, "description": "Exact re-upload: existing import"},
        **error_responses((413, "File too large"), (503, "Encrypted storage unavailable")),
    },
)
def upload_ibkr_flex_xml(
    file: Annotated[UploadFile, File(description="IBKR Activity Flex Query XML statement.")],
    workspace: CurrentWorkspace,
    settings: AppSettings,
    db: DbSession,
    response: Response,
) -> ImportCreated:
    """Manual fallback: stage a Flex XML file exactly like a Flex Web Service sync."""
    store = open_blob_store(settings)
    data = validate_ibkr_xml_upload(
        file.file, file.filename or "", max_bytes=settings.import_max_file_bytes
    )
    with db.begin():
        created = stage_ibkr_xml(
            db,
            workspace.id,
            data=data,
            store=store,
            max_bytes=settings.import_max_file_bytes,
            retention_until=retention_until_for(settings, datetime.now(UTC).date()),
        )
        out = ImportCreated(**import_fields(db, created.batch), reimport=not created.created)
    if not created.created:
        response.status_code = status.HTTP_200_OK
    return out
