"""Categorization persistence: categories, rules, suggestions, review and feedback (WI-09).

All functions run in the caller's transaction and scope every query to ``workspace_id``.

* **Suggestions** come from :mod:`.engine` (user rules by priority, then built-in keywords) and
  are computed from the description tokens, account subtype and money direction only.
* **Confirmation** (import approval with a chosen category, or the review endpoints) books the
  counter leg on the category's ledger account (income/expense by flow group) with
  ``posting.category_id`` set. Posted entries are immutable, so re-categorizing a posted event
  is a correction (reversal + replacement) through the WI-07 posting service.
* **Feedback**: every confirmation writes ``category_feedback``. ``method = manual`` marks an
  owner override; rules never replace a category that is already set, and bulk application
  skips events whose latest feedback is manual.
* **Transfers**: transfer status (``transfer_match``) is reported separately from category;
  transfer/investment/other categories keep the review (suspense) leg and only tag it.
* **Not categorizable**: only bank/card rows (``cash_transaction``) are. Broker events are
  already booked by kind (trade, dividend, tax, fee...) or are contributions/withdrawals, and
  both legs of a confirmed transfer must stay on transfer clearing. Moving any of those legs
  would corrupt holdings, returns or the clearing balance, so they are refused, get no
  suggestion and are left out of the "uncategorized" filter and of bulk application.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, exists, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, aliased

from app.core.errors import AppError
from app.core.models import Workspace
from app.core.pagination import DateIdCursor, split_page
from app.ingestion.models import ImportBatch, SourceEvent, SourceFile, StagedRow
from app.intelligence.categorization.engine import (
    Features,
    KeywordSpec,
    RuleSpec,
    RuleValidationError,
    Suggestion,
    SuggestionMethod,
    suggest,
    validate_keywords,
)
from app.intelligence.categorization.seed import DEFAULT_KEYWORDS, category_paths
from app.intelligence.models import CategoryFeedback, CategoryRule
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import (
    AccountSubtype,
    AccountType,
    EntryStatus,
    FlowGroup,
    TransferMatchStatus,
)
from app.ledger.models import Account, Category, EntrySource, JournalEntry, Posting, TransferMatch
from app.ledger.service import audit, correct_entry, suspense_account, system_account

MAX_BULK_APPLY = 500
RECATEGORIZE_REASON = "recategorized"
#: Source event types that can be categorized. ``broker_cash`` is left out on purpose for every
#: kind: the importer already books income, tax, interest and fees on their own accounts, and
#: deposits/withdrawals are external portfolio flows, not income or spending.
CATEGORIZABLE_EVENT_TYPES = ("cash_transaction",)
#: Account types a categorized leg may leave (besides review suspense). Any other balance-sheet
#: account (securities, transfer clearing, a bank account) holds a real balance.
MOVABLE_TYPES = (AccountType.INCOME, AccountType.EXPENSE)


class FeedbackMethod(StrEnum):
    MANUAL = "manual"
    RULE_ACCEPTED = "rule_accepted"
    KEYWORD_ACCEPTED = "keyword_accepted"


class ReviewStatus(StrEnum):
    MANUAL = "manual"  # owner override; rules never change it
    CATEGORIZED = "categorized"  # confirmed (accepted suggestion or earlier choice)
    SUGGESTED = "suggested"  # uncategorized with a rule/keyword suggestion
    UNCATEGORIZED = "uncategorized"  # nothing matched: needs a reviewer
    UNBOOKED = "unbooked"  # no active journal entry (e.g. voided)


#: Ledger account that receives the counter leg of a categorized cash event, by flow group.
#: Groups not listed (transfer, investment, other) stay on the review/suspense account.
CATEGORY_ACCOUNTS: dict[str, tuple[AccountType, AccountSubtype, str]] = {
    FlowGroup.INCOME: (AccountType.INCOME, AccountSubtype.OTHER, "Category income"),
    FlowGroup.INVESTMENT_INCOME: (
        AccountType.INCOME,
        AccountSubtype.INVESTMENT_INCOME,
        "Category investment income",
    ),
    FlowGroup.CONSUMPTION: (
        AccountType.EXPENSE,
        AccountSubtype.CONSUMPTION,
        "Category consumption",
    ),
    FlowGroup.FEE: (AccountType.EXPENSE, AccountSubtype.FEES, "Category fees"),
    FlowGroup.TAX: (AccountType.EXPENSE, AccountSubtype.TAXES, "Category taxes"),
}


class NotCategorizableError(AppError):
    """The event's current entry must not be categorized (bulk application skips it)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message, status_code=409)


