"""Every ``ReadModel`` maps a real source object, field by field. SYNTHETIC values.

mypy does not check the field names of ``from_attributes``, so these cases do: all values of a case
are different and set, so a missing, renamed or swapped field shows up.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from app.api.categories import RuleRead
from app.api.imports import ImportReconciliationRead
from app.api.jobs import JobRead
from app.api.reconciliation import (
    CheckpointRead,
    ReconciliationRead,
    StatementReconciliationRead,
    UnmatchedRowRead,
)
from app.api.transaction_review import CategorizeRead, FeedbackRead
from app.core.read_model import ReadModel
from app.ingestion.account_reconciliation import Checkpoint
from app.ingestion.enums import ReconciliationStatus
from app.ingestion.reconciliation_math import StatementReconciliation, UnmatchedRow
from app.intelligence.categorization.categorizing import CategorizeResult
from app.intelligence.models import CategoryFeedback, CategoryRule
from app.jobs.enums import JobState
from app.jobs.models import Job
from app.ledger.enums import AccountStatus, AccountType
from app.ledger.models import Account, Posting
from app.ledger.routes import AccountCreated, AccountRead, PostingRead


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def _s(n: int) -> str:
    return str(_id(n))


def _at(day: int) -> datetime:
    return datetime(2026, 5, day, 12, tzinfo=UTC)


UNMATCHED = UnmatchedRow(
    row_number=7, status="invalid", booked_date=date(2026, 5, 3), amount=Decimal("-4.50")
)
UNMATCHED_JSON = {
    "row_number": 7,
    "status": "invalid",
    "booked_date": "2026-05-03",
    "amount": "-4.50",
}

CASES: list[tuple[type[ReadModel], object, dict[str, Any]]] = [
    (
        JobRead,
        Job(
            id=_id(1),
            workspace_id=_id(2),
            job_type="import.parse",
            state=JobState.FAILED,
            attempts=2,
            max_attempts=5,
            next_run_at=_at(1),
            error_code="synthetic_error",
            created_at=_at(2),
            finished_at=_at(3),
        ),
        {
            "id": _s(1),
            "job_type": "import.parse",
            "state": "failed",
            "attempts": 2,
            "max_attempts": 5,
            "next_run_at": "2026-05-01T12:00:00Z",
            "error_code": "synthetic_error",
            "created_at": "2026-05-02T12:00:00Z",
            "finished_at": "2026-05-03T12:00:00Z",
        },
    ),
    (
        AccountRead,
        Account(
            id=_id(1),
            workspace_id=_id(2),
            label="Synthetic checking",
            institution_alias="Synthetic bank",
            type=AccountType.LIABILITY,
            subtype="credit_card",
            currency="CRC",
            status=AccountStatus.CLOSED,
            created_at=_at(1),
        ),
        {
            "id": _s(1),
            "label": "Synthetic checking",
            "institution_alias": "Synthetic bank",
            "type": "liability",
            "subtype": "credit_card",
            "currency": "CRC",
            "status": "closed",
            "created_at": "2026-05-01T12:00:00Z",
        },
    ),
    (
        PostingRead,
        Posting(
            id=_id(1),
            workspace_id=_id(2),
            entry_id=_id(3),
            account_id=_id(4),
            category_id=_id(5),
            signed_amount_native=Decimal("500.00"),
            currency="CRC",
            signed_amount_book=Decimal("1.00"),
            book_currency="USD",
            rate_used=Decimal("0.002"),
            fx_rate_id=_id(6),
            instrument_id=_id(7),
            signed_quantity=Decimal("3.5"),
        ),
        {
            "id": _s(1),
            "account_id": _s(4),
            "category_id": _s(5),
            "signed_amount_native": "500.00",
            "currency": "CRC",
            "signed_amount_book": "1.00",
            "book_currency": "USD",
            "rate_used": "0.002",
            "fx_rate_id": _s(6),
            "instrument_id": _s(7),
            "signed_quantity": "3.5",
        },
    ),
    (UnmatchedRowRead, UNMATCHED, UNMATCHED_JSON),
    (
        ReconciliationRead,
        StatementReconciliation(
            status=ReconciliationStatus.DISCREPANCY,
            basis="booked",
            period_start=date(2026, 4, 1),
            period_end=date(2026, 4, 30),
            opening_balance=Decimal("100.00"),
            closing_balance=Decimal("160.00"),
            statement_movement=Decimal("60.00"),
            booked_movement=Decimal("55.00"),
            expected_closing=Decimal("155.00"),
            difference=Decimal("5.00"),
            ledger_closing=Decimal("158.00"),
            ledger_difference=Decimal("2.00"),
            unmatched_rows=(UNMATCHED,),
            missing_inputs=("synthetic_input",),
        ),
        {
            "status": "discrepancy",
            "basis": "booked",
            "period_start": "2026-04-01",
            "period_end": "2026-04-30",
            "opening_balance": "100.00",
            "closing_balance": "160.00",
            "statement_movement": "60.00",
            "booked_movement": "55.00",
            "expected_closing": "155.00",
            "difference": "5.00",
            "ledger_closing": "158.00",
            "ledger_difference": "2.00",
            "unmatched_rows": [UNMATCHED_JSON],
            "missing_inputs": ["synthetic_input"],
        },
    ),
    (
        CheckpointRead,
        Checkpoint(
            snapshot_id=_id(1),
            as_of_date=date(2026, 4, 30),
            kind="closing",
            source_file_id=_id(2),
            statement_balance=Decimal("160.00"),
            ledger_balance=Decimal("158.00"),
            difference=Decimal("2.00"),
            status=ReconciliationStatus.DISCREPANCY,
        ),
        {
            "snapshot_id": _s(1),
            "as_of_date": "2026-04-30",
            "kind": "closing",
            "source_file_id": _s(2),
            "statement_balance": "160.00",
            "ledger_balance": "158.00",
            "difference": "2.00",
            "status": "discrepancy",
        },
    ),
    (
        RuleRead,
        CategoryRule(
            id=_id(1),
            workspace_id=_id(2),
            name="Synthetic rule",
            category_id=_id(3),
            keywords=["FRESH", "MARKET"],
            priority=40,
            match_mode="all",
            account_subtype="checking",
            direction="outflow",
            active=False,
            version=6,
            created_at=_at(1),
            updated_at=_at(2),
        ),
        {
            "id": _s(1),
            "name": "Synthetic rule",
            "category_id": _s(3),
            "keywords": ["FRESH", "MARKET"],
            "priority": 40,
            "match_mode": "all",
            "account_subtype": "checking",
            "direction": "outflow",
            "active": False,
            "version": 6,
            "created_at": "2026-05-01T12:00:00Z",
            "updated_at": "2026-05-02T12:00:00Z",
        },
    ),
    (
        CategorizeRead,
        CategorizeResult(
            event_id=_id(1),
            entry_id=_id(2),
            previous_entry_id=_id(3),
            category_id=_id(4),
            method="manual",
            changed=True,
        ),
        {
            "event_id": _s(1),
            "entry_id": _s(2),
            "previous_entry_id": _s(3),
            "category_id": _s(4),
            "method": "manual",
            "changed": True,
        },
    ),
    (
        FeedbackRead,
        CategoryFeedback(
            id=_id(1),
            workspace_id=_id(2),
            event_id=_id(3),
            proposed_category=_id(4),
            user_category=_id(5),
            method="rule_accepted",
            model_version="keywords-v1",
            confidence=Decimal("0.9"),
            reviewed_at=_at(1),
        ),
        {
            "id": _s(1),
            "proposed_category": _s(4),
            "user_category": _s(5),
            "method": "rule_accepted",
            "model_version": "keywords-v1",
            "reviewed_at": "2026-05-01T12:00:00Z",
        },
    ),
]

#: Extend a read model with values from another object; route tests cover them.
BUILT_BY_HAND: set[type[ReadModel]] = {
    AccountCreated,
    ImportReconciliationRead,
    StatementReconciliationRead,
}


@pytest.mark.parametrize(
    ("model", "source", "expected"), CASES, ids=[model.__name__ for model, _, _ in CASES]
)
def test_read_model_maps_its_source(
    model: type[ReadModel], source: object, expected: dict[str, Any]
) -> None:
    assert model.model_validate(source).model_dump(mode="json") == expected


def _subclasses(cls: type[ReadModel]) -> Iterator[type[ReadModel]]:
    for sub in cls.__subclasses__():
        yield sub
        yield from _subclasses(sub)


def test_every_read_model_has_a_case() -> None:
    import app.main  # noqa: F401 - defines every response model

    in_app = {m for m in _subclasses(ReadModel) if m.__module__.startswith("app.")}
    assert in_app == {model for model, _, _ in CASES} | BUILT_BY_HAND
