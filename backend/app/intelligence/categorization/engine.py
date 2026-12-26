"""Deterministic suggestion engine (pure, no database).

Order: active user rules by ``(priority, name, id)``, first match wins; then the built-in
keyword map. A suggestion always carries a human-readable ``reason`` naming the rule (and its
version) or keyword that fired. Rules only *suggest*: applying a category is a separate,
confirmed step, and manual labels are never replaced by rules (see ``service``).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from app.intelligence.categorization.merchant import (
    contains_phrase,
    normalize_description,
    tokenize,
)

KEYWORDS_VERSION = "keywords-v1"
MAX_KEYWORDS = 20
MAX_KEYWORD_LENGTH = 80

Direction = Literal["inflow", "outflow"]
MatchMode = Literal["any", "all"]


class SuggestionMethod(StrEnum):
    RULE = "rule"
    KEYWORD = "keyword"


class RuleValidationError(ValueError):
    def __init__(self, code: str, message: str, field: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


@dataclass(frozen=True)
class Features:
    """What the engine may look at: description tokens, account subtype and direction."""

    tokens: tuple[str, ...]
    account_subtype: str | None
    direction: Direction | None

    @classmethod
    def of(
        cls, description: str | None, account_subtype: str | None, amount: Decimal | None
    ) -> Features:
        direction: Direction | None = None
        if amount is not None and amount != 0:
            direction = "inflow" if amount > 0 else "outflow"
        return cls(normalize_description(description).tokens, account_subtype, direction)


@dataclass(frozen=True)
class RuleSpec:
    id: uuid.UUID
    name: str
    category_id: uuid.UUID
    priority: int
    version: int
    keywords: tuple[str, ...]
    match_mode: MatchMode = "any"
    account_subtype: str | None = None
    direction: Direction | None = None


@dataclass(frozen=True)
class KeywordSpec:
    phrase: str
    category_id: uuid.UUID


@dataclass(frozen=True)
class Suggestion:
    category_id: uuid.UUID
    method: SuggestionMethod
    reason: str
    rule_id: uuid.UUID | None = None
    rule_version: int | None = None

    @property
    def model_version(self) -> str:
        """Compact provenance tag stored with feedback (``rule:<id>:v<n>`` / keywords-v1)."""
        if self.method is SuggestionMethod.RULE:
            return f"rule:{self.rule_id}:v{self.rule_version}"
        return KEYWORDS_VERSION


def validate_keywords(keywords: Sequence[str]) -> tuple[str, ...]:
    """Clean rule keywords; reject digits (IDs/card numbers) and empty phrases."""
    if not keywords:
        raise RuleValidationError("keywords_required", "Add at least one keyword.", "keywords")
    if len(keywords) > MAX_KEYWORDS:
        raise RuleValidationError("too_many_keywords", "Use at most 20 keywords.", "keywords")
    cleaned: list[str] = []
    for i, raw in enumerate(keywords):
        field = f"keywords.{i}"
        if len(raw) > MAX_KEYWORD_LENGTH:
            raise RuleValidationError("keyword_too_long", "Keywords are at most 80 chars.", field)
        if any(c.isdigit() for c in raw):
            raise RuleValidationError(
                "keyword_contains_digits",
                "Rules match words, never IDs, references or card numbers.",
                field,
            )
        tokens = tokenize(raw)
        if not tokens:
            raise RuleValidationError("keyword_blank", "A keyword needs letters.", field)
        phrase = " ".join(tokens)
        if phrase not in cleaned:
            cleaned.append(phrase)
    return tuple(cleaned)


def _rule_matches(rule: RuleSpec, features: Features) -> str | None:
    """The keyword that made ``rule`` match, or None."""
    if rule.account_subtype is not None and rule.account_subtype != features.account_subtype:
        return None
    if rule.direction is not None and rule.direction != features.direction:
        return None
    hits = [k for k in rule.keywords if contains_phrase(features.tokens, tuple(k.split()))]
    if not hits:
        return None
    if rule.match_mode == "all" and len(hits) != len(rule.keywords):
        return None
    return " + ".join(hits) if rule.match_mode == "all" else hits[0]


def _rule_reason(rule: RuleSpec, hit: str) -> str:
    parts = [f'Rule "{rule.name}" (v{rule.version}, priority {rule.priority}) matched "{hit}"']
    if rule.account_subtype:
        parts.append(f"on a {rule.account_subtype} account")
    if rule.direction:
        parts.append(f"for an {rule.direction}")
    return " ".join(parts)


def sort_rules(rules: Sequence[RuleSpec]) -> list[RuleSpec]:
    return sorted(rules, key=lambda r: (r.priority, r.name, str(r.id)))


def suggest(
    features: Features,
    rules: Sequence[RuleSpec],
    keywords: Sequence[KeywordSpec] = (),
) -> Suggestion | None:
    """First matching rule (by priority), else the first built-in keyword, else None."""
    for rule in sort_rules(rules):
        hit = _rule_matches(rule, features)
        if hit is not None:
            return Suggestion(
                category_id=rule.category_id,
                method=SuggestionMethod.RULE,
                reason=_rule_reason(rule, hit),
                rule_id=rule.id,
                rule_version=rule.version,
            )
    for kw in keywords:
        if contains_phrase(features.tokens, tuple(kw.phrase.split())):
            return Suggestion(
                category_id=kw.category_id,
                method=SuggestionMethod.KEYWORD,
                reason=f'Built-in keyword "{kw.phrase}" ({KEYWORDS_VERSION})',
            )
    return None
