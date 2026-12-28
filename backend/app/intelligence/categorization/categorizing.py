"""Categorize booked events, one at a time or by applying suggestions in bulk.

Posted entries are immutable, so re-categorizing a posted event is a correction (reversal +
replacement) through the WI-07 posting service. The counter leg goes to the category's ledger
account (income/expense by flow group) with ``posting.category_id`` set; transfer/investment/other
categories keep the review (suspense) leg and only tag it.

Rules never replace a category that is already set, and bulk application skips events whose
latest feedback is manual. Events that must not be categorized (see :mod:`.review`) are refused.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.scoped import get_scoped
from app.ingestion.models import SourceEvent
from app.intelligence.categorization.categories import _active_category
from app.intelligence.categorization.common import _err
from app.intelligence.categorization.ledger_mapping import (
    FeedbackMethod,
    counter_account_for,
    record_feedback,
)
from app.intelligence.categorization.review import (
    CATEGORIZABLE_EVENT_TYPES,
    MOVABLE_TYPES,
    ReviewFilters,
    _in_confirmed_transfer,
    latest_feedback,
    review_items,
)
from app.intelligence.categorization.suggestions import Suggester, _decimal
from app.ledger import queries
from app.ledger.common import audit
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, EntryStatus
from app.ledger.models import Account, EntrySource, JournalEntry, Posting
from app.ledger.service import correct_entry

MAX_BULK_APPLY = 500
RECATEGORIZE_REASON = "recategorized"


class NotCategorizableError(AppError):
    """The event's current entry must not be categorized (bulk application skips it)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=409)


@dataclass(frozen=True)
class CategorizeResult:
    event_id: uuid.UUID
    entry_id: uuid.UUID
    previous_entry_id: uuid.UUID
    category_id: uuid.UUID
    method: str
    changed: bool


