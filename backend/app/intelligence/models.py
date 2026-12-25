"""Classification feedback (owner corrections feed versioned rules/models)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Numeric, String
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
