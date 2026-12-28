"""Domain enums and state machines."""

from __future__ import annotations

import itertools
import re

from sqlalchemy import CheckConstraint

from app.ingestion.enums import IMPORT_STAGE_TRANSITIONS, ImportStage, can_transition
from app.jobs.enums import TERMINAL_JOB_STATES, JobState
from app.ledger.enums import (
    ANCHORED_SUBTYPES,
    NET_WORTH_CASH_SUBTYPES,
    PORTFOLIO_SUBTYPES,
    SINGLE_CURRENCY_SUBTYPES,
    SUBTYPES_BY_TYPE,
    TRANSFERABLE_SUBTYPES,
    AccountType,
)
from app.ledger.models import Account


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


def test_subtype_sets() -> None:
    bank = {"checking", "savings", "cash"}
    assert bank | {"credit_card", "broker_cash"} == SINGLE_CURRENCY_SUBTYPES
    assert bank | {"credit_card", "broker_cash"} == TRANSFERABLE_SUBTYPES
    assert bank | {"credit_card", "broker_cash", "loan"} == ANCHORED_SUBTYPES
    # A credit card is a liability, so it is never shown as cash.
    assert bank | {"broker_cash"} == NET_WORTH_CASH_SUBTYPES
    assert {"broker_cash", "broker_security"} == PORTFOLIO_SUBTYPES


def test_database_requires_a_currency_for_the_same_subtypes() -> None:
    (check,) = [
        c
        for c in Account.__table__.constraints  # type: ignore[attr-defined]
        if isinstance(c, CheckConstraint) and "currency IS NOT NULL" in str(c.sqltext)
    ]
    assert set(re.findall(r"'(\w+)'", str(check.sqltext))) == SINGLE_CURRENCY_SUBTYPES


def test_job_terminal_states() -> None:
    assert JobState.QUEUED not in TERMINAL_JOB_STATES
    assert JobState.RUNNING not in TERMINAL_JOB_STATES
    assert {JobState.SUCCEEDED, JobState.FAILED} <= TERMINAL_JOB_STATES