def _load_event(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> SourceEvent:
    return get_scoped(
        session,
        SourceEvent,
        event_id,
        workspace_id,
        code="event_not_found",
        message="The transaction was not found.",
    )


def _active_link(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> EntrySource:
    link = queries.active_booking(session, workspace_id, event_id, lock=True)
    if link is None:
        raise _err("event_not_booked", "The transaction has no active journal entry.", status=409)
    return link


def _check_categorizable(session: Session, workspace_id: uuid.UUID, event: SourceEvent) -> None:
    if event.event_type not in CATEGORIZABLE_EVENT_TYPES:
        raise NotCategorizableError(
            "event_not_categorizable",
            "Broker activity is booked by its kind and cannot be categorized.",
        )
    if session.scalar(select(_in_confirmed_transfer(workspace_id, event.id))):
        raise NotCategorizableError(
            "event_in_confirmed_transfer",
            "The transaction is part of a confirmed transfer and cannot be categorized.",
        )


def _categorizable_legs(
    session: Session, event: SourceEvent, entry: JournalEntry
) -> tuple[Posting, Posting]:
    """``(statement leg, counter leg)`` of a two-leg entry whose counter leg may be moved."""
    own = [p for p in entry.postings if p.account_id == event.account_id]
    others = [p for p in entry.postings if p.account_id != event.account_id]
    if len(own) != 1 or len(others) != 1:
        # TODO(WI-08/WI-11): splits and multi-leg entries need a split editor.
        raise NotCategorizableError(
            "unsupported_entry_shape",
            "Only two-leg cash transactions can be categorized here.",
        )
    counter = others[0]
    account = session.get(Account, counter.account_id)
    assert account is not None  # noqa: S101 - FK
    if counter.instrument_id is not None or not (
        account.type in MOVABLE_TYPES or account.subtype == AccountSubtype.SUSPENSE
    ):
        raise NotCategorizableError(
            "event_not_categorizable",
            "The transaction is booked against another balance-sheet account, not a category.",
        )
    return own[0], counter


def categorize_event(
    session: Session,
    workspace_id: uuid.UUID,
    event_id: uuid.UUID,
    category_id: uuid.UUID,
    *,
    expected_entry_id: uuid.UUID | None = None,
    suggester: Suggester | None = None,
    only_if_uncategorized: bool = False,
    actor: str = "owner",
) -> CategorizeResult | None:
    """Confirm ``category_id`` for a booked cash event and record feedback.

    The counter leg moves to the category's ledger account via a correction (reversal +
    replacement). ``expected_entry_id`` is the optimistic revision: the entry the client saw.
    With ``only_if_uncategorized`` (bulk rule application) an event that already has a category
    or a manual label is left alone and ``None`` is returned. Raises
    :class:`NotCategorizableError` before writing anything when the entry must keep its legs.
    """
    suggester = suggester or Suggester.load(session, workspace_id)
    event = _load_event(session, workspace_id, event_id)
    category = _active_category(session, workspace_id, category_id, "category_id")
    link = _active_link(session, workspace_id, event.id)
    if expected_entry_id is not None and link.entry_id != expected_entry_id:
        raise _err(
            "revision_conflict",
            "The transaction changed since it was loaded; reload it.",
            status=409,
            field="expected_entry_id",
        )
    entry = session.get(JournalEntry, link.entry_id)
    assert entry is not None  # noqa: S101 - FK
    if entry.status != EntryStatus.POSTED:
        raise _err("event_not_booked", "The transaction has no posted entry.", status=409)
    # After the row lock: a transfer confirmed meanwhile is seen here or already moved the link.
    _check_categorizable(session, workspace_id, event)
    stmt_leg, counter = _categorizable_legs(session, event, entry)
    if only_if_uncategorized:
        fb = latest_feedback(session, workspace_id, [event.id]).get(event.id)
        if counter.category_id is not None or (fb and fb.method == FeedbackMethod.MANUAL):
            return None

    payload = event.canonical_payload
    account = session.get(Account, event.account_id)
    s = suggester.suggest(
        payload.get("description"),
        account.subtype if account else None,
        _decimal(payload.get("amount")),
    )
    target = counter_account_for(session, workspace_id, category, counter.currency)
    new_entry_id = entry.id
    changed = counter.account_id != target.id or counter.category_id != category.id
    if changed:
        draft = DraftEntry(
            effective_date=entry.effective_date,
            type=entry.type,
            description=entry.description,
            postings=(
                DraftPosting(
                    stmt_leg.account_id,
                    stmt_leg.signed_amount_native,
                    stmt_leg.currency,
                    fx_rate_id=stmt_leg.fx_rate_id,
                    category_id=stmt_leg.category_id,
                ),
                DraftPosting(
                    target.id,
                    counter.signed_amount_native,
                    counter.currency,
                    fx_rate_id=counter.fx_rate_id,
                    category_id=category.id,
                ),
            ),
        )
        result = correct_entry(
            session,
            workspace_id,
            entry.id,
            idempotency_key=f"categorize:{entry.id}:{category.id}",
            reason_code=RECATEGORIZE_REASON,
            replacement=draft,
            actor=actor,
        )
        assert result.replacement is not None  # noqa: S101 - replacement given
        new_entry_id = result.replacement.id
    feedback = record_feedback(
        session,
        workspace_id,
        event_id=event.id,
        chosen=category.id,
        suggested=s.category_id if s else None,
        suggestion_method=s.method if s else None,
        model_version=s.model_version if s else None,
    )
    audit(
        session,
        workspace_id,
        "source_event.categorized",
        "source_event",
        event.id,
        actor=actor,
        reason_code=feedback.method,
    )
    session.flush()
    return CategorizeResult(
        event_id=event.id,
        entry_id=new_entry_id,
        previous_entry_id=entry.id,
        category_id=category.id,
        method=feedback.method,
        changed=changed,
    )


@dataclass(frozen=True)
class BulkResult:
    applied: list[CategorizeResult]
    #: No suggestion, a manual label, or an entry that cannot be categorized (e.g. multi-leg).
    skipped: int


def apply_suggestions(
    session: Session,
    workspace_id: uuid.UUID,
    filters: ReviewFilters,
    *,
    actor: str = "owner",
) -> BulkResult:
    """Confirm current suggestions for uncategorized events (never touches labelled ones)."""
    suggester = Suggester.load(session, workspace_id)
    scoped = ReviewFilters(
        start_date=filters.start_date,
        end_date=filters.end_date,
        account_id=filters.account_id,
        uncategorized=True,
        event_ids=filters.event_ids,
    )
    items, _ = review_items(
        session, workspace_id, scoped, limit=MAX_BULK_APPLY, suggester=suggester
    )
    applied: list[CategorizeResult] = []
    skipped = 0
    for item in items:
        if item.suggestion is None or item.feedback_method == FeedbackMethod.MANUAL:
            skipped += 1
            continue
        try:
            result = categorize_event(
                session,
                workspace_id,
                item.event.id,
                item.suggestion.category_id,
                suggester=suggester,
                only_if_uncategorized=True,
                actor=actor,
            )
        except NotCategorizableError:  # raised before any write: the rest still applies
            skipped += 1
            continue
        if result is None:
            skipped += 1
        else:
            applied.append(result)
    return BulkResult(applied=applied, skipped=skipped)
