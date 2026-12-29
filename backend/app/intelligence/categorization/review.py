"""The review list: imported events with their category, suggestion and status.

* **Transfers**: transfer status (``transfer_match``) is reported separately from category.
* **Not categorizable**: only bank/card rows (``cash_transaction``) are. Broker events are
  already booked by kind (trade, dividend, tax, fee...) or are contributions/withdrawals, and
  both legs of a confirmed transfer must stay on transfer clearing. Moving any of those legs
  would corrupt holdings, returns or the clearing balance, so they get no suggestion and are left
  out of the "uncategorized" filter. :func:`_refusal_expr` is the only place with these rules: the
  list reports its reason and :mod:`.categorizing` refuses with the same one.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, case, exists, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, aliased

from app.core.pagination import DateIdCursor, split_page
from app.intelligence.categorization.engine import Suggestion
from app.intelligence.categorization.ledger_mapping import FeedbackMethod
from app.intelligence.categorization.suggestions import Suggester, _decimal
from app.intelligence.models import CategoryFeedback
from app.ledger import queries
from app.ledger.enums import AccountSubtype, AccountType, TransferMatchStatus
from app.ledger.models import Account, Category, EntrySource, Posting, TransferMatch
from app.sources.models import SourceEvent

#: Source event types that can be categorized. ``broker_cash`` is left out on purpose for every
#: kind: the importer already books income, tax, interest and fees on their own accounts, and
#: deposits/withdrawals are external portfolio flows, not income or spending.
#: Fees, dividends, interest and withholding tax stay locked against a change by hand too (issue
#: #143): the broker's report states the kind, so a wrong category should be rare, and the lock
#: keeps tax and income figures reliable (withholding tax cannot become dividend income).
CATEGORIZABLE_EVENT_TYPES = ("cash_transaction",)
#: Account types a categorized leg may leave (besides review suspense). Any other balance-sheet
#: account (securities, transfer clearing, a bank account) holds a real balance.
MOVABLE_TYPES = (AccountType.INCOME, AccountType.EXPENSE)


class ReviewStatus(StrEnum):
    MANUAL = "manual"  # owner override; rules never change it
    CATEGORIZED = "categorized"  # confirmed (accepted suggestion or earlier choice)
    SUGGESTED = "suggested"  # uncategorized with a rule/keyword suggestion
    UNCATEGORIZED = "uncategorized"  # nothing matched: needs a reviewer
    NOT_CATEGORIZABLE = "not_categorizable"  # has no category and cannot get one here
    UNBOOKED = "unbooked"  # no active journal entry (e.g. voided)


class Refusal(StrEnum):
    """Why an event cannot be categorized."""

    NOT_BOOKED = "not_booked"
    BROKER_ACTIVITY = "broker_activity"
    CONFIRMED_TRANSFER = "confirmed_transfer"
    OTHER_ACCOUNT = "other_account"
    SEVERAL_LEGS = "several_legs"

    @property
    def code(self) -> str:
        """The API's error code."""
        return _REFUSAL_TEXTS[self][0]

    @property
    def message(self) -> str:
        return _REFUSAL_TEXTS[self][1]


_REFUSAL_TEXTS = {
    Refusal.NOT_BOOKED: ("event_not_booked", "The transaction has no active journal entry."),
    Refusal.BROKER_ACTIVITY: (
        "event_not_categorizable",
        "Broker activity is booked by its kind and cannot be categorized.",
    ),
    Refusal.CONFIRMED_TRANSFER: (
        "event_in_confirmed_transfer",
        "The transaction is part of a confirmed transfer and cannot be categorized.",
    ),
    Refusal.OTHER_ACCOUNT: (
        "event_not_categorizable",
        "The transaction is booked against another balance-sheet account, not a category.",
    ),
    Refusal.SEVERAL_LEGS: (
        "unsupported_entry_shape",
        "The transaction is split into several parts and cannot be categorized here.",
    ),
}


@dataclass(frozen=True)
class ReviewFilters:
    start_date: date | None = None
    end_date: date | None = None
    account_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    uncategorized: bool = False
    #: With ``uncategorized``: also entries split over several legs, although they are refused.
    include_split: bool = False
    event_ids: tuple[uuid.UUID, ...] | None = None


@dataclass(frozen=True)
class ReviewItem:
    event: SourceEvent
    account_label: str
    account_subtype: str
    entry_id: uuid.UUID | None
    category_id: uuid.UUID | None
    category_path: str | None
    flow_group: str | None
    review_status: ReviewStatus
    refusal: Refusal | None
    suggestion: Suggestion | None
    suggestion_path: str | None
    feedback_method: str | None
    transfer_status: str | None

    @property
    def amount(self) -> Decimal | None:
        return _decimal(self.event.canonical_payload.get("amount"))

    @property
    def description(self) -> str | None:
        value = self.event.canonical_payload.get("description")
        return str(value) if value is not None else None


