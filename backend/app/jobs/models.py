"""``ops.job``: sanitized queue metadata. Never store secrets, raw rows or descriptions here."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import (
    OPS,
    PRIVATE,
    TIMESTAMPTZ,
    Base,
    CreatedAtMixin,
    UUIDPrimaryKeyMixin,
    str_enum,
)
from app.jobs.enums import JobState


class Job(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "job"
    __table_args__ = (
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("max_attempts >= 1", name="max_attempts_positive"),
        Index("ix_job_state_next_run_at", "state", "next_run_at"),
        {"schema": OPS},
    )

    # Claim/lease/heartbeat/retry logic lives in app.jobs.queue. ``attempts`` doubles as the
    # lease fencing token: a worker may only finish the attempt it claimed.
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{PRIVATE}.workspace.id", ondelete="SET NULL")
    )
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    state: Mapped[JobState] = mapped_column(
        str_enum(JobState, "state"), nullable=False, server_default=JobState.QUEUED
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="5")
    next_run_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=func.now()
    )
    lease_until: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    heartbeat_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    error_code: Mapped[str | None] = mapped_column(String(64))
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
