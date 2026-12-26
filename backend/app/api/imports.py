"""``/api/v1/imports``: upload, preview, row review and approval of statement imports.

The workspace comes from the authenticated session. Uploads are validated and stored encrypted;
parsing runs in the worker (``GET /jobs/{id}`` for its status). Nothing is posted until
``POST /imports/{id}/approve``.
"""

from __future__ import annotations

import base64
import binascii
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, Query, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.api.jobs import JobRead
from app.api.reconciliation import ReconciliationRead
from app.auth.deps import AppSettings, CurrentWorkspace
from app.core.db import DbSession
from app.core.errors import AppError, ErrorResponse
from app.core.money import MoneyStr
from app.core.storage import StorageError, open_blob_store
from app.ingestion.approval import (
    ApprovalResult,
    ReviewChangedError,
    RowDecision,
    approve_import,
    refresh_review,
)
from app.ingestion.enums import ImportStage, StagedRowStatus
from app.ingestion.models import ImportBatch, StagedRow
from app.ingestion.staging import create_import, parse_job_for
from app.ledger.reconciliation import compute_batch_reconciliation

router = APIRouter(prefix="/imports", tags=["imports"])

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500
MAX_LISTED_DUPLICATES = 500

_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Not found"},
    409: {"model": ErrorResponse, "description": "Conflict"},
}


class ImportCounters(BaseModel):
    rows: int | None = None
    valid: int | None = None
    invalid: int | None = None
    duplicates: int | None = None
    duplicate_candidates: int | None = None
    balances_reported: int | None = None
    accepted: int | None = Field(default=None, description="Set once approved.")
    skipped: int | None = None
    rejected: int | None = None


class DuplicateRead(BaseModel):
    row_number: int
    status: StagedRowStatus
    reason: str
    matched_source_event_id: uuid.UUID | None


class ImportRead(BaseModel):
    id: uuid.UUID
    status: ImportStage
    revision: int = Field(description="Send back with approve (optimistic concurrency).")
    account_id: uuid.UUID | None
    profile_id: uuid.UUID | None
    parser_version: str
    created_at: datetime
    file_error: str | None
    period_start: date | None
    period_end: date | None
    counters: ImportCounters
    reconciliation: ReconciliationRead = Field(
        description=(
            "Computed live against the current ledger on every read. `status` and the stored "
            "`counters` reflect the outcome at approval and can differ after later ledger changes "
            "(e.g. an older statement imported afterwards)."
        )
    )
    job: JobRead | None
    duplicate_candidates: list[DuplicateRead]


class ImportCreated(ImportRead):
    reimport: bool = Field(description="True when these exact bytes were already uploaded.")


def _counters(batch: ImportBatch) -> ImportCounters:
    c = batch.counters
    approval = c.get("approval", {})
    return ImportCounters(
        rows=c.get("rows"),
        valid=c.get("valid"),
        invalid=c.get("invalid"),
        duplicates=c.get("duplicates"),
        duplicate_candidates=c.get("duplicate_candidates"),
        balances_reported=c.get("balances_reported"),
        accepted=approval.get("accepted"),
        skipped=approval.get("skipped"),
        rejected=approval.get("rejected"),
    )


def _duplicates(db: DbSession, batch: ImportBatch) -> list[DuplicateRead]:
    rows = db.scalars(
        select(StagedRow)
        .where(
            StagedRow.workspace_id == batch.workspace_id,
            StagedRow.batch_id == batch.id,
            func.jsonb_typeof(StagedRow.normalized["duplicate"]) == "object",
        )
        .order_by(StagedRow.row_number)
        .limit(MAX_LISTED_DUPLICATES)
    )
    out = []
    for r in rows:
        dup = r.normalized.get("duplicate")
        if not dup:
            continue
        matched = dup.get("matched_source_event_id")
        out.append(
            DuplicateRead(
                row_number=r.row_number,
                status=StagedRowStatus(r.status),
                reason=dup["reason"],
                matched_source_event_id=uuid.UUID(matched) if matched else None,
            )
        )
    return out