def _counter_category_expr() -> Any:
    return (
        select(Posting.category_id)
        .where(
            Posting.entry_id == EntrySource.entry_id,
            Posting.workspace_id == EntrySource.workspace_id,
            Posting.account_id != SourceEvent.account_id,
        )
        .order_by(Posting.category_id.is_(None), Posting.id)
        .limit(1)
        .correlate(EntrySource, SourceEvent)
        .scalar_subquery()
    )


def _in_confirmed_transfer(workspace_id: uuid.UUID, event_id: Any) -> ColumnElement[bool]:
    return exists().where(
        TransferMatch.workspace_id == workspace_id,
        TransferMatch.status == TransferMatchStatus.CONFIRMED,
        or_(TransferMatch.event_a == event_id, TransferMatch.event_b == event_id),
    )


def _refusal_expr(workspace_id: uuid.UUID) -> ColumnElement[str | None]:
    """The :class:`Refusal` of the event booked by ``EntrySource``, NULL if it can be categorized.

    An event can be categorized when its entry has one leg on the statement account and one on an
    account the leg may leave.
    """
    counter = aliased(Account)
    movable_leg = (
        exists()
        .where(
            Posting.entry_id == EntrySource.entry_id,
            Posting.workspace_id == workspace_id,
            Posting.account_id != SourceEvent.account_id,
            Posting.instrument_id.is_(None),
            counter.id == Posting.account_id,
            or_(
                counter.type.in_(MOVABLE_TYPES),
                counter.subtype == AccountSubtype.SUSPENSE,
            ),
        )
        .correlate(EntrySource, SourceEvent)
    )
    own_leg = Posting.account_id == SourceEvent.account_id
    one_leg_each = (
        select(
            and_(
                func.count().filter(own_leg) == 1,
                func.count().filter(~own_leg) == 1,
            )
        )
        .where(Posting.entry_id == EntrySource.entry_id, Posting.workspace_id == workspace_id)
        .correlate(EntrySource, SourceEvent)
        .scalar_subquery()
    )
    in_transfer = _in_confirmed_transfer(workspace_id, SourceEvent.id).correlate(SourceEvent)
    return case(
        (EntrySource.entry_id.is_(None), Refusal.NOT_BOOKED.value),
        (SourceEvent.event_type.not_in(CATEGORIZABLE_EVENT_TYPES), Refusal.BROKER_ACTIVITY.value),
        (in_transfer, Refusal.CONFIRMED_TRANSFER.value),
        (~movable_leg, Refusal.OTHER_ACCOUNT.value),
        (~one_leg_each, Refusal.SEVERAL_LEGS.value),
        else_=None,
    )


def refusal_of(session: Session, workspace_id: uuid.UUID, link: EntrySource) -> Refusal | None:
    """Why the event booked by ``link`` cannot be categorized, if it cannot."""
    value = session.scalars(
        select(_refusal_expr(workspace_id))
        .select_from(EntrySource)
        .join(SourceEvent, SourceEvent.id == EntrySource.source_event_id)
        .where(
            EntrySource.workspace_id == workspace_id,
            EntrySource.entry_id == link.entry_id,
            EntrySource.source_event_id == link.source_event_id,
        )
    ).one()  # no row must not read as "can be categorized"
    return Refusal(value) if value is not None else None


def _descendants(categories: dict[uuid.UUID, Category], root: uuid.UUID) -> set[uuid.UUID]:
    out = {root}
    changed = True
    while changed:
        changed = False
        for c in categories.values():
            if c.parent_id in out and c.id not in out:
                out.add(c.id)
                changed = True
    return out


def latest_feedback(
    session: Session, workspace_id: uuid.UUID, event_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, CategoryFeedback]:
    if not event_ids:
        return {}
    rows = session.scalars(
        select(CategoryFeedback)
        .where(
            CategoryFeedback.workspace_id == workspace_id,
            CategoryFeedback.event_id.in_(list(event_ids)),
        )
        .order_by(
            CategoryFeedback.event_id,
            CategoryFeedback.reviewed_at.desc().nulls_last(),
            CategoryFeedback.created_at.desc(),
        )
        .ext(distinct_on(CategoryFeedback.event_id))
    )
    return {f.event_id: f for f in rows}


