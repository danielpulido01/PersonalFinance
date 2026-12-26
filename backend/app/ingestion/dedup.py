"""Duplicate classification of staged rows against existing source events (pure functions).

Identity rules (blueprint section 3 ``private.source_event`` and section 4 step 4):

* A row with a **provider stable ID** (``external_id``) is identified by it, scoped to the
  account and source namespace. An existing event with that ID makes the row a ``duplicate``
  (skipped by default; it can never be posted twice). A repeat of the same ID inside one file is
  also a ``duplicate``.
* A row without an ID is identified by ``(fingerprint, occurrence)``. The *k*-th row of a file
  with a given fingerprint corresponds to the *k*-th existing event with that fingerprint: if
  the account already has at least *k* such events the row is a ``duplicate_candidate`` (an
  overlapping file) that needs an explicit decision; otherwise it is a new ``valid`` event.
  Legitimate identical rows inside one file therefore stay distinct occurrences, and nothing
  is ever auto-collapsed by description and amount.
* A row with an ID that is new, but whose fingerprint matches an existing event that has *no*
  ID (e.g. imported from a layout without an ID column), is also a ``duplicate_candidate``.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.ingestion.enums import StagedRowStatus


@dataclass(frozen=True)
class RowIdentity:
    row_number: int
    fingerprint: str
    external_id: str | None


@dataclass(frozen=True)
class ExistingEvent:
    id: uuid.UUID
    fingerprint: str
    occurrence: int
    external_id: str | None


@dataclass(frozen=True)
class Classification:
    row_number: int
    status: StagedRowStatus
    reason: str | None = None
    matched_source_event_id: uuid.UUID | None = None
    occurrence_in_file: int = 1

    def as_json(self) -> dict[str, object] | None:
        if self.reason is None:
            return None
        return {
            "reason": self.reason,
            "matched_source_event_id": (
                str(self.matched_source_event_id) if self.matched_source_event_id else None
            ),
        }


EXTERNAL_ID_MATCH = "external_id_match"
EXTERNAL_ID_MATCH_CONTENT_DIFFERS = "external_id_match_content_differs"
EXTERNAL_ID_REPEATED_IN_FILE = "external_id_repeated_in_file"
FINGERPRINT_MATCH = "fingerprint_match"
FINGERPRINT_MATCH_WITHOUT_ID = "fingerprint_match_without_id"


def classify_rows(
    rows: Sequence[RowIdentity], existing: Iterable[ExistingEvent]
) -> list[Classification]:
    """Classify ``rows`` (in file order) against the account's existing source events."""
    by_fp: dict[str, list[ExistingEvent]] = defaultdict(list)
    by_ext: dict[str, ExistingEvent] = {}
    for event in existing:
        by_fp[event.fingerprint].append(event)
        if event.external_id is not None:
            by_ext[event.external_id] = event
    for events in by_fp.values():
        events.sort(key=lambda e: e.occurrence)

    seen_fp: dict[str, int] = defaultdict(int)
    seen_ext: set[str] = set()
    out: list[Classification] = []
    for row in sorted(rows, key=lambda r: r.row_number):
        seen_fp[row.fingerprint] += 1
        k = seen_fp[row.fingerprint]
        same_fp = by_fp.get(row.fingerprint, [])
        if row.external_id is not None:
            if row.external_id in seen_ext:
                out.append(
                    Classification(
                        row.row_number,
                        StagedRowStatus.DUPLICATE,
                        EXTERNAL_ID_REPEATED_IN_FILE,
                        occurrence_in_file=k,
                    )
                )
                continue
            seen_ext.add(row.external_id)
            match = by_ext.get(row.external_id)
            if match is not None:
                reason = (
                    EXTERNAL_ID_MATCH
                    if match.fingerprint == row.fingerprint
                    else EXTERNAL_ID_MATCH_CONTENT_DIFFERS
                )
                out.append(
                    Classification(
                        row.row_number,
                        StagedRowStatus.DUPLICATE,
                        reason,
                        match.id,
                        occurrence_in_file=k,
                    )
                )
                continue
            anonymous = [e for e in same_fp if e.external_id is None]
            if anonymous:
                out.append(
                    Classification(
                        row.row_number,
                        StagedRowStatus.DUPLICATE_CANDIDATE,
                        FINGERPRINT_MATCH_WITHOUT_ID,
                        anonymous[0].id,
                        occurrence_in_file=k,
                    )
                )
                continue
            out.append(Classification(row.row_number, StagedRowStatus.VALID, occurrence_in_file=k))
            continue
        if k <= len(same_fp):
            out.append(
                Classification(
                    row.row_number,
                    StagedRowStatus.DUPLICATE_CANDIDATE,
                    FINGERPRINT_MATCH,
                    same_fp[k - 1].id,
                    occurrence_in_file=k,
                )
            )
        else:
            out.append(Classification(row.row_number, StagedRowStatus.VALID, occurrence_in_file=k))
    return out