def _read(db: DbSession, batch: ImportBatch) -> dict[str, Any]:
    job = parse_job_for(db, batch)
    c = batch.counters
    return {
        "id": batch.id,
        "status": batch.status,
        "revision": batch.revision,
        "account_id": batch.account_id,
        "profile_id": batch.profile_id,
        "parser_version": batch.parser_version,
        "created_at": batch.created_at,
        "file_error": c.get("file_error"),
        "period_start": date.fromisoformat(c["period_start"]) if c.get("period_start") else None,
        "period_end": date.fromisoformat(c["period_end"]) if c.get("period_end") else None,
        "counters": _counters(batch),
        "reconciliation": ReconciliationRead.of(compute_batch_reconciliation(db, batch)),
        "job": JobRead.of(job) if job is not None else None,
        "duplicate_candidates": _duplicates(db, batch),
    }


def _get_batch(db: DbSession, workspace_id: uuid.UUID, batch_id: uuid.UUID) -> ImportBatch:
    batch = db.scalars(
        select(ImportBatch).where(
            ImportBatch.workspace_id == workspace_id, ImportBatch.id == batch_id
        )
    ).first()
    if batch is None:
        raise AppError("not_found", "The import was not found.", status_code=404)
    return batch


@router.post(
    "",
    operation_id="createImport",
    status_code=status.HTTP_201_CREATED,
    responses={
        **_ERRORS,
        200: {"model": ImportCreated, "description": "Exact re-upload: existing import"},
        413: {"model": ErrorResponse, "description": "File too large"},
        503: {"model": ErrorResponse, "description": "Encrypted storage unavailable"},
    },
)
def create_import_route(
    file: Annotated[UploadFile, File(description="CSV or XLSX statement (max size enforced).")],
    account_id: Annotated[uuid.UUID, Form()],
    profile_id: Annotated[uuid.UUID, Form(description="A stored import profile version.")],
    workspace: CurrentWorkspace,
    settings: AppSettings,
    db: DbSession,
    response: Response,
) -> ImportCreated:
    """Validate and store the file encrypted, create the batch and enqueue its parse job."""
    try:
        store = open_blob_store(settings)
    except StorageError:
        raise AppError(
            "storage_unavailable", "Encrypted storage is not configured.", status_code=503
        ) from None
    with db.begin():
        created = create_import(
            db,
            workspace.id,
            account_id=account_id,
            profile_id=profile_id,
            stream=file.file,
            filename=file.filename or "",
            store=store,
            max_bytes=settings.import_max_file_bytes,
        )
        out = ImportCreated(**_read(db, created.batch), reimport=not created.created)
    if not created.created:
        response.status_code = status.HTTP_200_OK
    return out


@router.get("/{import_id}", operation_id="getImport", responses=_ERRORS)
def get_import(import_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession) -> ImportRead:
    """Status, validation counters, duplicate candidates and statement reconciliation."""
    with db.begin():
        return ImportRead(**_read(db, _get_batch(db, workspace.id, import_id)))


class RowError(BaseModel):
    code: str
    column: str | None


class DuplicateInfo(BaseModel):
    reason: str
    matched_source_event_id: uuid.UUID | None


class StagedRowRead(BaseModel):
    id: uuid.UUID
    row_number: int
    status: StagedRowStatus
    error_code: str | None
    errors: list[RowError]
    booked_date: date | None
    value_date: date | None
    amount: MoneyStr | None
    currency: str | None
    description: str | None
    original_description: str | None
    reference: str | None
    external_id: str | None
    occurrence_in_file: int | None
    duplicate: DuplicateInfo | None
    source_event_id: uuid.UUID | None
    entry_id: uuid.UUID | None

    @classmethod
    def of(cls, r: StagedRow) -> StagedRowRead:
        n = r.normalized
        dup = n.get("duplicate")

        def day(key: str) -> date | None:
            value = n.get(key)
            return date.fromisoformat(value) if value else None

        def uid(value: str | None) -> uuid.UUID | None:
            return uuid.UUID(value) if value else None

        return cls(
            id=r.id,
            row_number=r.row_number,
            status=StagedRowStatus(r.status),
            error_code=r.error_code,
            errors=[RowError(code=e["code"], column=e.get("column")) for e in n.get("errors", [])],
            booked_date=day("booked_date"),
            value_date=day("value_date"),
            amount=Decimal(n["amount"]) if n.get("amount") is not None else None,
            currency=n.get("currency"),
            description=n.get("description"),
            original_description=n.get("original_description"),
            reference=n.get("reference"),
            external_id=r.external_id,
            occurrence_in_file=n.get("occurrence_in_file"),
            duplicate=DuplicateInfo(
                reason=dup["reason"],
                matched_source_event_id=uid(dup.get("matched_source_event_id")),
            )
            if dup
            else None,
            source_event_id=uid(n.get("source_event_id")),
            entry_id=uid(n.get("entry_id")),
        )


