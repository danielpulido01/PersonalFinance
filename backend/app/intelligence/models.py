"""Categorization: owner-editable category rules and classification feedback.

``category_feedback`` records confirmed labels (owner corrections or accepted suggestions);
``category_rule`` holds the deterministic, versioned user rules (WI-09, migration 0006).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import (
    PRIVATE,
    TIMESTAMPTZ,
    Base,
    CreatedAtMixin,
    UUIDPrimaryKeyMixin,
    WorkspaceScopedMixin,
    ws_fk,
)


class CategoryFeedback(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, CreatedAtMixin, Base):
    __tablename__ = "category_feedback"
    __table_args__ = (
        ws_fk("event_id", "source_event"),
        ws_fk("proposed_category", "category"),
        ws_fk("user_category", "category"),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)", name="confidence_range"
        ),
        {"schema": PRIVATE},
    )

    event_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    proposed_category: Mapped[uuid.UUID | None] = mapped_column()
    user_category: Mapped[uuid.UUID | None] = mapped_column()
    method: Mapped[str] = mapped_column(String(32), nullable=False)
    model_version: Mapped[str | None] = mapped_column(String(64))
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    reviewed_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class CategoryRule(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, CreatedAtMixin, Base):
    """Deterministic user rule: keywords (+ optional account subtype/direction) -> category.

    Rules match normalized description tokens only (never raw IDs or card numbers). Lower
    ``priority`` runs first; ``version`` increases on every change and is quoted in reasons.
    """

    __tablename__ = "category_rule"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "name"),
        ws_fk("category_id", "category"),
        CheckConstraint("length(btrim(name)) > 0", name="name_not_blank"),
        CheckConstraint("priority >= 0 AND priority <= 100000", name="priority_range"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("match_mode IN ('any', 'all')", name="match_mode_valid"),
        CheckConstraint(
            "direction IS NULL OR direction IN ('inflow', 'outflow')", name="direction_valid"
        ),
        CheckConstraint("jsonb_typeof(keywords) = 'array'", name="keywords_array"),
        {"schema": PRIVATE},
    )

    name: Mapped[str] = mapped_column(Text, nullable=False)
    category_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    keywords: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    match_mode: Mapped[str] = mapped_column(String(8), nullable=False, server_default="any")
    account_subtype: Mapped[str | None] = mapped_column(String(32))
    direction: Mapped[str | None] = mapped_column(String(8))
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now()
    )
