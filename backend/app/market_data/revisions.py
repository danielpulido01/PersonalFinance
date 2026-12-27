"""Storing observations as revisions, shared by FX rates and prices.

Rows are never updated or deleted. A new identity is stored as revision 1, a value equal to the
*latest* revision is not stored again (so an import is idempotent), and any other value is
stored as ``latest + 1``. The caller says what the identity and the compared value are.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.base import Base


class RowOutcome(StrEnum):
    INSERTED = "inserted"
    REVISED = "revised"
    UNCHANGED = "unchanged"


@dataclass(slots=True)
class RevisionSummary[R]:
    #: ``(row, outcome, revision)`` in the order of the given rows.
    outcomes: list[tuple[R, RowOutcome, int]] = field(default_factory=list)

    def _count(self, wanted: RowOutcome) -> int:
        return sum(1 for _, outcome, _ in self.outcomes if outcome is wanted)

    @property
    def inserted(self) -> int:
        return self._count(RowOutcome.INSERTED)

    @property
    def revised(self) -> int:
        return self._count(RowOutcome.REVISED)

    @property
    def unchanged(self) -> int:
        return self._count(RowOutcome.UNCHANGED)


def append_revisions[R, K: Hashable, V](
    session: Session,
    rows: Sequence[R],
    *,
    lock_key: int,
    key: Callable[[R], K],
    value: Callable[[R], V],
    stored: Callable[[], Iterable[tuple[K, int, V]]],
    make: Callable[[R, int], Base],
) -> RevisionSummary[R]:
    """Store ``rows`` in order; the caller owns the transaction.

    ``stored`` returns ``(identity, revision, value)`` of the revisions that may match and is
    called only after the transaction-scoped advisory lock ``lock_key`` is held, so concurrent
    imports are serialized. The unique constraint on ``revision`` is the final guard.
    """
    summary = RevisionSummary[R]()
    if not rows:
        return summary
    session.execute(select(func.pg_advisory_xact_lock(lock_key)))
    latest: dict[K, tuple[int, V]] = {}
    for identity, revision, current in stored():
        if identity not in latest or revision > latest[identity][0]:
            latest[identity] = (revision, current)
    for row in rows:
        identity, new = key(row), value(row)
        previous = latest.get(identity)
        if previous is not None and previous[1] == new:
            summary.outcomes.append((row, RowOutcome.UNCHANGED, previous[0]))
            continue
        revision = 1 if previous is None else previous[0] + 1
        session.add(make(row, revision))
        latest[identity] = (revision, new)
        outcome = RowOutcome.INSERTED if previous is None else RowOutcome.REVISED
        summary.outcomes.append((row, outcome, revision))
    session.flush()
    return summary