def _err(code: str, message: str, *, status: int = 422, field: str | None = None) -> AppError:
    return AppError(code, message, status_code=status, field=field)


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- categories


def ensure_categories(session: Session, workspace_id: uuid.UUID) -> None:
    """Seed the default tree once per workspace (race-safe: locks the workspace row)."""
    has_any = session.scalar(
        select(Category.id).where(Category.workspace_id == workspace_id).limit(1)
    )
    if has_any is not None:
        return
    session.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
    if session.scalar(select(Category.id).where(Category.workspace_id == workspace_id).limit(1)):
        return
    roots: dict[str, uuid.UUID] = {}
    for name, group, parent in category_paths():
        category = Category(
            id=uuid.uuid4(),
            workspace_id=workspace_id,
            parent_id=roots[parent] if parent else None,
            name=name,
            flow_group=group,
            active=True,
        )
        session.add(category)
        if parent is None:
            roots[name] = category.id
    session.flush()


def load_categories(session: Session, workspace_id: uuid.UUID) -> list[Category]:
    ensure_categories(session, workspace_id)
    return list(
        session.scalars(
            select(Category)
            .where(Category.workspace_id == workspace_id)
            .order_by(Category.parent_id.is_not(None), Category.name)
        )
    )


def category_path(category: Category, by_id: dict[uuid.UUID, Category]) -> str:
    names = [category.name]
    seen = {category.id}
    parent = by_id.get(category.parent_id) if category.parent_id else None
    while parent is not None and parent.id not in seen:
        names.append(parent.name)
        seen.add(parent.id)
        parent = by_id.get(parent.parent_id) if parent.parent_id else None
    return " / ".join(reversed(names))


def _get_category(session: Session, workspace_id: uuid.UUID, category_id: uuid.UUID) -> Category:
    category = session.get(Category, category_id)
    if category is None or category.workspace_id != workspace_id:
        raise _err("category_not_found", "The category was not found.", status=404)
    return category


def _active_category(
    session: Session, workspace_id: uuid.UUID, category_id: uuid.UUID, field: str
) -> Category:
    category = session.get(Category, category_id)
    if category is None or category.workspace_id != workspace_id:
        raise _err("unknown_category", "The category does not exist.", field=field)
    if not category.active:
        raise _err("inactive_category", "The category is inactive.", field=field)
    return category


def _clean_name(name: str) -> str:
    cleaned = " ".join(name.split())
    if not cleaned:
        raise _err("blank_name", "The name must not be blank.", field="name")
    return cleaned


def create_category(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    name: str,
    parent_id: uuid.UUID | None,
    flow_group: FlowGroup | None,
) -> Category:
    ensure_categories(session, workspace_id)
    parent = _active_category(session, workspace_id, parent_id, "parent_id") if parent_id else None
    group = flow_group or (FlowGroup(parent.flow_group) if parent else None)
    if group is None:
        raise _err("flow_group_required", "A root category needs a flow group.", field="flow_group")
    cleaned = _clean_name(name)
    clash = session.scalar(
        select(Category.id).where(
            Category.workspace_id == workspace_id,
            Category.name == cleaned,
            Category.parent_id.is_(None) if parent is None else Category.parent_id == parent.id,
        )
    )
    if clash is not None:
        raise _err("category_exists", "A category with this name already exists.", status=409)
    category = Category(
        workspace_id=workspace_id,
        parent_id=parent.id if parent else None,
        name=cleaned,
        flow_group=group,
        active=True,
    )
    session.add(category)
    session.flush()
    audit(session, workspace_id, "category.created", "category", category.id, actor="owner")
    return category


