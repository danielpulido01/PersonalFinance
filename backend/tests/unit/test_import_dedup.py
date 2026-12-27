"""Duplicate classification and approval decision rules (pure functions, synthetic data)."""

from __future__ import annotations

import uuid

import pytest

from app.core.errors import AppError
from app.ingestion.approval import request_digest, resolve_actions
from app.ingestion.batch_source import RowDecision
from app.ingestion.dedup import (
    EXTERNAL_ID_MATCH,
    EXTERNAL_ID_MATCH_CONTENT_DIFFERS,
    EXTERNAL_ID_REPEATED_IN_FILE,
    FINGERPRINT_MATCH,
    FINGERPRINT_MATCH_WITHOUT_ID,
    ExistingEvent,
    RowIdentity,
    classify_rows,
)
from app.ingestion.enums import StagedRowStatus as S
from app.ingestion.models import StagedRow
from tests.support.api import assert_app_error


def _ev(fp: str, occ: int = 1, ext: str | None = None) -> ExistingEvent:
    return ExistingEvent(uuid.uuid4(), fp, occ, ext)


def test_identical_rows_in_one_file_are_distinct_occurrences() -> None:
    rows = [RowIdentity(n, "fpA", None) for n in (2, 3, 4)]
    result = classify_rows(rows, [])
    assert [c.status for c in result] == [S.VALID] * 3
    assert [c.occurrence_in_file for c in result] == [1, 2, 3]


def test_overlap_matches_kth_occurrence_only() -> None:
    first, second = _ev("fpA", 1), _ev("fpA", 2)
    rows = [RowIdentity(n, "fpA", None) for n in (2, 3, 4)]
    result = classify_rows(rows, [second, first])
    assert [c.status for c in result] == [S.DUPLICATE_CANDIDATE, S.DUPLICATE_CANDIDATE, S.VALID]
    assert [c.matched_source_event_id for c in result[:2]] == [first.id, second.id]
    assert result[0].reason == FINGERPRINT_MATCH


def test_stable_id_rules() -> None:
    existing = [_ev("fpA", 1, "ID-1"), _ev("fpB", 1, "ID-2"), _ev("fpC", 1, None)]
    rows = [
        RowIdentity(2, "fpA", "ID-1"),  # same id, same content
        RowIdentity(3, "fpX", "ID-2"),  # same id, different content
        RowIdentity(4, "fpZ", "ID-3"),  # new id
        RowIdentity(5, "fpZ", "ID-3"),  # id repeated inside the file
        RowIdentity(6, "fpC", "ID-4"),  # new id, but fingerprint of an id-less event
        RowIdentity(7, "fpA", "ID-5"),  # new id; same fingerprint as an id'd event: distinct
    ]
    got = {c.row_number: (c.status, c.reason) for c in classify_rows(rows, existing)}
    assert got == {
        2: (S.DUPLICATE, EXTERNAL_ID_MATCH),
        3: (S.DUPLICATE, EXTERNAL_ID_MATCH_CONTENT_DIFFERS),
        4: (S.VALID, None),
        5: (S.DUPLICATE, EXTERNAL_ID_REPEATED_IN_FILE),
        6: (S.DUPLICATE_CANDIDATE, FINGERPRINT_MATCH_WITHOUT_ID),
        7: (S.VALID, None),
    }


def test_same_description_and_amount_with_other_fingerprint_is_not_collapsed() -> None:
    # Different fingerprints (e.g. other date) never match, whatever the description says.
    result = classify_rows([RowIdentity(2, "fpOther", None)], [_ev("fpA")])
    assert result[0].status == S.VALID


def _row(n: int, status: S) -> StagedRow:
    return StagedRow(row_number=n, status=status, normalized={})


def test_resolve_actions_defaults_and_validation() -> None:
    rows = [_row(2, S.VALID), _row(3, S.DUPLICATE), _row(4, S.INVALID)]
    assert resolve_actions(rows, []) == {2: "accept", 3: "skip", 4: "reject"}
    assert resolve_actions(rows, [RowDecision(2, "reject")])[2] == "reject"
    not_allowed = "This decision is not allowed for the row's status."
    for bad, code, message in [
        ([RowDecision(4, "accept")], "invalid_decision", not_allowed),
        ([RowDecision(3, "accept")], "invalid_decision", not_allowed),
        (
            [RowDecision(9, "accept")],
            "unknown_row",
            "A decision names a row that is not in this import.",
        ),
        (
            [RowDecision(2, "accept"), RowDecision(2, "reject")],
            "duplicate_decision",
            "A row has more than one decision.",
        ),
    ]:
        with pytest.raises(AppError) as exc:
            resolve_actions(rows, bad)
        field = f"decisions.{len(bad) - 1}"
        assert_app_error(exc.value, 422, code, message, field)


def test_candidates_need_explicit_decision() -> None:
    rows = [_row(2, S.DUPLICATE_CANDIDATE)]
    with pytest.raises(AppError) as exc:
        resolve_actions(rows, [])
    assert_app_error(
        exc.value,
        422,
        "decision_required",
        "Every duplicate candidate needs an explicit accept/skip/reject decision.",
        "decisions",
    )
    assert resolve_actions(rows, [RowDecision(2, "accept")]) == {2: "accept"}
    assert resolve_actions(rows, [RowDecision(2, "skip")]) == {2: "skip"}


def test_request_digest_is_order_independent() -> None:
    a = request_digest(3, [RowDecision(2, "accept"), RowDecision(3, "skip")], None)
    b = request_digest(3, [RowDecision(3, "skip"), RowDecision(2, "accept")], None)
    assert a == b
    assert a != request_digest(4, [RowDecision(2, "accept"), RowDecision(3, "skip")], None)