def _transfer_statuses(
    session: Session, workspace_id: uuid.UUID, event_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not event_ids:
        return {}
    out: dict[uuid.UUID, str] = {}
    rows = session.execute(
        select(TransferMatch.event_a, TransferMatch.event_b, TransferMatch.status).where(
            TransferMatch.workspace_id == workspace_id,
            TransferMatch.status != TransferMatchStatus.REJECTED,
            or_(
                TransferMatch.event_a.in_(list(event_ids)),
                TransferMatch.event_b.in_(list(event_ids)),
            ),
        )
    )
    for a, b, status in rows:
        for eid in (a, b):
            # confirmed wins over proposed
            if out.get(eid) != TransferMatchStatus.CONFIRMED:
                out[eid] = str(status)
    return out


def _review_query(
    workspace_id: uuid.UUID, filters: ReviewFilters, suggester: Suggester
) -> Select[SourceEvent, str, str, uuid.UUID, Any, str | None]:
    cat = _counter_category_expr()
    refusal = _refusal_expr(workspace_id)
    stmt = (
        select(
            SourceEvent,
            Account.label,
            Account.subtype,
            EntrySource.entry_id,
            cat.label("category_id"),
            refusal.label("refusal"),
        )
        .join(
            Account,
            and_(Account.id == SourceEvent.account_id, Account.workspace_id == workspace_id),
        )
        .outerjoin(
            EntrySource,
            and_(
                EntrySource.source_event_id == SourceEvent.id,
                queries.is_active_booking(workspace_id),
            ),
        )
        .where(SourceEvent.workspace_id == workspace_id)
    )
    if filters.start_date:
        stmt = stmt.where(SourceEvent.booked_date >= filters.start_date)
    if filters.end_date:
        stmt = stmt.where(SourceEvent.booked_date <= filters.end_date)
    if filters.account_id:
        stmt = stmt.where(SourceEvent.account_id == filters.account_id)
    if filters.event_ids is not None:
        stmt = stmt.where(SourceEvent.id.in_(list(filters.event_ids)))
    if filters.uncategorized:
        allowed: ColumnElement[bool] = refusal.is_(None)
        if filters.include_split:
            allowed = or_(allowed, refusal == Refusal.SEVERAL_LEGS.value)
        stmt = stmt.where(cat.is_(None), allowed)
    if filters.category_id:
        ids = _descendants(suggester.categories, filters.category_id)
        stmt = stmt.where(cat.in_(sorted(ids)))
    return stmt


def review_items(
    session: Session,
    workspace_id: uuid.UUID,
    filters: ReviewFilters,
    *,
    after: DateIdCursor | None = None,
    limit: int = 50,
    suggester: Suggester | None = None,
) -> tuple[list[ReviewItem], ReviewItem | None]:
    """Cash events newest first with category, suggestion (+ reason) and transfer status.

    Also returns the page's last item if more follow (see ``split_page``).
    """
    suggester = suggester or Suggester.load(session, workspace_id)
    stmt = _review_query(workspace_id, filters, suggester)
    if after is not None:
        stmt = stmt.where(
            or_(
                SourceEvent.booked_date < after.d,
                and_(SourceEvent.booked_date == after.d, SourceEvent.id < after.id),
            )
        )
    stmt = stmt.order_by(SourceEvent.booked_date.desc(), SourceEvent.id.desc()).limit(limit + 1)
    rows, last_row = split_page(session.execute(stmt).all(), limit)
    ids = [r[0].id for r in rows]
    feedback = latest_feedback(session, workspace_id, ids)
    transfers = _transfer_statuses(session, workspace_id, ids)
    items: list[ReviewItem] = []
    for event, label, subtype, entry_id, category_id, refusal_value in rows:
        payload = event.canonical_payload
        refusal = Refusal(refusal_value) if refusal_value is not None else None
        s = (
            suggester.suggest(payload.get("description"), subtype, _decimal(payload.get("amount")))
            if refusal in (None, Refusal.NOT_BOOKED, Refusal.SEVERAL_LEGS)
            else None
        )
        fb = feedback.get(event.id)
        if entry_id is None:
            status = ReviewStatus.UNBOOKED
        elif category_id is not None:
            manual = (
                fb is not None
                and fb.method == FeedbackMethod.MANUAL
                and fb.user_category == category_id
            )
            status = ReviewStatus.MANUAL if manual else ReviewStatus.CATEGORIZED
        elif refusal is not None:
            status = ReviewStatus.NOT_CATEGORIZABLE
        elif s is not None:
            status = ReviewStatus.SUGGESTED
        else:
            status = ReviewStatus.UNCATEGORIZED
        category = suggester.categories.get(category_id) if category_id else None
        items.append(
            ReviewItem(
                event=event,
                account_label=label,
                account_subtype=subtype,
                entry_id=entry_id,
                category_id=category_id,
                category_path=suggester.path(category_id),
                flow_group=category.flow_group if category else None,
                review_status=status,
                refusal=refusal,
                suggestion=s,
                suggestion_path=suggester.path(s.category_id) if s else None,
                feedback_method=fb.method if fb else None,
                transfer_status=transfers.get(event.id),
            )
        )
    return items, items[-1] if last_row is not None else None