def update_category(
    session: Session,
    workspace_id: uuid.UUID,
    category_id: uuid.UUID,
    *,
    name: str | None = None,
    active: bool | None = None,
) -> Category:
    category = _get_category(session, workspace_id, category_id)
    if name is not None:
        cleaned = _clean_name(name)
        clash = session.scalar(
            select(Category.id).where(
                Category.workspace_id == workspace_id,
                Category.name == cleaned,
                Category.id != category.id,
                Category.parent_id.is_(None)
                if category.parent_id is None
                else Category.parent_id == category.parent_id,
            )
        )
        if clash is not None:
            raise _err("category_exists", "A category with this name already exists.", status=409)
        category.name = cleaned
    if active is not None:
        category.active = active
    session.flush()
    audit(session, workspace_id, "category.updated", "category", category.id, actor="owner")
    return category


# --------------------------------------------------------------------------- rules


@dataclass(frozen=True)
class RuleInput:
    name: str
    category_id: uuid.UUID
    keywords: Sequence[str]
    priority: int = 100
    match_mode: str = "any"
    account_subtype: str | None = None
    direction: str | None = None
    active: bool = True


def _validated(session: Session, workspace_id: uuid.UUID, data: RuleInput) -> dict[str, Any]:
    try:
        keywords = validate_keywords(data.keywords)
    except RuleValidationError as exc:
        raise _err(exc.code, exc.message, field=exc.field) from None
    if data.account_subtype is not None:
        try:
            AccountSubtype(data.account_subtype)
        except ValueError:
            raise _err(
                "invalid_subtype", "Unknown account subtype.", field="account_subtype"
            ) from None
    _active_category(session, workspace_id, data.category_id, "category_id")
    return {
        "name": _clean_name(data.name),
        "category_id": data.category_id,
        "keywords": list(keywords),
        "priority": data.priority,
        "match_mode": data.match_mode,
        "account_subtype": data.account_subtype,
        "direction": data.direction,
        "active": data.active,
    }


def _rule_name_taken(
    session: Session, workspace_id: uuid.UUID, name: str, exclude: uuid.UUID | None = None
) -> bool:
    stmt = select(CategoryRule.id).where(
        CategoryRule.workspace_id == workspace_id, CategoryRule.name == name
    )
    if exclude is not None:
        stmt = stmt.where(CategoryRule.id != exclude)
    return session.scalar(stmt) is not None


def list_rules(session: Session, workspace_id: uuid.UUID) -> list[CategoryRule]:
    return list(
        session.scalars(
            select(CategoryRule)
            .where(CategoryRule.workspace_id == workspace_id)
            .order_by(CategoryRule.priority, CategoryRule.name, CategoryRule.id)
        )
    )


def get_rule(session: Session, workspace_id: uuid.UUID, rule_id: uuid.UUID) -> CategoryRule:
    rule = session.get(CategoryRule, rule_id)
    if rule is None or rule.workspace_id != workspace_id:
        raise _err("rule_not_found", "The rule was not found.", status=404)
    return rule


def create_rule(session: Session, workspace_id: uuid.UUID, data: RuleInput) -> CategoryRule:
    ensure_categories(session, workspace_id)
    values = _validated(session, workspace_id, data)
    if _rule_name_taken(session, workspace_id, values["name"]):
        raise _err("rule_exists", "A rule with this name already exists.", status=409)
    rule = CategoryRule(workspace_id=workspace_id, version=1, **values)
    session.add(rule)
    session.flush()
    session.refresh(rule)
    audit(session, workspace_id, "category_rule.created", "category_rule", rule.id, actor="owner")
    return rule


def _check_version(rule: CategoryRule, expected_version: int) -> None:
    if rule.version != expected_version:
        raise _err(
            "revision_conflict",
            "The rule changed since it was loaded; reload it.",
            status=409,
            field="version",
        )


