"""What a confirmed category books and records: the counter account and the owner's feedback.

Every confirmation writes ``category_feedback``. ``method = manual`` marks an owner override.
"""

from __future__ import annotations

import uuid
from enum import StrEnum

from sqlalchemy.orm import Session

from app.intelligence.categorization.common import _now
from app.intelligence.categorization.engine import SuggestionMethod
from app.intelligence.models import CategoryFeedback
from app.ledger.accounts import suspense_account, system_account
from app.ledger.enums import AccountSubtype, AccountType, FlowGroup
from app.ledger.models import Account, Category


class FeedbackMethod(StrEnum):
    MANUAL = "manual"
    RULE_ACCEPTED = "rule_accepted"
    KEYWORD_ACCEPTED = "keyword_accepted"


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