class StagedRowPage(BaseModel):
    items: list[StagedRowRead]
    next_cursor: str | None = Field(description="Opaque; pass as `cursor` for the next page.")


def _encode_cursor(row_number: int) -> str:
    return base64.urlsafe_b64encode(f"r{row_number}".encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> int:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        if not raw.startswith("r"):
            raise ValueError
        return int(raw[1:])
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise AppError(
            "invalid_cursor", "The pagination cursor is invalid.", status_code=422, field="cursor"
        ) from None


@router.get("/{import_id}/rows", operation_id="listImportRows", responses=_ERRORS)
def list_import_rows(
    import_id: uuid.UUID,
    workspace: CurrentWorkspace,
    db: DbSession,
    row_status: Annotated[StagedRowStatus | None, Query(alias="status")] = None,
    cursor: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
) -> StagedRowPage:
    """Staged rows in file order, optionally filtered by status (all statuses stay visible)."""
    with db.begin():
        batch = _get_batch(db, workspace.id, import_id)
        stmt = select(StagedRow).where(
            StagedRow.workspace_id == workspace.id, StagedRow.batch_id == batch.id
        )
        if row_status is not None:
            stmt = stmt.where(StagedRow.status == row_status)
        if cursor:
            stmt = stmt.where(StagedRow.row_number > _decode_cursor(cursor))
        rows = list(db.scalars(stmt.order_by(StagedRow.row_number).limit(limit + 1)))
        page, more = rows[:limit], len(rows) > limit
        return StagedRowPage(
            items=[StagedRowRead.of(r) for r in page],
            next_cursor=_encode_cursor(page[-1].row_number) if more else None,
        )


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_number: int = Field(ge=1)
    action: Literal["accept", "skip", "reject"]


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1, description="The `revision` the review was based on.")
    decisions: list[DecisionIn] = Field(
        default_factory=list,
        max_length=20000,
        description=(
            "Overrides per row. Defaults: valid=accept, duplicate=skip, invalid=reject;"
            " duplicate candidates require a decision."
        ),
    )
    fx_rate_id: uuid.UUID | None = Field(
        default=None,
        description="Recorded rate for accounts outside the book currency (required there).",
    )


class ApprovalRead(BaseModel):
    import_id: uuid.UUID
    status: ImportStage
    revision: int
    accepted: int
    skipped: int
    rejected: int
    entry_ids: list[uuid.UUID]
    replayed: bool = Field(description="True when this exact approval was already applied.")

    @classmethod
    def of(cls, r: ApprovalResult) -> ApprovalRead:
        return cls(
            import_id=r.batch.id,
            status=r.batch.status,
            revision=r.batch.revision,
            accepted=r.accepted,
            skipped=r.skipped,
            rejected=r.rejected,
            entry_ids=list(r.entry_ids),
            replayed=r.replayed,
        )


@router.post(
    "/{import_id}/approve",
    operation_id="approveImport",
    status_code=status.HTTP_201_CREATED,
    responses={**_ERRORS, 200: {"model": ApprovalRead, "description": "Idempotent replay"}},
)
def approve_import_route(
    import_id: uuid.UUID,
    body: ApproveIn,
    workspace: CurrentWorkspace,
    settings: AppSettings,
    db: DbSession,
    response: Response,
) -> ApprovalRead:
    """Atomically create source events and post entries for accepted rows."""
    try:
        with db.begin():
            result = approve_import(
                db,
                workspace.id,
                import_id,
                revision=body.revision,
                decisions=[RowDecision(d.row_number, d.action) for d in body.decisions],
                fx_rate_id=body.fx_rate_id,
                transfer_window_business_days=settings.transfer_match_window_business_days,
            )
            out = ApprovalRead.of(result)
    except ReviewChangedError:
        with db.begin():
            refresh_review(db, workspace.id, import_id)
        raise
    if out.replayed:
        response.status_code = status.HTTP_200_OK
    return out