def update_rule(
    session: Session,
    workspace_id: uuid.UUID,
    rule_id: uuid.UUID,
    data: RuleInput,
    *,
    expected_version: int,
) -> CategoryRule:
    """Replace a rule's definition (optimistic on ``version``); the version is bumped."""
    rule = session.scalars(
        select(CategoryRule)
        .where(CategoryRule.workspace_id == workspace_id, CategoryRule.id == rule_id)
        .with_for_update()
    ).one_or_none()
    if rule is None:
        raise _err("rule_not_found", "The rule was not found.", status=404)
    _check_version(rule, expected_version)
    values = _validated(session, workspace_id, data)
    if _rule_name_taken(session, workspace_id, values["name"], exclude=rule.id):
        raise _err("rule_exists", "A rule with this name already exists.", status=409)
    for key, value in values.items():
        setattr(rule, key, value)
    rule.version += 1
    rule.updated_at = _now()
    session.flush()
    audit(session, workspace_id, "category_rule.updated", "category_rule", rule.id, actor="owner")
    return rule


def deactivate_rule(
    session: Session, workspace_id: uuid.UUID, rule_id: uuid.UUID, *, expected_version: int
) -> CategoryRule:
    rule = get_rule(session, workspace_id, rule_id)
    _check_version(rule, expected_version)
    if rule.active:
        rule.active = False
        rule.version += 1
        rule.updated_at = _now()
        session.flush()
        audit(
            session,
            workspace_id,
            "category_rule.deactivated",
            "category_rule",
            rule.id,
            actor="owner",
        )
    return rule


# --------------------------------------------------------------------------- suggestions


@dataclass
class Suggester:
    """Rules + keyword map + categories of one workspace, loaded once per request."""

    categories: dict[uuid.UUID, Category]
    rules: list[RuleSpec]
    keywords: list[KeywordSpec]
    _paths: dict[uuid.UUID, str] = field(default_factory=dict)

    @classmethod
    def load(cls, session: Session, workspace_id: uuid.UUID) -> Suggester:
        categories = {c.id: c for c in load_categories(session, workspace_id)}
        active = {cid for cid, c in categories.items() if c.active}
        rules = [
            RuleSpec(
                id=r.id,
                name=r.name,
                category_id=r.category_id,
                priority=r.priority,
                version=r.version,
                keywords=tuple(r.keywords),
                match_mode="all" if r.match_mode == "all" else "any",
                account_subtype=r.account_subtype,
                direction="inflow"
                if r.direction == "inflow"
                else "outflow"
                if r.direction == "outflow"
                else None,
            )
            for r in session.scalars(
                select(CategoryRule).where(
                    CategoryRule.workspace_id == workspace_id, CategoryRule.active.is_(True)
                )
            )
            if r.category_id in active
        ]
        by_path: dict[str, uuid.UUID] = {}
        for cid in active:
            by_path[category_path(categories[cid], categories).replace(" / ", "/")] = cid
        keywords = [
            KeywordSpec(phrase, by_path[path])
            for phrase, path in DEFAULT_KEYWORDS
            if path in by_path
        ]
        return cls(categories=categories, rules=rules, keywords=keywords)

    def path(self, category_id: uuid.UUID | None) -> str | None:
        if category_id is None or category_id not in self.categories:
            return None
        if category_id not in self._paths:
            self._paths[category_id] = category_path(self.categories[category_id], self.categories)
        return self._paths[category_id]

    def suggest(
        self, description: str | None, account_subtype: str | None, amount: Decimal | None
    ) -> Suggestion | None:
        return suggest(Features.of(description, account_subtype, amount), self.rules, self.keywords)


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def suggestion_json(s: Suggestion | None, suggester: Suggester) -> dict[str, Any] | None:
    if s is None:
        return None
    return {
        "category_id": str(s.category_id),
        "category_path": suggester.path(s.category_id),
        "method": s.method.value,
        "reason": s.reason,
        "rule_id": str(s.rule_id) if s.rule_id else None,
        "rule_version": s.rule_version,
    }


def annotate_staged_rows(
    session: Session, workspace_id: uuid.UUID, account: Account, rows: Iterable[StagedRow]
) -> None:
    """Store the current suggestion (+ reason) on each parsed row (``category_suggestion``)."""
    suggester = Suggester.load(session, workspace_id)
    for row in rows:
        n = row.normalized
        if "amount" not in n:  # invalid rows carry only errors
            continue
        s = suggester.suggest(n.get("description"), account.subtype, _decimal(n.get("amount")))
        row.normalized = {**n, "category_suggestion": suggestion_json(s, suggester)}


