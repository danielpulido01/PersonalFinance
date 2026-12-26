"""API schemas shared by the import review and transaction review endpoints."""

from __future__ import annotations

import uuid
from typing import Any

from pydantic import BaseModel, Field

from app.intelligence.categorization.engine import Suggestion


class CategorySuggestionRead(BaseModel):
    """A deterministic suggestion and the reason it was made (rule + version, or keyword)."""

    category_id: uuid.UUID
    category_path: str | None
    method: str = Field(description="`rule` (user rule) or `keyword` (built-in keyword map).")
    reason: str
    rule_id: uuid.UUID | None = None
    rule_version: int | None = None

    @classmethod
    def from_json(cls, value: Any) -> CategorySuggestionRead | None:
        if not isinstance(value, dict) or not value.get("category_id"):
            return None
        return cls.model_validate(value)

    @classmethod
    def of(cls, s: Suggestion | None, path: str | None) -> CategorySuggestionRead | None:
        if s is None:
            return None
        return cls(
            category_id=s.category_id,
            category_path=path,
            method=s.method.value,
            reason=s.reason,
            rule_id=s.rule_id,
            rule_version=s.rule_version,
        )
