"""Rules shared by every import: stage changes, duplicate review and the choice of source."""

from __future__ import annotations

import itertools
import uuid
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.ingestion.batch_source import StatementSource
from app.ingestion.review import (
    RowClassification,
    advance_stage,
    apply_classification,
    review_changed,
)
from app.ledger.models import Account
from app.portfolio.batch_sources import BrokerSource, batch_source_for
from app.sources.enums import IMPORT_STAGE_TRANSITIONS, ImportStage, StagedRowStatus
from app.sources.models import ImportBatch, StagedRow
from tests.support.api import assert_app_error

S = StagedRowStatus
DUP = {"reason": "fingerprint_match", "matched_source_event_id": None}


@pytest.mark.parametrize(("current", "target"), list(itertools.product(ImportStage, ImportStage)))
def test_advance_stage_follows_the_transition_table(
    current: ImportStage, target: ImportStage
) -> None:
    batch = ImportBatch(status=current)
    if target == current or target in IMPORT_STAGE_TRANSITIONS[current]:
        advance_stage(batch, target)
        assert batch.status == target
    else:
        with pytest.raises(AppError) as info:
            advance_stage(batch, target)
        assert (info.value.code, info.value.status_code) == ("invalid_transition", 409)
        assert batch.status == current


def test_a_file_that_needs_review_goes_there_directly_and_never_back() -> None:
    assert ImportStage.REVIEW_REQUIRED in IMPORT_STAGE_TRANSITIONS[ImportStage.UPLOADED]
    assert ImportStage.VALIDATED not in IMPORT_STAGE_TRANSITIONS[ImportStage.REVIEW_REQUIRED]


def _row(status: S, **normalized: Any) -> StagedRow:
    return StagedRow(row_number=2, status=status, normalized=normalized)


def test_first_classification_is_not_a_change() -> None:
    rows = [_row(S.PENDING)]
    fresh = {2: RowClassification(S.DUPLICATE_CANDIDATE, DUP, 1)}
    assert not apply_classification(rows, fresh)
    assert rows[0].status == S.DUPLICATE_CANDIDATE
    assert rows[0].normalized == {"duplicate": DUP, "occurrence_in_file": 1}


@pytest.mark.parametrize(
    ("row", "fresh", "changed"),
    [
        (_row(S.VALID, duplicate=None), RowClassification(S.VALID, None), False),
        (_row(S.VALID, duplicate=None), RowClassification(S.DUPLICATE, DUP), True),
        (_row(S.DUPLICATE, duplicate=None), RowClassification(S.DUPLICATE, DUP), True),
        (_row(S.INVALID), RowClassification(S.VALID, None), False),
        (_row(S.POSTED), RowClassification(S.DUPLICATE, DUP), False),
    ],
)
def test_only_reviewed_rows_can_change_the_review(
    row: StagedRow, fresh: RowClassification, changed: bool
) -> None:
    before = (row.status, row.normalized)
    assert review_changed([row], {2: fresh}) is changed
    assert not review_changed([row], {})
    assert apply_classification([row], {2: fresh}) is changed
    if changed:
        # Broker rows have no occurrence, so the key is not added.
        assert (row.status, row.normalized) == (fresh.status, {"duplicate": fresh.duplicate})
    else:
        assert (row.status, row.normalized) == before


class _Accounts(Session):
    def get(self, *args: Any, **kwargs: Any) -> Any:
        return Account(id=args[1])


def test_source_is_chosen_by_the_kind_of_batch() -> None:
    report = ImportBatch(account_id=None, counters={"broker": {}})
    assert isinstance(batch_source_for(_Accounts(), report), BrokerSource)
    account_id = uuid.uuid4()
    source = batch_source_for(_Accounts(), ImportBatch(account_id=account_id, counters={}))
    assert isinstance(source, StatementSource) and source.account.id == account_id
    with pytest.raises(AppError) as info:
        batch_source_for(_Accounts(), ImportBatch(account_id=None, counters={}))
    assert_app_error(info.value, 409, "import_not_ready", "This import has no account.")
