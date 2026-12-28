"""Enumerations of the source tables and the import stage state machine (blueprint section 4)."""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    """Open-ended source/file kind (no DB CHECK)."""

    BANK_CSV = "bank_csv"
    BANK_XLSX = "bank_xlsx"
    CARD_CSV = "card_csv"
    CARD_XLSX = "card_xlsx"
    IBKR_FLEX_XML = "ibkr_flex_xml"
    MANUAL = "manual"


class ImportStage(StrEnum):
    """Import batch lifecycle.

    ``uploaded -> validated -> review_required -> approved -> posted -> reconciled | discrepancy``.
    A file with errors, duplicates or report issues goes straight from ``uploaded`` to
    ``review_required``; ``validated -> approved`` skips review when nothing needs it. ``failed``
    is the terminal state for files that cannot be parsed/validated at all. A re-run is a new
    batch revision.
    """

    UPLOADED = "uploaded"
    VALIDATED = "validated"
    REVIEW_REQUIRED = "review_required"
    APPROVED = "approved"
    POSTED = "posted"
    RECONCILED = "reconciled"
    DISCREPANCY = "discrepancy"
    FAILED = "failed"


#: Enforced by :func:`app.ingestion.review.advance_stage`.
IMPORT_STAGE_TRANSITIONS: dict[ImportStage, frozenset[ImportStage]] = {
    ImportStage.UPLOADED: frozenset(
        {ImportStage.VALIDATED, ImportStage.REVIEW_REQUIRED, ImportStage.FAILED}
    ),
    ImportStage.VALIDATED: frozenset(
        {ImportStage.REVIEW_REQUIRED, ImportStage.APPROVED, ImportStage.FAILED}
    ),
    ImportStage.REVIEW_REQUIRED: frozenset({ImportStage.APPROVED, ImportStage.FAILED}),
    ImportStage.APPROVED: frozenset({ImportStage.POSTED}),
    ImportStage.POSTED: frozenset({ImportStage.RECONCILED, ImportStage.DISCREPANCY}),
    # Reconciliation can be re-run when new balances arrive.
    ImportStage.RECONCILED: frozenset({ImportStage.DISCREPANCY}),
    ImportStage.DISCREPANCY: frozenset({ImportStage.RECONCILED}),
    ImportStage.FAILED: frozenset(),
}


def can_transition(current: ImportStage, target: ImportStage) -> bool:
    return target in IMPORT_STAGE_TRANSITIONS[current]


class ReconciliationStatus(StrEnum):
    """``unverified`` when balances are missing - never reported as reconciled."""

    PENDING = "pending"
    UNVERIFIED = "unverified"
    RECONCILED = "reconciled"
    DISCREPANCY = "discrepancy"


class StagedRowStatus(StrEnum):
    """Candidate status of a staged row (no DB CHECK).

    After parsing: ``valid`` (new event), ``invalid`` (row error), ``duplicate`` (provider stable
    ID already imported), ``duplicate_candidate`` (fingerprint/occurrence matches an existing
    event; needs an explicit decision). After approval: ``posted``, ``skipped`` (kept visible as
    a duplicate of an existing event) or ``rejected``; ``invalid`` rows stay ``invalid``.
    """

    PENDING = "pending"
    VALID = "valid"
    INVALID = "invalid"
    DUPLICATE = "duplicate"
    DUPLICATE_CANDIDATE = "duplicate_candidate"
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    POSTED = "posted"
    SKIPPED = "skipped"
