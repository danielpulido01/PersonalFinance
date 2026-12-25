"""Domain enums and state machines."""

from __future__ import annotations

import itertools

from app.ingestion.enums import IMPORT_STAGE_TRANSITIONS, ImportStage, can_transition
from app.jobs.enums import TERMINAL_JOB_STATES, JobState
from app.ledger.enums import SUBTYPES_BY_TYPE, AccountType, EntryStatus, is_entry_mutable


def test_import_happy_path_is_allowed() -> None:
    path = [
        ImportStage.UPLOADED,
        ImportStage.VALIDATED,
        ImportStage.REVIEW_REQUIRED,
        ImportStage.APPROVED,
        ImportStage.POSTED,
        ImportStage.RECONCILED,
    ]
    assert all(can_transition(a, b) for a, b in itertools.pairwise(path))
    assert can_transition(ImportStage.POSTED, ImportStage.DISCREPANCY)


def test_import_cannot_skip_or_go_back() -> None:
    assert not can_transition(ImportStage.UPLOADED, ImportStage.POSTED)
    assert not can_transition(ImportStage.POSTED, ImportStage.APPROVED)
    assert not can_transition(ImportStage.REVIEW_REQUIRED, ImportStage.POSTED)
    assert IMPORT_STAGE_TRANSITIONS[ImportStage.FAILED] == frozenset()
    assert set(IMPORT_STAGE_TRANSITIONS) == set(ImportStage)


def test_every_account_type_has_subtypes() -> None:
    assert set(SUBTYPES_BY_TYPE) == set(AccountType)
    assert all(SUBTYPES_BY_TYPE.values())


def test_only_drafts_are_mutable() -> None:
    assert is_entry_mutable(EntryStatus.DRAFT)
    assert not is_entry_mutable(EntryStatus.POSTED)
    assert not is_entry_mutable(EntryStatus.REVERSED)


def test_job_terminal_states() -> None:
    assert JobState.QUEUED not in TERMINAL_JOB_STATES
    assert JobState.RUNNING not in TERMINAL_JOB_STATES
    assert {JobState.SUCCEEDED, JobState.FAILED} <= TERMINAL_JOB_STATES
