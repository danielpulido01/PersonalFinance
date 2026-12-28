"""Category suggestions for imported rows.

They come from :mod:`.engine` (user rules by priority, then built-in keywords) and are computed
from the description tokens, account subtype and money direction only.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ingestion.models import StagedRow
from app.intelligence.categorization.categories import category_path, load_categories
from app.intelligence.categorization.engine import (
    Features,
    KeywordSpec,
    RuleSpec,
    Suggestion,
    SuggestionMethod,
    suggest,
)
from app.intelligence.categorization.seed import DEFAULT_KEYWORDS
from app.intelligence.models import CategoryRule
from app.ledger.models import Account, Category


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
