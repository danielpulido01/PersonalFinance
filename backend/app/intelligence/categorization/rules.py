"""Owner rules: list, create, change and deactivate (every change is versioned)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.scoped import get_scoped
from app.intelligence.categorization.categories import (
    _active_category,
    _clean_name,
    ensure_categories,
)
from app.intelligence.categorization.common import _now
from app.intelligence.categorization.engine import validate_keywords
from app.intelligence.models import CategoryRule
from app.ledger.common import audit
from app.ledger.enums import AccountSubtype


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
    keywords = validate_keywords(data.keywords)
    if data.account_subtype is not None:
        try:
            AccountSubtype(data.account_subtype)
        except ValueError:
            raise AppError(
                "invalid_subtype",
                "Unknown account subtype.",
                status_code=422,
                field="account_subtype",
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


def get_rule(
    session: Session, workspace_id: uuid.UUID, rule_id: uuid.UUID, *, for_update: bool = False
) -> CategoryRule:
    return get_scoped(
        session,
        CategoryRule,
        rule_id,
        workspace_id,
        code="rule_not_found",
        message="The rule was not found.",
        for_update=for_update,
    )


def create_rule(session: Session, workspace_id: uuid.UUID, data: RuleInput) -> CategoryRule:
    ensure_categories(session, workspace_id)
    values = _validated(session, workspace_id, data)
    if _rule_name_taken(session, workspace_id, values["name"]):
        raise AppError("rule_exists", "A rule with this name already exists.", status_code=409)
    rule = CategoryRule(workspace_id=workspace_id, version=1, **values)
    session.add(rule)
    session.flush()
    session.refresh(rule)
    audit(session, workspace_id, "category_rule.created", "category_rule", rule.id, actor="owner")
    return rule


def _check_version(rule: CategoryRule, expected_version: int) -> None:
    if rule.version != expected_version:
        raise AppError(
            "revision_conflict",
            "The rule changed since it was loaded; reload it.",
            status_code=409,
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
    rule = get_rule(session, workspace_id, rule_id, for_update=True)
    _check_version(rule, expected_version)
    values = _validated(session, workspace_id, data)
    if _rule_name_taken(session, workspace_id, values["name"], exclude=rule.id):
        raise AppError("rule_exists", "A rule with this name already exists.", status_code=409)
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
