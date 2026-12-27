"""Plain input snapshot for the finance reports (no ORM objects, no I/O).

The repository (:mod:`app.finance.repository`) loads these from the database; the pure report
functions take them as arguments, so a report is reproducible from its inputs alone and its
``input_manifest_hash`` identifies exactly which rows it used.

Sign convention (ledger): ``amount_native``/``amount_book`` are debit-positive /
credit-negative, exactly as stored on ``private.posting``. Assets held are positive, liabilities
owed are negative, income is negative (a credit) and expense is positive (a debit).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app.market_data.fx import DEFAULT_STALE_AFTER_DAYS, FxObservation


@dataclass(frozen=True, slots=True)
class AccountRef:
    id: uuid.UUID
    label: str
    type: str  # AccountType value
    subtype: str  # AccountSubtype value
    currency: str | None


@dataclass(frozen=True, slots=True)
class PostingRow:
    """One posting of a posted (or later reversed) journal entry.

    ``entry_kind`` is the entry type that determines the reporting classification: for a
    reversal entry it is the type of the entry it reverses (a reversed transfer is still a
    transfer), and ``is_reversal`` is set so gross flows can be netted in the right bucket.
    ``reverses_entry_id`` is the reversed original's entry id (reversal postings only).
    """

    posting_id: uuid.UUID
    entry_id: uuid.UUID
    entry_kind: str
    is_reversal: bool
    effective_date: date
    account_id: uuid.UUID
    amount_native: Decimal
    currency: str
    amount_book: Decimal
    book_currency: str
    fx_rate_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    category_flow_group: str | None = None
    source_event_ids: tuple[uuid.UUID, ...] = ()
    reverses_entry_id: uuid.UUID | None = None

    @property
    def direction(self) -> int:
        """+1 for a debit in the *original* direction, -1 for a credit (reversals flipped)."""
        sign = 1 if self.amount_native > 0 else -1
        return -sign if self.is_reversal else sign


@dataclass(frozen=True, slots=True)
class FinanceSnapshot:
    """Everything a report reads. ``fx`` holds the observations available for conversion."""

    workspace_id: uuid.UUID
    book_currency: str
    accounts: dict[uuid.UUID, AccountRef]
    postings: tuple[PostingRow, ...]
    fx: tuple[FxObservation, ...] = ()
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS
    extra_manifest: dict[str, str] = field(default_factory=dict)
