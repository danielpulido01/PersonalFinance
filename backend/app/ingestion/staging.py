"""Import staging: upload -> encrypted source file -> import batch -> parse job -> staged rows.

Flow (blueprint section 4, steps 1-4):

1. :func:`create_import` validates the upload (WI-04 helpers: size cap, extension, signature,
   macro/zip-bomb checks, streamed SHA-256), stores the bytes encrypted in the private blob
   store under an opaque id, records ``private.source_file`` (UQ(workspace, sha256)) and an
   ``import_batch``, and enqueues an idempotent ``import.parse`` job. Uploading the exact same
   bytes again with the same profile is a no-op that returns the existing batch. Everything
   after validation is :func:`stage_validated`, shared with profile-less IBKR files
   (:mod:`app.ingestion.ibkr_staging`).
2. :func:`parse_import_job` (worker) runs the adapter and writes one ``staged_row`` per data
   row: normalized fields, fingerprint, external id, row error code, duplicate classification
   (:mod:`app.ingestion.dedup`) and a *reference* to the raw row inside the encrypted source
   file (raw text is never copied into the database). Nothing is posted here.

Approval lives in :mod:`app.ingestion.approval`.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, BinaryIO

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.backup.retention import RAW_EXPIRED_REF
from app.core.db import advisory_xact_lock
from app.core.errors import AppError
from app.core.storage import BlobStore, StorageError, open_blob_store
from app.ingestion import broker_staging
from app.ingestion.adapters import adapter_for
from app.ingestion.contracts import CashTransactionEvent, ImportResult
from app.ingestion.dedup import ExistingEvent, RowIdentity, classify_rows
from app.ingestion.enums import (
    ImportStage,
    ReconciliationStatus,
    SourceType,
    StagedRowStatus,
)
from app.ingestion.errors import ImportFileError
from app.ingestion.examples import ibkr_flex_ref
from app.ingestion.file_validation import ValidatedFile, validate_upload
from app.ingestion.fingerprint import row_fingerprint
from app.ingestion.models import ImportBatch, ImportProfile, SourceEvent, SourceFile, StagedRow
from app.ingestion.profile_service import to_ref
from app.ingestion.profiles import IbkrFlexProfileConfig, ImportProfileConfig, ProfileConfiguration
from app.intelligence.categorization.service import annotate_staged_rows
from app.jobs.models import Job
from app.jobs.queue import enqueue, job_by_key
from app.jobs.registry import JobContext, PermanentJobError, RetryableJobError
from app.ledger.enums import AccountStatus, AccountSubtype
from app.ledger.models import Account
from app.ledger.reconciliation import (
    STATEMENT_BALANCES_KEY,
    has_statement_balances,
    persist_statement_balances,
)
from app.ledger.service import CASH_SUBTYPES, audit

PARSE_JOB_TYPE = "import.parse"
#: Source namespace of bank/card statement IDs (scoped to the account by the UQ constraint).
STATEMENT_NAMESPACE = "statement"
CASH_EVENT_TYPE = "cash_transaction"

#: Row statuses whose duplicate classification is (re)computed against the database.
CLASSIFIABLE = frozenset(
    {StagedRowStatus.VALID, StagedRowStatus.DUPLICATE, StagedRowStatus.DUPLICATE_CANDIDATE}
)


def _not_found(what: str) -> AppError:
    return AppError("not_found", f"The {what} was not found.", status_code=404)


@dataclass(frozen=True)
class CreatedImport:
    batch: ImportBatch
    job: Job | None
    created: bool


def parser_version_for(config: ProfileConfiguration) -> str:
    adapter = adapter_for(config.format)
    return f"{adapter.name}/{adapter.version}"[:32]


def file_error(exc: ImportFileError) -> AppError:
    status = 413 if exc.code.value == "file_too_large" else 422
    return AppError(exc.code.value, exc.message, status_code=status, field="file")


def _source_type(config: ImportProfileConfig, account: Account) -> SourceType:
    card = account.subtype == AccountSubtype.CREDIT_CARD
    if config.format == "xlsx":
        return SourceType.CARD_XLSX if card else SourceType.BANK_XLSX
    return SourceType.CARD_CSV if card else SourceType.BANK_CSV


def load_import_account(
    session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID
) -> Account:
    account = session.scalars(
        select(Account).where(Account.workspace_id == workspace_id, Account.id == account_id)
    ).first()
    if account is None:
        raise _not_found("account")
    if (
        account.status != AccountStatus.ACTIVE
        or account.subtype not in CASH_SUBTYPES
        or account.subtype == AccountSubtype.BROKER_CASH
        or account.currency is None
    ):
        # TODO(WI-15): broker accounts import through the IBKR mapping instead.
        raise AppError(
            "account_not_importable",
            "Statements can be imported into active bank, cash or card accounts only.",
            status_code=422,
            field="account_id",
        )
    return account


def store_source_file(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    data: bytes,
    sha256: str,
    source_type: SourceType,
    parser_version: str,
    store: BlobStore,
    retention_until: date | None,
) -> SourceFile:
    """Get or create the ``source_file`` for these bytes (stored encrypted once).

    If retention already deleted this file's raw blob, the re-uploaded bytes are stored again.
    """
    stmt = select(SourceFile).where(
        SourceFile.workspace_id == workspace_id, SourceFile.content_sha256 == sha256
    )
    existing = session.scalars(stmt).first()
    if existing is not None:
        if existing.encrypted_blob_ref == RAW_EXPIRED_REF:
            existing.encrypted_blob_ref = store.put(data)
            existing.retention_until = retention_until
            session.flush()
        return existing
    blob_id = store.put(data)
    try:
        new_id = session.scalar(
            insert(SourceFile)
            .values(
                workspace_id=workspace_id,
                source_type=source_type,
                content_sha256=sha256,
                encrypted_blob_ref=blob_id,
                byte_size=len(data),
                parser_version=parser_version,
                retention_until=retention_until,
            )
            .on_conflict_do_nothing(index_elements=["workspace_id", "content_sha256"])
            .returning(SourceFile.id)
        )
    except BaseException:
        store.delete(blob_id)
        raise
    if new_id is None:  # a concurrent upload of the same bytes won the race
        store.delete(blob_id)
        return session.scalars(stmt).one()
    source_file = session.get(SourceFile, new_id)
    assert source_file is not None  # noqa: S101 - just inserted
    return source_file


def create_import(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    account_id: uuid.UUID | None,
    profile_id: uuid.UUID,
    stream: BinaryIO,
    filename: str,
    store: BlobStore,
    max_bytes: int,
    actor: str = "owner",
    retention_until: date | None = None,
) -> CreatedImport:
    """Validate, store and stage an upload in the caller's transaction (flushes only).

    The client file name is used for the extension check only and never stored. IBKR Flex XML
    profiles take no ``account_id``: broker accounts are resolved per account alias at approval
    (:mod:`app.portfolio.broker_import`).
    """
    profile = session.scalars(
        select(ImportProfile).where(
            ImportProfile.workspace_id == workspace_id, ImportProfile.id == profile_id
        )
    ).first()
    if profile is None:
        raise _not_found("import profile")
    ref = to_ref(profile)
    config = ref.configuration
    account: Account | None = None
    if isinstance(config, IbkrFlexProfileConfig):
        if account_id is not None:
            raise AppError(
                "account_not_applicable",
                "Broker reports create their accounts per account alias; omit account_id.",
                status_code=422,
                field="account_id",
            )
        source_type = SourceType.IBKR_FLEX_XML
    else:
        if account_id is None:
            raise AppError(
                "account_required",
                "Statement imports need an account.",
                status_code=422,
                field="account_id",
            )
        account = load_import_account(session, workspace_id, account_id)
        source_type = _source_type(config, account)
    try:
        validated = validate_upload(
            stream, filename, max_bytes=max_bytes, expected_format=config.format
        )
    except ImportFileError as exc:
        raise file_error(exc) from None
    return stage_validated(
        session,
        workspace_id,
        file=validated,
        source_type=source_type,
        parser_version=parser_version_for(config),
        profile_id=profile.id,
        account_id=account.id if account is not None else None,
        store=store,
        retention_until=retention_until,
        actor=actor,
    )


def stage_validated(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    file: ValidatedFile,
    source_type: SourceType,
    parser_version: str,
    profile_id: uuid.UUID | None,
    account_id: uuid.UUID | None,
    store: BlobStore,
    retention_until: date | None,
    counters: dict[str, Any] | None = None,
    actor: str,
) -> CreatedImport:
    """Store a validated file once and get or create its batch and parse job (flushes only).

    A batch is one file read with one profile (or none) and one parser version, so the same
    bytes staged with another profile are a separate batch of the same source file; duplicate
    classification keeps their events from being posted twice. ``counters`` seeds a new batch
    and is merged into the counters of an existing one. An existing batch of another account is
    refused with ``import_account_mismatch`` (409) instead of being returned.
    """
    # Serialize concurrent uploads of the same bytes (the batch UQ is a backstop).
    advisory_xact_lock(session, f"import_upload:{workspace_id}:{file.sha256}")
    existing = session.scalars(
        select(ImportBatch)
        .join(
            SourceFile,
            (SourceFile.workspace_id == ImportBatch.workspace_id)
            & (SourceFile.id == ImportBatch.file_id),
        )
        .where(
            ImportBatch.workspace_id == workspace_id,
            SourceFile.content_sha256 == file.sha256,
            ImportBatch.profile_id.is_not_distinct_from(profile_id),
            ImportBatch.parser_version == parser_version,
        )
    ).first()
    # Checked before the file is stored, so a refused upload leaves no blob behind.
    if existing is not None and existing.account_id != account_id:
        raise AppError(
            "import_account_mismatch",
            "This file was already uploaded to a different account with this import profile."
            " To import it into this account, save a new version of the profile and upload the"
            " file with that version.",
            status_code=409,
            field="account_id",
        )
    source_file = store_source_file(
        session,
        workspace_id,
        data=file.data,
        sha256=file.sha256,
        source_type=source_type,
        parser_version=parser_version,
        store=store,
        retention_until=retention_until,
    )
    if existing is not None:
        if counters:
            existing.counters = {**existing.counters, **counters}
            session.flush()
        return CreatedImport(existing, parse_job_for(session, existing), created=False)
    batch = ImportBatch(
        workspace_id=workspace_id,
        file_id=source_file.id,
        account_id=account_id,
        profile_id=profile_id,
        parser_version=parser_version,
        status=ImportStage.UPLOADED,
        counters=counters or {},
        reconciliation_status=ReconciliationStatus.PENDING,
        revision=1,
    )
    session.add(batch)
    session.flush()
    job, _ = enqueue(
        session,
        job_type=PARSE_JOB_TYPE,
        idempotency_key=f"{PARSE_JOB_TYPE}:{batch.id}",
        resource_id=str(batch.id),
        workspace_id=workspace_id,
    )
    audit(session, workspace_id, "import_batch.created", "import_batch", batch.id, actor=actor)
    session.flush()
    return CreatedImport(batch, job, created=True)


def parse_job_for(session: Session, batch: ImportBatch) -> Job | None:
    return job_by_key(session, f"{PARSE_JOB_TYPE}:{batch.id}")


# --------------------------------------------------------------------------- parse


def load_existing_events(
    session: Session,
    workspace_id: uuid.UUID,
    account_id: uuid.UUID,
    *,
    fingerprints: set[str],
    external_ids: set[str],
) -> list[ExistingEvent]:
    """Existing source events of the account that share a fingerprint or a stable ID."""
    if not fingerprints and not external_ids:
        return []
    conds: list[ColumnElement[bool]] = []
    if fingerprints:
        conds.append(SourceEvent.row_fingerprint.in_(sorted(fingerprints)))
    if external_ids:
        conds.append(
            (SourceEvent.source_namespace == STATEMENT_NAMESPACE)
            & SourceEvent.external_id.in_(sorted(external_ids))
        )
    rows = session.execute(
        select(
            SourceEvent.id,
            SourceEvent.row_fingerprint,
            SourceEvent.occurrence,
            SourceEvent.external_id,
            SourceEvent.source_namespace,
        ).where(
            SourceEvent.workspace_id == workspace_id,
            SourceEvent.account_id == account_id,
            or_(*conds),
        )
    )
    return [
        ExistingEvent(
            id=r.id,
            fingerprint=r.row_fingerprint,
            occurrence=r.occurrence,
            external_id=r.external_id if r.source_namespace == STATEMENT_NAMESPACE else None,
        )
        for r in rows
    ]


def _event_fields(event: CashTransactionEvent) -> dict[str, Any]:
    return {
        "event_type": CASH_EVENT_TYPE,
        "booked_date": event.booked_date.isoformat(),
        "value_date": event.value_date.isoformat() if event.value_date else None,
        "amount": str(event.amount),
        "currency": event.currency,
        "description": event.description,
        "original_description": event.original_description,
        "reference": event.reference,
        "external_id": event.external_id,
    }


def _staged_rows(
    batch: ImportBatch, account: Account, result: ImportResult, blob_ref: str
) -> list[StagedRow]:
    rows: dict[int, StagedRow] = {}
    for err in result.row_errors:
        row = rows.get(err.row_number)
        detail = {"code": err.code.value, "column": err.column}
        if row is None:
            rows[err.row_number] = StagedRow(
                workspace_id=batch.workspace_id,
                batch_id=batch.id,
                row_number=err.row_number,
                raw_payload_ref=f"{blob_ref}#row={err.row_number}",
                normalized={"errors": [detail]},
                status=StagedRowStatus.INVALID,
                error_code=err.code.value,
            )
        else:
            row.normalized = {"errors": [*row.normalized.get("errors", []), detail]}
    for event in result.typed_events:
        if event.row_number in rows:
            continue  # an invalid row never also becomes an event
        if not isinstance(event, CashTransactionEvent):
            rows[event.row_number] = StagedRow(
                workspace_id=batch.workspace_id,
                batch_id=batch.id,
                row_number=event.row_number,
                raw_payload_ref=f"{blob_ref}#row={event.row_number}",
                normalized={"errors": [{"code": "unsupported_event_type", "column": None}]},
                status=StagedRowStatus.INVALID,
                error_code="unsupported_event_type",
            )
            continue
        fields = _event_fields(event)
        status, code = StagedRowStatus.PENDING, None
        if event.currency != account.currency:
            status, code = StagedRowStatus.INVALID, "account_currency_mismatch"
            fields["errors"] = [{"code": code, "column": "currency"}]
        rows[event.row_number] = StagedRow(
            workspace_id=batch.workspace_id,
            batch_id=batch.id,
            row_number=event.row_number,
            raw_payload_ref=f"{blob_ref}#row={event.row_number}",
            normalized=fields,
            fingerprint=row_fingerprint(
                account_id=account.id,
                booked_date=event.booked_date,
                amount=event.amount,
                currency=event.currency,
                description=event.description,
                reference=event.reference,
            ),
            external_id=event.external_id,
            status=status,
            error_code=code,
        )
    return [rows[n] for n in sorted(rows)]


def classify_staged(
    session: Session, batch: ImportBatch, rows: Sequence[StagedRow]
) -> dict[int, tuple[StagedRowStatus, dict[str, Any] | None, int]]:
    """Fresh classification of the classifiable rows: ``row_number -> (status, dup, k)``."""
    assert batch.account_id is not None  # noqa: S101 - statement batches always have one
    targets = [r for r in rows if r.fingerprint is not None and r.status != StagedRowStatus.INVALID]
    existing = load_existing_events(
        session,
        batch.workspace_id,
        batch.account_id,
        fingerprints={r.fingerprint for r in targets if r.fingerprint},
        external_ids={r.external_id for r in targets if r.external_id},
    )
    result = classify_rows(
        [RowIdentity(r.row_number, r.fingerprint or "", r.external_id) for r in targets],
        existing,
    )
    return {c.row_number: (c.status, c.as_json(), c.occurrence_in_file) for c in result}


def apply_classification(
    rows: Sequence[StagedRow],
    fresh: dict[int, tuple[StagedRowStatus, dict[str, Any] | None, int]],
) -> bool:
    """Write classification into pending/classifiable rows; returns True if anything changed."""
    changed = False
    for row in rows:
        if row.row_number not in fresh:
            continue
        if row.status not in CLASSIFIABLE and row.status != StagedRowStatus.PENDING:
            continue
        status, dup, k = fresh[row.row_number]
        normalized = dict(row.normalized)
        if row.status != status or normalized.get("duplicate") != dup:
            changed = changed or row.status != StagedRowStatus.PENDING
            row.status = status
            normalized["duplicate"] = dup
            normalized["occurrence_in_file"] = k
            row.normalized = normalized
    return changed


def counters_for(rows: Sequence[StagedRow]) -> dict[str, int]:
    def count(*statuses: StagedRowStatus) -> int:
        return sum(1 for r in rows if r.status in statuses)

    return {
        "rows": len(rows),
        "valid": count(StagedRowStatus.VALID),
        "invalid": count(StagedRowStatus.INVALID),
        "duplicates": count(StagedRowStatus.DUPLICATE),
        "duplicate_candidates": count(StagedRowStatus.DUPLICATE_CANDIDATE),
    }


def review_stage(counts: dict[str, int]) -> ImportStage:
    """``review_required`` when anything needs a look (errors, duplicates), else ``validated``."""
    if counts["invalid"] or counts["duplicates"] or counts["duplicate_candidates"]:
        return ImportStage.REVIEW_REQUIRED
    return ImportStage.VALIDATED


def _lock_batch(
    session: Session, workspace_id: uuid.UUID, batch_id: uuid.UUID
) -> ImportBatch | None:
    return session.scalars(
        select(ImportBatch)
        .where(ImportBatch.workspace_id == workspace_id, ImportBatch.id == batch_id)
        .with_for_update()
    ).first()


def lock_batch(session: Session, workspace_id: uuid.UUID, batch_id: uuid.UUID) -> ImportBatch:
    batch = _lock_batch(session, workspace_id, batch_id)
    if batch is None:
        raise _not_found("import batch")
    return batch


def lock_account_imports(session: Session, workspace_id: uuid.UUID, account_id: uuid.UUID) -> None:
    """Serialize duplicate classification + event creation per account (transaction-scoped)."""
    advisory_xact_lock(session, f"import_account:{workspace_id}:{account_id}")


def parse_batch(
    session: Session, workspace_id: uuid.UUID, batch_id: uuid.UUID, store: BlobStore
) -> ImportBatch:
    """Parse an ``uploaded`` batch into staged rows (idempotent: other states are left alone)."""
    batch = lock_batch(session, workspace_id, batch_id)
    if batch.status != ImportStage.UPLOADED:
        return batch
    source_file = session.get(SourceFile, batch.file_id)
    profile = session.get(ImportProfile, batch.profile_id) if batch.profile_id else None
    account = session.get(Account, batch.account_id) if batch.account_id else None
    if source_file is None:
        raise PermanentJobError("import_batch_incomplete")
    preserved: dict[str, Any] = {}
    if profile is not None:
        ref = to_ref(profile)
    elif source_file.source_type == SourceType.IBKR_FLEX_XML:
        # Profile-less IBKR batches (manual ``/imports/ibkr-flex`` upload and Flex Web Service
        # sync, WI-14) use the built-in flex-v1 profile; sync coverage survives (re)parsing.
        ref = ibkr_flex_ref()
        preserved = {k: batch.counters[k] for k in ("sync",) if k in batch.counters}
    else:
        raise PermanentJobError("import_batch_incomplete")
    try:
        data = store.get(source_file.encrypted_blob_ref)
    except StorageError as exc:
        raise RetryableJobError(exc.code) from None
    try:
        # The configured size limit was enforced at upload; stored bytes always fit.
        adapter = adapter_for(ref.configuration.format, max_bytes=len(data))
        result = adapter.parse(io.BytesIO(data), ref)
    except ImportFileError as exc:
        batch.status = ImportStage.FAILED
        batch.counters = {
            **preserved,
            "file_error": exc.code.value,
            "file_error_detail": exc.detail,
        }
        batch.revision += 1
        audit(
            session,
            workspace_id,
            "import_batch.failed",
            "import_batch",
            batch.id,
            actor="worker",
            reason_code=exc.code.value,
        )
        session.flush()
        return batch
    if isinstance(ref.configuration, IbkrFlexProfileConfig):
        return _parse_broker(
            session,
            batch,
            result,
            source_file.encrypted_blob_ref,
            ref.configuration.required_sections,
            preserved=preserved,
        )
    if account is None:
        raise PermanentJobError("import_batch_incomplete")
    rows = _staged_rows(batch, account, result, source_file.encrypted_blob_ref)
    apply_classification(rows, classify_staged(session, batch, rows))
    annotate_staged_rows(session, workspace_id, account, rows)  # WI-09 category suggestions
    session.add_all(rows)
    counts = counters_for(rows)
    balances = persist_statement_balances(session, batch, account, result)
    batch.counters = {
        **counts,
        "balances_reported": len(result.balance_snapshots),
        "period_start": _iso(result.manifest.reported_period_start),
        "period_end": _iso(result.manifest.reported_period_end),
        STATEMENT_BALANCES_KEY: balances,
    }
    # Reconciled after approval (app.ledger.reconciliation); without both statement balances
    # the batch can only ever be "unverified", never "reconciled".
    batch.reconciliation_status = (
        ReconciliationStatus.PENDING
        if has_statement_balances(balances)
        else ReconciliationStatus.UNVERIFIED
    )
    batch.status = review_stage(counts)  # uploaded -> validated (-> review_required)
    batch.revision += 1
    audit(session, workspace_id, "import_batch.parsed", "import_batch", batch.id, actor="worker")
    session.flush()
    return batch


def _parse_broker(
    session: Session,
    batch: ImportBatch,
    result: ImportResult,
    blob_ref: str,
    required_sections: Sequence[str],
    *,
    preserved: dict[str, Any] | None = None,
) -> ImportBatch:
    """Stage an IBKR report: one row per broker event; report facts kept for approval."""
    rows = broker_staging.staged_broker_rows(batch, result, blob_ref)
    batch.counters = {
        **(preserved or {}),
        "broker": broker_staging.broker_snapshot(result, required_sections),
    }
    lanes = sorted({r.normalized["account_alias"] for r in rows if r.fingerprint})
    for alias in lanes:
        advisory_xact_lock(session, f"import_broker:{batch.workspace_id}:{alias}")
    broker_staging.apply_broker_classification(
        rows, broker_staging.classify_broker_staged(session, batch, rows)
    )
    session.add_all(rows)
    counts = counters_for(rows)
    issues = len(result.issues)
    batch.counters = {
        **batch.counters,
        **counts,
        "issues": issues,
        "balances_reported": len(result.balance_snapshots),
        "positions_reported": len(result.position_snapshots),
        "period_start": _iso(result.manifest.reported_period_start),
        "period_end": _iso(result.manifest.reported_period_end),
    }
    batch.reconciliation_status = (
        ReconciliationStatus.PENDING
        if result.balance_snapshots or result.position_snapshots
        else ReconciliationStatus.UNVERIFIED
    )
    stage = review_stage(counts)
    batch.status = ImportStage.REVIEW_REQUIRED if issues else stage
    batch.revision += 1
    audit(
        session,
        batch.workspace_id,
        "import_batch.parsed",
        "import_batch",
        batch.id,
        actor="worker",
    )
    session.flush()
    return batch


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def parse_import_job(session: Session, ctx: JobContext) -> None:
    """``import.parse`` handler: ``resource_id`` is the batch id."""
    if ctx.workspace_id is None or ctx.resource_id is None:
        raise PermanentJobError("job_missing_resource")
    try:
        batch_id = uuid.UUID(ctx.resource_id)
    except ValueError:
        raise PermanentJobError("job_missing_resource") from None
    try:
        store = open_blob_store(ctx.settings)
    except StorageError as exc:
        raise RetryableJobError(exc.code) from None
    try:
        parse_batch(session, ctx.workspace_id, batch_id, store)
    except AppError as exc:
        raise PermanentJobError(exc.code) from None
