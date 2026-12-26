"""Staging of IBKR Activity Flex XML statements (manual upload *and* Flex Web Service sync).

Both entry points go through :func:`stage_ibkr_xml`: the exact bytes are stored encrypted once
(``source_file``, UQ(workspace, sha256)), an ``import_batch`` is created and the regular
``import.parse`` job is enqueued. :func:`app.ingestion.staging.parse_batch` dispatches IBKR
sources to :func:`parse_ibkr_batch`, which runs the WI-13 adapter
(:class:`~app.ingestion.adapters.ibkr_xml.IbkrFlexXmlAdapter`) and writes one ``staged_row``
per mapped record. A synced statement and a manually uploaded file with the same bytes are the
same source file and the same batch.

Broker batches have no single ledger account (a Flex statement may cover several aliased
accounts), so ``import_batch.account_id`` and ``profile_id`` are NULL and the built-in
``flex-v1`` profile is used. They stay in ``review_required``: mapping broker activity to the
ledger and snapshots is WI-15 (approval answers ``import_not_ready`` until then).
"""

from __future__ import annotations

import hashlib
import io
import uuid
from pathlib import PurePath
from typing import Any, BinaryIO

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.storage import BlobStore, StorageError
from app.ingestion.adapters.ibkr_xml import ADAPTER_NAME, ADAPTER_VERSION, IbkrFlexXmlAdapter
from app.ingestion.contracts import ImportResult
from app.ingestion.enums import ImportStage, ReconciliationStatus, SourceType, StagedRowStatus
from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.examples import IBKR_FLEX, ibkr_flex_ref
from app.ingestion.file_validation import read_bounded
from app.ingestion.models import ImportBatch, SourceFile, StagedRow
from app.ingestion.staging import (
    PARSE_JOB_TYPE,
    CreatedImport,
    counters_for,
    parse_job_for,
    store_source_file,
)
from app.jobs.queue import enqueue
from app.jobs.registry import RetryableJobError
from app.ledger.service import audit

IBKR_PARSER_VERSION = f"{ADAPTER_NAME}/{ADAPTER_VERSION}"[:32]
#: Counter keys that survive (re)parsing: sync coverage is recorded when the source is fetched.
PRESERVED_COUNTERS = ("sync",)

_BINARY_PREFIXES = (b"PK\x03\x04", b"%PDF", b"MZ", b"\x1f\x8b", b"\x7fELF", b"\x89PNG")


def check_xml_bytes(data: bytes) -> None:
    """Cheap pre-checks; the adapter does the real (secure) XML parse in the worker."""
    if not data:
        raise ImportFileError(FileErrorCode.EMPTY_FILE)
    if any(data.startswith(p) for p in _BINARY_PREFIXES) or b"\x00" in data:
        raise ImportFileError(FileErrorCode.SIGNATURE_MISMATCH)
    if not data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        raise ImportFileError(FileErrorCode.SIGNATURE_MISMATCH)


def validate_ibkr_xml_upload(stream: BinaryIO, filename: str, *, max_bytes: int) -> bytes:
    """Manual upload checks: ``.xml`` extension, size cap, XML-looking text content."""
    if PurePath(filename.replace("\\", "/")).suffix.lower() != ".xml":
        raise ImportFileError(FileErrorCode.UNSUPPORTED_EXTENSION)
    data, _ = read_bounded(stream, max_bytes)
    check_xml_bytes(data)
    return data


def stage_ibkr_xml(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    data: bytes,
    store: BlobStore,
    max_bytes: int,
    actor: str = "owner",
    sync: dict[str, Any] | None = None,
) -> CreatedImport:
    """Store the statement encrypted once and stage it (caller's transaction; flushes only).

    ``sync`` (Flex Web Service metadata: job id, requested vs actual coverage) is recorded in
    the batch counters, also when these exact bytes were imported before.
    """
    if len(data) > max_bytes:
        raise ImportFileError(FileErrorCode.FILE_TOO_LARGE)
    check_xml_bytes(data)
    sha256 = hashlib.sha256(data).hexdigest()
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"import_upload:{workspace_id}:{sha256}"},
    )
    source_file = store_source_file(
        session,
        workspace_id,
        data=data,
        sha256=sha256,
        source_type=SourceType.IBKR_FLEX_XML,
        parser_version=IBKR_PARSER_VERSION,
        store=store,
    )
    existing = session.scalars(
        select(ImportBatch).where(
            ImportBatch.workspace_id == workspace_id,
            ImportBatch.file_id == source_file.id,
            ImportBatch.profile_id.is_(None),
            ImportBatch.parser_version == IBKR_PARSER_VERSION,
        )
    ).first()
    if existing is not None:
        if sync is not None:
            existing.counters = {**existing.counters, "sync": sync}
            session.flush()
        return CreatedImport(existing, parse_job_for(session, existing), created=False)
    batch = ImportBatch(
        workspace_id=workspace_id,
        file_id=source_file.id,
        account_id=None,
        profile_id=None,
        parser_version=IBKR_PARSER_VERSION,
        status=ImportStage.UPLOADED,
        counters={"sync": sync} if sync is not None else {},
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


def _preserved(batch: ImportBatch) -> dict[str, Any]:
    return {k: batch.counters[k] for k in PRESERVED_COUNTERS if k in batch.counters}


def _staged_rows(batch: ImportBatch, result: ImportResult, blob_ref: str) -> list[StagedRow]:
    issues: dict[int, list[str]] = {}
    for issue in result.issues:
        for n in issue.row_numbers:
            issues.setdefault(n, []).append(issue.code)
    rows: dict[int, StagedRow] = {}
    for err in result.row_errors:
        detail = {"code": err.code.value, "column": err.column, "section": err.section}
        row = rows.get(err.row_number)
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
            continue
        fields = event.model_dump(mode="json", exclude={"row_number"})
        if event.row_number in issues:
            fields["issues"] = issues[event.row_number]
        rows[event.row_number] = StagedRow(
            workspace_id=batch.workspace_id,
            batch_id=batch.id,
            row_number=event.row_number,
            raw_payload_ref=f"{blob_ref}#row={event.row_number}",
            normalized=fields,
            external_id=event.external_id,
            status=StagedRowStatus.VALID,
        )
    return [rows[n] for n in sorted(rows)]


def parse_ibkr_batch(
    session: Session, batch: ImportBatch, source_file: SourceFile, store: BlobStore
) -> ImportBatch:
    """Parse an ``uploaded`` IBKR batch (the caller holds the batch row lock)."""
    try:
        data = store.get(source_file.encrypted_blob_ref)
    except StorageError as exc:
        raise RetryableJobError(exc.code) from None
    try:
        result = IbkrFlexXmlAdapter(max_bytes=max(len(data), 1)).parse(
            io.BytesIO(data), ibkr_flex_ref()
        )
    except ImportFileError as exc:
        batch.status = ImportStage.FAILED
        batch.counters = {**_preserved(batch), "file_error": exc.code.value}
        batch.revision += 1
        audit(
            session,
            batch.workspace_id,
            "import_batch.failed",
            "import_batch",
            batch.id,
            actor="worker",
            reason_code=exc.code.value,
        )
        session.flush()
        return batch
    rows = _staged_rows(batch, result, source_file.encrypted_blob_ref)
    session.add_all(rows)
    manifest = result.manifest
    batch.counters = {
        **_preserved(batch),
        **counters_for(rows),
        "balances_reported": len(result.balance_snapshots),
        "positions_reported": len(result.position_snapshots),
        "accounts": len(result.accounts),
        "issues": [
            {"code": i.code, "section": i.section, "rows": len(i.row_numbers)}
            for i in result.issues
        ],
        "mapping_version": IBKR_FLEX.mapping_version,
        "period_start": manifest.reported_period_start.isoformat()
        if manifest.reported_period_start
        else None,
        "period_end": manifest.reported_period_end.isoformat()
        if manifest.reported_period_end
        else None,
    }
    batch.reconciliation_status = (
        ReconciliationStatus.PENDING
        if result.balance_snapshots
        else ReconciliationStatus.UNVERIFIED
    )
    # TODO(WI-15): map broker events to the ledger/snapshots; until then every broker batch
    # needs review and cannot be approved.
    batch.status = ImportStage.REVIEW_REQUIRED
    batch.revision += 1
    audit(
        session, batch.workspace_id, "import_batch.parsed", "import_batch", batch.id, actor="worker"
    )
    session.flush()
    return batch
