"""What staging and approval share for every import: rows, duplicate review, counters, stages.

Statement and broker imports differ in how an event becomes a row and how duplicates are found
(:mod:`app.ingestion.staging`, :mod:`app.ingestion.broker_staging`); everything here is the same
for both.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.ingestion.contracts import ImportResult, RowError, TypedEvent
from app.ingestion.enums import (
    ImportStage,
    ReconciliationStatus,
    StagedRowStatus,
    can_transition,
)
from app.ingestion.models import ImportBatch, StagedRow
from app.ledger.service import audit

#: Row statuses whose duplicate classification is (re)computed against the database.
CLASSIFIABLE = frozenset(
    {StagedRowStatus.VALID, StagedRowStatus.DUPLICATE, StagedRowStatus.DUPLICATE_CANDIDATE}
)


# --------------------------------------------------------------------------- staged rows


@dataclass(frozen=True)
class EventRow:
    """The fields of a staged row that depend on the kind of event."""

    normalized: dict[str, Any]
    fingerprint: str
    external_id: str | None
    error_code: str | None = None


def _error_detail(err: RowError) -> dict[str, Any]:
    detail: dict[str, Any] = {"code": err.code.value, "column": err.column}
    if err.section is not None:  # XML reports only
        detail["section"] = err.section
    return detail


def build_staged_rows(
    batch: ImportBatch,
    result: ImportResult,
    blob_ref: str,
    event_row: Callable[[TypedEvent], EventRow | None],
) -> list[StagedRow]:
    """One row per record of the file, in file order.

    A record with errors is ``invalid`` and never also becomes an event. ``event_row`` returns
    ``None`` for an event this kind of import does not support.
    """

    def staged(
        number: int,
        normalized: dict[str, Any],
        error_code: str | None = None,
        *,
        fingerprint: str | None = None,
        external_id: str | None = None,
    ) -> StagedRow:
        return StagedRow(
            workspace_id=batch.workspace_id,
            batch_id=batch.id,
            row_number=number,
            raw_payload_ref=f"{blob_ref}#row={number}",
            normalized=normalized,
            fingerprint=fingerprint,
            external_id=external_id,
            status=StagedRowStatus.INVALID if error_code else StagedRowStatus.PENDING,
            error_code=error_code,
        )

    rows: dict[int, StagedRow] = {}
    for err in result.row_errors:
        row = rows.get(err.row_number)
        if row is None:  # the first error gives the row its code
            rows[err.row_number] = staged(
                err.row_number, {"errors": [_error_detail(err)]}, err.code.value
            )
        else:
            row.normalized = {"errors": [*row.normalized["errors"], _error_detail(err)]}
    for event in result.typed_events:
        if event.row_number in rows:
            continue
        fields = event_row(event)
        if fields is None:
            code = "unsupported_event_type"
            rows[event.row_number] = staged(
                event.row_number, {"errors": [{"code": code, "column": None}]}, code
            )
            continue
        rows[event.row_number] = staged(
            event.row_number,
            fields.normalized,
            fields.error_code,
            fingerprint=fields.fingerprint,
            external_id=fields.external_id,
        )
    return [rows[n] for n in sorted(rows)]


# --------------------------------------------------------------------------- duplicate review


@dataclass(frozen=True)
class RowClassification:
    """Outcome of a duplicate check for one row."""

    status: StagedRowStatus
    duplicate: dict[str, Any] | None
    #: Position among equal rows of the file; stored for statement rows only.
    occurrence_in_file: int | None = None

    def differs_from(self, row: StagedRow) -> bool:
        return row.status != self.status or row.normalized.get("duplicate") != self.duplicate


def review_changed(rows: Sequence[StagedRow], fresh: Mapping[int, RowClassification]) -> bool:
    """True if a reviewed row would now be classified differently."""
    return any(
        row.status in CLASSIFIABLE
        and row.row_number in fresh
        and fresh[row.row_number].differs_from(row)
        for row in rows
    )


def apply_classification(rows: Sequence[StagedRow], fresh: Mapping[int, RowClassification]) -> bool:
    """Write ``fresh`` into pending and reviewed rows; True if a reviewed row changed."""
    changed = review_changed(rows, fresh)
    for row in rows:
        new = fresh.get(row.row_number)
        if new is None or not (row.status in CLASSIFIABLE or row.status == StagedRowStatus.PENDING):
            continue
        if new.differs_from(row):
            normalized = {**row.normalized, "duplicate": new.duplicate}
            if new.occurrence_in_file is not None:
                normalized["occurrence_in_file"] = new.occurrence_in_file
            row.status = new.status
            row.normalized = normalized
    return changed


# --------------------------------------------------------------------------- counters and stage


def counters_for(rows: Sequence[StagedRow]) -> dict[str, int]:
    def count(status: StagedRowStatus) -> int:
        return sum(1 for r in rows if r.status == status)

    return {
        "rows": len(rows),
        "valid": count(StagedRowStatus.VALID),
        "invalid": count(StagedRowStatus.INVALID),
        "duplicates": count(StagedRowStatus.DUPLICATE),
        "duplicate_candidates": count(StagedRowStatus.DUPLICATE_CANDIDATE),
    }


def needs_review(counts: dict[str, int]) -> bool:
    """Errors and duplicates need a look before approval."""
    return bool(counts["invalid"] or counts["duplicates"] or counts["duplicate_candidates"])


def advance_stage(batch: ImportBatch, target: ImportStage) -> None:
    """Move the batch to ``target``; only steps of ``IMPORT_STAGE_TRANSITIONS`` are possible.

    Staying in the same stage is not a step and is always fine.
    """
    if batch.status == target:
        return
    if not can_transition(batch.status, target):
        raise AppError("invalid_transition", "Invalid import state transition.", status_code=409)
    batch.status = target


def audit_batch(
    session: Session, batch: ImportBatch, action: str, *, actor: str, reason: str | None = None
) -> None:
    audit(
        session,
        batch.workspace_id,
        f"import_batch.{action}",
        "import_batch",
        batch.id,
        actor=actor,
        reason_code=reason,
    )


def finish_parse(
    session: Session,
    batch: ImportBatch,
    result: ImportResult,
    rows: Sequence[StagedRow],
    *,
    counters: dict[str, Any],
    verifiable: bool,
) -> None:
    """Record the outcome of a parse: counters, reconciliation status, stage, revision, audit.

    ``counters`` are kept next to the row counts. A batch that is not ``verifiable`` (no reported
    balances to compare with) can only ever be "unverified", never "reconciled".
    """
    counts = counters_for(rows)
    batch.counters = {
        **counters,
        **counts,
        "balances_reported": len(result.balance_snapshots),
        "period_start": iso(result.manifest.reported_period_start),
        "period_end": iso(result.manifest.reported_period_end),
    }
    batch.reconciliation_status = (
        ReconciliationStatus.PENDING if verifiable else ReconciliationStatus.UNVERIFIED
    )
    review = needs_review(counts) or bool(result.issues)
    advance_stage(batch, ImportStage.REVIEW_REQUIRED if review else ImportStage.VALIDATED)
    batch.revision += 1
    audit_batch(session, batch, "parsed", actor="worker")
    session.flush()


def iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None
