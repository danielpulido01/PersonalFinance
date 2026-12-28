"""``/api/v1/imports``: upload, preview, row review and approval of statement imports.

The workspace comes from the authenticated session. Uploads are validated and stored encrypted;
parsing runs in the worker (``GET /jobs/{id}`` for its status). Nothing is posted until
``POST /imports/{id}/approve``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, Query, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select

from app.api.jobs import JobRead
from app.api.reconciliation import ReconciliationRead
from app.auth.deps import CurrentWorkspace
from app.core.db import DbSession
from app.core.deps import AppSettings
from app.core.errors import error_responses
from app.core.money import MoneyStr
from app.core.pagination import (
    InvalidCursorError,
    Page,
    decode_raw_cursor,
    encode_raw_cursor,
    split_page,
)
from app.core.scoped import get_scoped
from app.core.storage import open_blob_store
from app.ingestion.approval import (
    ApprovalResult,
    ReviewChangedError,
    approve_import,
    refresh_review,
)
from app.ingestion.batch_source import RowDecision
from app.ingestion.broker_staging import trade_description
from app.ingestion.enums import ImportStage, ReconciliationStatus, StagedRowStatus
from app.ingestion.models import ImportBatch, SourceEvent, StagedRow
from app.ingestion.raw_retention import retention_until_for
from app.ingestion.reconciliation import compute_batch_reconciliation
from app.ingestion.staging import (
    CreatedImport,
    create_import,
    parse_job_for,
    parse_jobs_for,
)
from app.intelligence.categorization.schemas import CategorySuggestionRead
from app.jobs.models import Job
from app.portfolio.broker_import import is_broker_batch
from app.tabular.errors import FileErrorCode, file_error_message

router = APIRouter(prefix="/imports", tags=["imports"])

DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 500
MAX_LISTED_DUPLICATES = 500
DEFAULT_HISTORY_SIZE = 50
MAX_HISTORY_SIZE = 200

_ERRORS = error_responses(404, 409)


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
    needs_review: int | None = Field(
        default=None, description="Broker events kept for review instead of being posted."
    )
    issues: int | None = Field(default=None, description="Broker report issues (WI-13).")
    positions_reported: int | None = None


class ReconciliationItemRead(BaseModel):
    """One broker snapshot check: computed (ledger/executions) vs reported."""

    kind: Literal["position", "cash"]
    account_id: uuid.UUID
    instrument_id: uuid.UUID | None
    currency: str
    as_of: date | None
    status: Literal["matched", "discrepancy", "unverified", "blocked"]
    reported: MoneyStr | None = Field(description="Reported quantity (position) or cash.")
    computed: MoneyStr | None
    difference: MoneyStr | None = Field(description="reported - computed.")
    pending: MoneyStr | None = Field(description="Cash effect of events kept for review.")
    reasons: list[str]


class ImportReconciliationRead(ReconciliationRead):
    """Statement reconciliation (WI-08) plus broker snapshot checks (WI-15)."""

    items: list[ReconciliationItemRead] = Field(
        default_factory=list, description="Broker position and cash checks (WI-15)."
    )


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
    file_error_message: str | None = Field(
        default=None,
        description="Text for `file_error`, naming the missing or repeated columns when known.",
    )
    period_start: date | None
    period_end: date | None
    counters: ImportCounters
    reconciliation: ImportReconciliationRead = Field(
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


class ImportSummary(BaseModel):
    """One import in the history list (no per-row detail)."""

    id: uuid.UUID
    status: ImportStage
    account_id: uuid.UUID | None
    profile_id: uuid.UUID | None
    created_at: datetime
    file_error: str | None
    period_start: date | None
    period_end: date | None
    counters: ImportCounters
    reconciliation_status: ReconciliationStatus
    job: JobRead | None


def _file_error_message(counters: dict[str, Any]) -> str | None:
    code = counters.get("file_error")
    if code is None:
        return None
    return file_error_message(FileErrorCode(code), counters.get("file_error_detail"))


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
        needs_review=approval.get("needs_review"),
        issues=c.get("issues"),
        positions_reported=c.get("positions_reported"),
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


def _reconciliation(db: DbSession, batch: ImportBatch) -> ImportReconciliationRead:
    base = ReconciliationRead.model_validate(compute_batch_reconciliation(db, batch))
    items = [
        ReconciliationItemRead.model_validate(i)
        for i in batch.counters.get("reconciliation", {}).get("items", [])
    ]
    fields = dict(base)
    if is_broker_batch(batch):  # broker snapshot checks decide the status (WI-15)
        fields["status"] = batch.reconciliation_status
    return ImportReconciliationRead(**fields, items=items)


def _period(batch: ImportBatch) -> tuple[date | None, date | None]:
    start, end = batch.counters.get("period_start"), batch.counters.get("period_end")
    return (
        date.fromisoformat(start) if start else None,
        date.fromisoformat(end) if end else None,
    )


def _job(job: Job | None) -> JobRead | None:
    return JobRead.model_validate(job) if job is not None else None


def _import(db: DbSession, batch: ImportBatch) -> ImportRead:
    period_start, period_end = _period(batch)
    return ImportRead(
        id=batch.id,
        status=batch.status,
        revision=batch.revision,
        account_id=batch.account_id,
        profile_id=batch.profile_id,
        parser_version=batch.parser_version,
        created_at=batch.created_at,
        file_error=batch.counters.get("file_error"),
        file_error_message=_file_error_message(batch.counters),
        period_start=period_start,
        period_end=period_end,
        counters=_counters(batch),
        reconciliation=_reconciliation(db, batch),
        job=_job(parse_job_for(db, batch)),
        duplicate_candidates=_duplicates(db, batch),
    )


def import_created(db: DbSession, created: CreatedImport) -> ImportCreated:
    return ImportCreated(**dict(_import(db, created.batch)), reimport=not created.created)


def _summary(batch: ImportBatch, job: Job | None) -> ImportSummary:
    period_start, period_end = _period(batch)
    return ImportSummary(
        id=batch.id,
        status=batch.status,
        account_id=batch.account_id,
        profile_id=batch.profile_id,
        created_at=batch.created_at,
        file_error=batch.counters.get("file_error"),
        period_start=period_start,
        period_end=period_end,
        counters=_counters(batch),
        reconciliation_status=batch.reconciliation_status,
        job=_job(job),
    )


def _get_batch(db: DbSession, workspace_id: uuid.UUID, batch_id: uuid.UUID) -> ImportBatch:
    return get_scoped(db, ImportBatch, batch_id, workspace_id, message="The import was not found.")


@router.post(
    "",
    operation_id="createImport",
    status_code=status.HTTP_201_CREATED,
    responses={
        **_ERRORS,
        200: {"model": ImportCreated, "description": "Exact re-upload: existing import"},
        **error_responses((413, "File too large"), (503, "Encrypted storage unavailable")),
    },
)
def create_import_route(
    *,
    file: Annotated[
        UploadFile,
        File(description="CSV/XLSX statement or IBKR Flex XML report (max size enforced)."),
    ],
    account_id: Annotated[
        uuid.UUID | None,
        Form(description="Statement account; omit for IBKR reports (accounts per alias)."),
    ] = None,
    profile_id: Annotated[uuid.UUID, Form(description="A stored import profile version.")],
    workspace: CurrentWorkspace,
    settings: AppSettings,
    db: DbSession,
    response: Response,
) -> ImportCreated:
    """Validate and store the file encrypted, create the batch and enqueue its parse job."""
    store = open_blob_store(settings)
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
            retention_until=retention_until_for(settings, datetime.now(UTC).date()),
        )
        out = import_created(db, created)
    if not created.created:
        response.status_code = status.HTTP_200_OK
    return out


@router.get("", operation_id="listImports")
def list_imports(
    workspace: CurrentWorkspace,
    db: DbSession,
    account_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_HISTORY_SIZE)] = DEFAULT_HISTORY_SIZE,
) -> list[ImportSummary]:
    """Import history of the workspace, newest first (bounded by ``limit``)."""
    stmt = select(ImportBatch).where(ImportBatch.workspace_id == workspace.id)
    if account_id is not None:
        stmt = stmt.where(ImportBatch.account_id == account_id)
    stmt = stmt.order_by(ImportBatch.created_at.desc(), ImportBatch.id.desc()).limit(limit)
    with db.begin():
        batches = db.scalars(stmt).all()
        jobs = parse_jobs_for(db, batches)
        return [_summary(b, jobs.get(b.id)) for b in batches]


@router.get("/{import_id}", operation_id="getImport", responses=_ERRORS)
def get_import(import_id: uuid.UUID, workspace: CurrentWorkspace, db: DbSession) -> ImportRead:
    """Status, validation counters, duplicate candidates and statement reconciliation."""
    with db.begin():
        return _import(db, _get_batch(db, workspace.id, import_id))


def uid_or_none(value: str | None) -> uuid.UUID | None:
    return uuid.UUID(value) if value else None


class RowError(BaseModel):
    code: str
    column: str | None


class MatchedEventRead(BaseModel):
    """The already-imported event a duplicate (candidate) row matched, for side-by-side review."""

    id: uuid.UUID
    import_batch_id: uuid.UUID | None
    booked_date: date
    value_date: date | None
    amount: MoneyStr | None
    currency: str | None
    description: str | None
    reference: str | None
    external_id: str | None
    occurrence: int

    @classmethod
    def of(cls, e: SourceEvent) -> MatchedEventRead:
        p = e.canonical_payload
        value_date = p.get("value_date")
        amount, description = p.get("amount"), p.get("description")
        if e.event_type == "broker_trade":  # shown like the staged row of a trade
            amount = p["proceeds"]
            description = trade_description(p["side"], Decimal(p["quantity"]), p["instrument_key"])
        return cls(
            id=e.id,
            import_batch_id=e.import_batch_id,
            booked_date=e.booked_date,
            value_date=date.fromisoformat(value_date) if value_date else None,
            amount=Decimal(amount) if amount is not None else None,
            currency=p.get("currency"),
            description=description,
            reference=p.get("reference"),
            external_id=e.external_id,
            occurrence=e.occurrence,
        )


class DuplicateInfo(BaseModel):
    reason: str
    matched_source_event_id: uuid.UUID | None
    matched_event: MatchedEventRead | None = Field(
        default=None, description="The existing event, when it is still present."
    )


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
    event_type: str | None = Field(
        default=None, description="cash_transaction, broker_trade, broker_cash, corporate_action."
    )
    review_reason: str | None = Field(
        default=None, description="Why an approved broker event was kept for review."
    )
    occurrence_in_file: int | None
    duplicate: DuplicateInfo | None
    source_event_id: uuid.UUID | None
    entry_id: uuid.UUID | None
    category_suggestion: CategorySuggestionRead | None = None
    category_id: uuid.UUID | None = Field(
        default=None, description="Category confirmed at approval, if any."
    )

    @classmethod
    def of(cls, r: StagedRow, events: dict[uuid.UUID, SourceEvent] | None = None) -> StagedRowRead:
        n = r.normalized
        dup = n.get("duplicate")
        matched_id = uid_or_none(dup.get("matched_source_event_id")) if dup else None
        matched = (events or {}).get(matched_id) if matched_id else None

        def day(key: str) -> date | None:
            value = n.get(key)
            return date.fromisoformat(value) if value else None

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
            event_type=n.get("event_type"),
            review_reason=n.get("review_reason"),
            occurrence_in_file=n.get("occurrence_in_file"),
            duplicate=DuplicateInfo(
                reason=dup["reason"],
                matched_source_event_id=matched_id,
                matched_event=MatchedEventRead.of(matched) if matched else None,
            )
            if dup
            else None,
            source_event_id=uid_or_none(n.get("source_event_id")),
            entry_id=uid_or_none(n.get("entry_id")),
            category_suggestion=CategorySuggestionRead.from_json(n.get("category_suggestion")),
            category_id=uid_or_none(n.get("category_id")),
        )


def _matched_events(
    db: DbSession, workspace_id: uuid.UUID, rows: list[StagedRow]
) -> dict[uuid.UUID, SourceEvent]:
    ids = set()
    for r in rows:
        dup = r.normalized.get("duplicate")
        if dup and dup.get("matched_source_event_id"):
            ids.add(uuid.UUID(dup["matched_source_event_id"]))
    if not ids:
        return {}
    events = db.scalars(
        select(SourceEvent).where(SourceEvent.workspace_id == workspace_id, SourceEvent.id.in_(ids))
    )
    return {e.id: e for e in events}


class StagedRowPage(Page[StagedRowRead]):
    pass


def _encode_cursor(row_number: int) -> str:
    return encode_raw_cursor(f"r{row_number}")


def _decode_cursor(cursor: str) -> int:
    raw = decode_raw_cursor(cursor)
    try:
        if not raw.startswith("r"):
            raise ValueError
        return int(raw[1:])
    except ValueError:
        raise InvalidCursorError from None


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
        rows = db.scalars(stmt.order_by(StagedRow.row_number).limit(limit + 1)).all()
        page, last = split_page(rows, limit)
        events = _matched_events(db, workspace.id, page)
        return StagedRowPage(
            items=[StagedRowRead.of(r, events) for r in page],
            next_cursor=_encode_cursor(last.row_number) if last else None,
        )


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    row_number: int = Field(ge=1)
    action: Literal["accept", "skip", "reject"]
    category_id: uuid.UUID | None = Field(
        default=None,
        description="Confirmed category for an accepted row (books its income/expense leg)."
        " No effect on broker reports, whose events have no category.",
    )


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
    accept_suggestions: bool = Field(
        default=False,
        description="Confirm the stored rule/keyword suggestion of accepted rows without an"
        " explicit category (otherwise they stay in review/suspense). No effect on broker"
        " reports.",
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
                decisions=[
                    RowDecision(d.row_number, d.action, d.category_id) for d in body.decisions
                ],
                fx_rate_id=body.fx_rate_id,
                accept_suggestions=body.accept_suggestions,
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
