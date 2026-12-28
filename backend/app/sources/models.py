"""Source tables: source files, import profiles, batches, staged rows and source events.

``ingestion`` writes them. They are in a package below ``ledger`` because the ledger,
categorization and portfolio read where their entries come from.

Raw content lives only in encrypted private storage referenced by opaque ``*_ref`` values;
original paths, credentials and full account numbers are never stored.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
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
    str_enum,
    ws_fk,
)
from app.sources.enums import ImportStage, ReconciliationStatus

_EMPTY_JSON = text("'{}'::jsonb")


class SourceFile(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """An uploaded/synced file. Same bytes in the same workspace are stored once."""

    __tablename__ = "source_file"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "content_sha256"),
        CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex"),
        CheckConstraint("byte_size > 0", name="byte_size_positive"),
        {"schema": PRIVATE},
    )

    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    encrypted_blob_ref: Mapped[str] = mapped_column(Text, nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    parser_version: Mapped[str | None] = mapped_column(String(32))
    imported_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )
    retention_until: Mapped[date | None] = mapped_column(Date)


class ImportProfile(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, CreatedAtMixin, Base):
    """Immutable, versioned column-mapping profile (locale, timezone, column map, sign rule,
    date format, debit/credit split, header skip in ``configuration``). Edit = new version."""

    __tablename__ = "import_profile"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("workspace_id", "name", "version"),
        CheckConstraint("version >= 1", name="version_positive"),
        {"schema": PRIVATE},
    )

    name: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    format: Mapped[str] = mapped_column(String(32), nullable=False)
    configuration: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )


class ImportBatch(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, CreatedAtMixin, Base):
    """One parse of one file with one profile/parser version (re-imports are no-ops)."""

    __tablename__ = "import_batch"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint(
            "workspace_id",
            "file_id",
            "profile_id",
            "parser_version",
            postgresql_nulls_not_distinct=True,
        ),
        ws_fk("file_id", "source_file"),
        ws_fk("account_id", "account"),
        ws_fk("profile_id", "import_profile"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        {"schema": PRIVATE},
    )

    file_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    account_id: Mapped[uuid.UUID | None] = mapped_column()
    profile_id: Mapped[uuid.UUID | None] = mapped_column()
    parser_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[ImportStage] = mapped_column(
        str_enum(ImportStage, "status"), nullable=False, server_default=ImportStage.UPLOADED
    )
    counters: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )
    reconciliation_status: Mapped[ReconciliationStatus] = mapped_column(
        str_enum(ReconciliationStatus, "reconciliation_status"),
        nullable=False,
        server_default=ReconciliationStatus.PENDING,
    )
    #: Optimistic-concurrency revision of the review state; bumped on every review transition.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")


class StagedRow(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, Base):
    """Parsed row awaiting review. Raw text only via an encrypted reference."""

    __tablename__ = "staged_row"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        UniqueConstraint("batch_id", "row_number"),
        ws_fk("batch_id", "import_batch"),
        CheckConstraint("row_number >= 1", name="row_number_positive"),
        Index("ix_staged_row_batch_status", "batch_id", "status"),
        {"schema": PRIVATE},
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_payload_ref: Mapped[str | None] = mapped_column(Text)
    normalized: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )
    fingerprint: Mapped[str | None] = mapped_column(String(64))
    external_id: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="pending")
    error_code: Mapped[str | None] = mapped_column(String(64))


class SourceEvent(UUIDPrimaryKeyMixin, WorkspaceScopedMixin, CreatedAtMixin, Base):
    """Canonical normalized event from a source (bank row, broker trade, dividend...).

    Identity: provider stable ID when present, else ``(row_fingerprint, occurrence)`` scoped to
    the account. A hash match is not proof of duplication; legitimate repeats get a higher
    ``occurrence``.
    """

    __tablename__ = "source_event"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id"),
        ws_fk("account_id", "account"),
        ws_fk("import_batch_id", "import_batch"),
        UniqueConstraint(
            "workspace_id",
            "account_id",
            "source_namespace",
            "external_id",
            name="uq_source_event_account_namespace_external_id",
        ),
        UniqueConstraint(
            "workspace_id",
            "account_id",
            "row_fingerprint",
            "occurrence",
            name="uq_source_event_account_fingerprint_occurrence",
        ),
        CheckConstraint("occurrence >= 1", name="occurrence_positive"),
        Index("ix_source_event_ws_account_booked", "workspace_id", "account_id", "booked_date"),
        {"schema": PRIVATE},
    )

    account_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column()
    source_namespace: Mapped[str] = mapped_column(String(64), nullable=False)
    external_id: Mapped[str | None] = mapped_column(Text)
    row_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    occurrence: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    booked_date: Mapped[date] = mapped_column(Date, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    canonical_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )
