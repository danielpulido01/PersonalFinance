"""Staging of IBKR Activity Flex XML statements (manual upload *and* Flex Web Service sync).

Both entry points go through :func:`stage_ibkr_xml`: the exact bytes are stored encrypted once
(``source_file``, UQ(workspace, sha256)), an ``import_batch`` is created and the regular
``import.parse`` job is enqueued. :func:`app.ingestion.staging.parse_batch` parses these
profile-less batches with the built-in ``flex-v1`` profile and the WI-15 broker staging
(:mod:`app.ingestion.broker_staging`), exactly like profile-based IBKR uploads. A synced
statement and a manually uploaded file with the same bytes are the same source file and the
same batch.

Broker batches have no single ledger account (a Flex statement may cover several aliased
accounts), so ``import_batch.account_id`` and ``profile_id`` are NULL and the built-in
``flex-v1`` profile is used. Approval maps broker activity to the ledger and snapshots
(:mod:`app.portfolio.broker_import`, WI-15).
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import PurePath
from typing import Any, BinaryIO

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.storage import BlobStore
from app.ingestion.adapters.ibkr_xml import ADAPTER_NAME, ADAPTER_VERSION
from app.ingestion.enums import ImportStage, ReconciliationStatus, SourceType
from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.file_validation import read_bounded
from app.ingestion.models import ImportBatch
from app.ingestion.staging import (
    PARSE_JOB_TYPE,
    CreatedImport,
    parse_job_for,
    store_source_file,
)
from app.jobs.queue import enqueue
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