def stored_suggestion(row: StagedRow) -> tuple[uuid.UUID, str, str | None] | None:
    """``(category_id, method, model_version)`` stored on a staged row at parse time."""
    s = row.normalized.get("category_suggestion")
    if not isinstance(s, dict) or not s.get("category_id"):
        return None
    method = str(s.get("method"))
    version = (
        f"rule:{s.get('rule_id')}:v{s.get('rule_version')}"
        if method == SuggestionMethod.RULE
        else "keywords-v1"
    )
    return uuid.UUID(s["category_id"]), method, version


# --------------------------------------------------------------------------- ledger mapping


def counter_account_for(
    session: Session, workspace_id: uuid.UUID, category: Category | None, currency: str
) -> Account:
    """Ledger account for the counter leg: the category's income/expense account, else suspense."""
    target = CATEGORY_ACCOUNTS.get(category.flow_group) if category is not None else None
    if target is None:
        # TODO(WI-08): confirmed transfers re-point this leg to the counterpart account.
        return suspense_account(session, workspace_id, currency)
    type_, subtype, label = target
    return system_account(
        session, workspace_id, type=type_, subtype=subtype, label=label, currency=None
    )


def feedback_method(chosen: uuid.UUID, suggested: uuid.UUID | None, method: str | None) -> str:
    if suggested is not None and chosen == suggested:
        return (
            FeedbackMethod.RULE_ACCEPTED
            if method == SuggestionMethod.RULE
            else FeedbackMethod.KEYWORD_ACCEPTED
        )
    return FeedbackMethod.MANUAL


def record_feedback(
    session: Session,
    workspace_id: uuid.UUID,
    *,
    event_id: uuid.UUID,
    chosen: uuid.UUID,
    suggested: uuid.UUID | None,
    suggestion_method: str | None,
    model_version: str | None,
) -> CategoryFeedback:
    method = feedback_method(chosen, suggested, suggestion_method)
    feedback = CategoryFeedback(
        workspace_id=workspace_id,
        event_id=event_id,
        proposed_category=suggested,
        user_category=chosen,
        method=method,
        model_version=model_version if suggested is not None else None,
        confidence=None,  # deterministic rules have no calibrated confidence
        reviewed_at=_now(),
    )
    session.add(feedback)
    session.flush()
    return feedback


# --------------------------------------------------------------------------- review listing


@dataclass(frozen=True)
class ReviewFilters:
    start_date: date | None = None
    end_date: date | None = None
    account_id: uuid.UUID | None = None
    category_id: uuid.UUID | None = None
    uncategorized: bool = False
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


def _categorizable_expr(workspace_id: uuid.UUID) -> ColumnElement[bool]:
    """SQL form of the :func:`_check_categorizable` rules. Entries with several counter legs stay
    in: they still need a reviewer, although not through this module."""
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
    return and_(
        SourceEvent.event_type.in_(CATEGORIZABLE_EVENT_TYPES),
        movable_leg,
        ~_in_confirmed_transfer(workspace_id, SourceEvent.id).correlate(SourceEvent),
    )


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
) -> Select[SourceEvent, str, str, uuid.UUID, Any, bool]:
    cat = _counter_category_expr()
    categorizable = _categorizable_expr(workspace_id)
    stmt = (
        select(
            SourceEvent,
            Account.label,
            Account.subtype,
            EntrySource.entry_id,
            cat.label("category_id"),
            categorizable.label("categorizable"),
        )
        .join(
            Account,
            and_(Account.id == SourceEvent.account_id, Account.workspace_id == workspace_id),
        )
        .outerjoin(
            EntrySource,
            and_(
                EntrySource.source_event_id == SourceEvent.id,
                EntrySource.workspace_id == workspace_id,
                EntrySource.active.is_(True),
                EntrySource.role != "split",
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
        stmt = stmt.where(EntrySource.entry_id.is_not(None), cat.is_(None), categorizable)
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
    for event, label, subtype, entry_id, category_id, categorizable in rows:
        payload = event.canonical_payload
        s = (
            suggester.suggest(payload.get("description"), subtype, _decimal(payload.get("amount")))
            if categorizable or entry_id is None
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
                suggestion=s,
                suggestion_path=suggester.path(s.category_id) if s else None,
                feedback_method=fb.method if fb else None,
                transfer_status=transfers.get(event.id),
            )
        )
    return items, items[-1] if last_row is not None else None


# --------------------------------------------------------------------------- categorize


@dataclass(frozen=True)
class CategorizeResult:
    event_id: uuid.UUID
    entry_id: uuid.UUID
    previous_entry_id: uuid.UUID
    category_id: uuid.UUID
    method: str
    changed: bool


def _load_event(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> SourceEvent:
    event = session.get(SourceEvent, event_id)
    if event is None or event.workspace_id != workspace_id:
        raise _err("event_not_found", "The transaction was not found.", status=404)
    return event


def _active_link(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> EntrySource:
    link = session.scalars(
        select(EntrySource)
        .where(
            EntrySource.workspace_id == workspace_id,
            EntrySource.source_event_id == event_id,
            EntrySource.active.is_(True),
            EntrySource.role != "split",
        )
        .with_for_update()
    ).one_or_none()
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


# --------------------------------------------------------------------------- lineage


@dataclass(frozen=True)
class LineageEntry:
    entry: JournalEntry
    active: bool


@dataclass(frozen=True)
class Lineage:
    event: SourceEvent
    account: Account
    batch: ImportBatch | None
    source_file: SourceFile | None
    staged_row: StagedRow | None
    entries: list[LineageEntry]
    feedback: list[CategoryFeedback]


def lineage(session: Session, workspace_id: uuid.UUID, event_id: uuid.UUID) -> Lineage:
    """Where a transaction came from: import batch, staged row, entries and feedback history."""
    event = _load_event(session, workspace_id, event_id)
    account = session.get(Account, event.account_id)
    assert account is not None  # noqa: S101 - FK
    batch = session.get(ImportBatch, event.import_batch_id) if event.import_batch_id else None
    source_file = session.get(SourceFile, batch.file_id) if batch else None
    staged = None
    staged_id = event.canonical_payload.get("staged_row_id")
    if staged_id:
        try:
            staged = session.get(StagedRow, uuid.UUID(str(staged_id)))
        except ValueError:
            staged = None
        if staged is not None and staged.workspace_id != workspace_id:
            staged = None
    links = list(
        session.execute(
            select(JournalEntry, EntrySource.active)
            .join(
                EntrySource,
                and_(
                    EntrySource.entry_id == JournalEntry.id,
                    EntrySource.workspace_id == workspace_id,
                ),
            )
            .where(EntrySource.source_event_id == event.id)
            .order_by(JournalEntry.created_at, JournalEntry.id)
        )
    )
    original_ids = [e.id for e, _ in links]
    reversals = (
        list(
            session.scalars(
                select(JournalEntry).where(
                    JournalEntry.workspace_id == workspace_id,
                    JournalEntry.reversal_of.in_(original_ids),
                )
            )
        )
        if original_ids
        else []
    )
    entries = [LineageEntry(e, bool(active)) for e, active in links]
    entries += [LineageEntry(r, False) for r in reversals]
    entries.sort(key=lambda le: (le.entry.created_at, le.entry.posted_at or le.entry.created_at))
    feedback = list(
        session.scalars(
            select(CategoryFeedback)
            .where(
                CategoryFeedback.workspace_id == workspace_id,
                CategoryFeedback.event_id == event.id,
            )
            .order_by(CategoryFeedback.reviewed_at, CategoryFeedback.created_at)
        )
    )
    return Lineage(event, account, batch, source_file, staged, entries, feedback)


__all__ = [
    "CATEGORY_ACCOUNTS",
    "FeedbackMethod",
    "ReviewStatus",
    "Suggester",
    "annotate_staged_rows",
    "apply_suggestions",
    "categorize_event",
    "counter_account_for",
    "create_category",
    "create_rule",
    "deactivate_rule",
    "ensure_categories",
    "lineage",
    "list_rules",
    "record_feedback",
    "review_items",
    "update_category",
    "update_rule",
]
