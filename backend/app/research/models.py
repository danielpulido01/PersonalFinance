"""Public research tables (SEC EDGAR filings/facts/chunks, FRED macro series, research runs).

Research code must never import from or query private-schema modules; these tables hold only
public data (and redacted, public-only research runs).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    Computed,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import (
    RESEARCH,
    TIMESTAMPTZ,
    Base,
    CreatedAtMixin,
    UUIDPrimaryKeyMixin,
)

_EMPTY_JSON = text("'{}'::jsonb")

#: Full-text configuration used by ``research.chunk.search_vector`` (generated column).
SEARCH_CONFIG = "english"


class Issuer(Base):
    __tablename__ = "issuer"
    __table_args__ = (
        CheckConstraint("cik ~ '^[0-9]{10}$'", name="cik_format"),
        {"schema": RESEARCH},
    )

    cik: Mapped[str] = mapped_column(CHAR(10), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=_EMPTY_JSON
    )
    fetched_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )


class Filing(Base):
    __tablename__ = "filing"
    __table_args__ = (
        CheckConstraint("accession ~ '^[0-9]{10}-[0-9]{2}-[0-9]{6}$'", name="accession_format"),
        Index("ix_filing_cik_filed_date", "cik", "filed_date"),
        {"schema": RESEARCH},
    )

    accession: Mapped[str] = mapped_column(String(20), primary_key=True)
    cik: Mapped[str] = mapped_column(
        CHAR(10), ForeignKey(f"{RESEARCH}.issuer.cik", ondelete="RESTRICT"), nullable=False
    )
    form: Mapped[str] = mapped_column(String(32), nullable=False)
    report_period_end: Mapped[date | None] = mapped_column(Date)
    filed_date: Mapped[date] = mapped_column(Date, nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)
    primary_document: Mapped[str | None] = mapped_column(Text)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )
    #: Content seen last, whatever the index version. It may name an older revision again: one
    #: whose content came back keeps its original ``FilingRevision.fetched_at``.
    content_hash: Mapped[str | None] = mapped_column(String(64))


class FilingRevision(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "filing_revision"
    __table_args__ = (
        UniqueConstraint("accession", "content_hash"),
        CheckConstraint("content_hash ~ '^[0-9a-f]{64}$'", name="content_hash_hex"),
        {"schema": RESEARCH},
    )

    accession: Mapped[str] = mapped_column(
        String(20), ForeignKey(f"{RESEARCH}.filing.accession", ondelete="RESTRICT"), nullable=False
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )
    public_blob_ref: Mapped[str | None] = mapped_column(Text)
    #: Where the document was retrieved from (``fetched_at`` is the retrieval time).
    source_url: Mapped[str | None] = mapped_column(Text)
    content_type: Mapped[str | None] = mapped_column(Text)
    byte_size: Mapped[int | None] = mapped_column(Integer)


class Fact(UUIDPrimaryKeyMixin, Base):
    """XBRL fact (companyfacts). ``value`` is unbounded NUMERIC to keep reported precision."""

    __tablename__ = "fact"
    __table_args__ = (
        Index("ix_fact_cik_tag_end_filed", "cik", "tag", "end_date", "filed_date"),
        CheckConstraint("start_date IS NULL OR start_date <= end_date", name="period_order"),
        {"schema": RESEARCH},
    )

    accession: Mapped[str] = mapped_column(
        String(20), ForeignKey(f"{RESEARCH}.filing.accession", ondelete="RESTRICT"), nullable=False
    )
    cik: Mapped[str] = mapped_column(
        CHAR(10), ForeignKey(f"{RESEARCH}.issuer.cik", ondelete="RESTRICT"), nullable=False
    )
    taxonomy: Mapped[str] = mapped_column(String(32), nullable=False)
    tag: Mapped[str] = mapped_column(String(255), nullable=False)
    unit: Mapped[str] = mapped_column(String(64), nullable=False)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    fiscal_year: Mapped[int | None] = mapped_column(SmallInteger)
    fiscal_period: Mapped[str | None] = mapped_column(String(8))
    value: Mapped[Decimal] = mapped_column(Numeric(asdecimal=True), nullable=False)
    filed_date: Mapped[date] = mapped_column(Date, nullable=False)
    frame: Mapped[str | None] = mapped_column(String(32))
    source_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{RESEARCH}.filing_revision.id", ondelete="RESTRICT")
    )
    fact_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)


class Watchlist(Base):
    """Issuers the owner follows (public CIKs only). SEC sync is limited to these (no crawling)."""

    __tablename__ = "watchlist"
    __table_args__ = (
        CheckConstraint("cik ~ '^[0-9]{10}$'", name="cik_format"),
        {"schema": RESEARCH},
    )

    cik: Mapped[str] = mapped_column(CHAR(10), primary_key=True)
    ticker: Mapped[str | None] = mapped_column(String(16))
    label: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )


class SourceCache(Base):
    """HTTP response cache for public SEC sources, with provenance (hash, validators, times).

    ``fetched_at`` is when the body was last downloaded (HTTP 200); ``validated_at`` is when the
    source last confirmed it (200 or 304). Public data only.
    """

    __tablename__ = "source_cache"
    __table_args__ = (
        CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="content_sha256_hex"),
        CheckConstraint("validated_at >= fetched_at", name="validated_after_fetched"),
        {"schema": RESEARCH},
    )

    url: Mapped[str] = mapped_column(Text, primary_key=True)
    etag: Mapped[str | None] = mapped_column(Text)
    last_modified: Mapped[str | None] = mapped_column(Text)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    content_type: Mapped[str | None] = mapped_column(Text)
    body: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)
    validated_at: Mapped[datetime] = mapped_column(TIMESTAMPTZ, nullable=False)


class Chunk(UUIDPrimaryKeyMixin, Base):
    """Retrieval unit of a filing revision; ``search_vector`` is generated from ``text``."""

    __tablename__ = "chunk"
    __table_args__ = (
        UniqueConstraint("filing_revision_id", "index_version", "ordinal"),
        CheckConstraint("ordinal >= 0", name="ordinal_nonnegative"),
        CheckConstraint("start_offset >= 0 AND end_offset >= start_offset", name="offsets_order"),
        Index("ix_chunk_search_vector", "search_vector", postgresql_using="gin"),
        {"schema": RESEARCH},
    )

    filing_revision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{RESEARCH}.filing_revision.id", ondelete="RESTRICT"), nullable=False
    )
    #: Extractor + chunker version (size/overlap) that produced this chunk.
    index_version: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Canonical section key (e.g. ``Item 1A``, ``Part II Item 1A``); ``None`` = front matter.
    section: Mapped[str | None] = mapped_column(Text)
    #: Heading text as found in the document.
    section_title: Mapped[str | None] = mapped_column(Text)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    text_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    start_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    end_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(f"to_tsvector('{SEARCH_CONFIG}'::regconfig, text)", persisted=True),
    )
    # TODO(WI-21): optional pgvector embedding + embedding_model_version (needs the extension).


class MacroSeries(Base):
    __tablename__ = "macro_series"
    __table_args__ = ({"schema": RESEARCH},)

    series_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    units: Mapped[str | None] = mapped_column(Text)
    frequency: Mapped[str | None] = mapped_column(String(32))
    notes: Mapped[str | None] = mapped_column(Text)
    source_uri: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime | None] = mapped_column(TIMESTAMPTZ)


class MacroObservation(Base):
    """ALFRED-style vintage observation. ``value`` NULL means missing (never zero)."""

    __tablename__ = "macro_observation"
    __table_args__ = (
        PrimaryKeyConstraint(
            "series_id", "observation_date", "realtime_start", "realtime_end", "revision"
        ),
        CheckConstraint("realtime_end >= realtime_start", name="realtime_order"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        {"schema": RESEARCH},
    )

    series_id: Mapped[str] = mapped_column(
        String(64), ForeignKey(f"{RESEARCH}.macro_series.series_id", ondelete="RESTRICT")
    )
    observation_date: Mapped[date] = mapped_column(Date)
    realtime_start: Mapped[date] = mapped_column(Date)
    realtime_end: Mapped[date] = mapped_column(Date)
    value: Mapped[Decimal | None] = mapped_column(Numeric(asdecimal=True))
    retrieved_at: Mapped[datetime] = mapped_column(
        TIMESTAMPTZ, nullable=False, server_default=text("now()")
    )
    revision: Mapped[int] = mapped_column(Integer, server_default="1")


class ResearchRun(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """Public-only research run. Private question history is disabled initially."""

    __tablename__ = "research_run"
    __table_args__ = (
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="latency_nonnegative"),
        {"schema": RESEARCH},
    )

    question_redacted: Mapped[str] = mapped_column(Text, nullable=False)
    model_id: Mapped[str | None] = mapped_column(String(128))
    retrieval_version: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_version: Mapped[str | None] = mapped_column(String(32))
    as_of_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    output: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    token_counts: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )


class Citation(UUIDPrimaryKeyMixin, Base):
    """Evidence for one claim of a run; must reference at least one public source."""

    __tablename__ = "citation"
    __table_args__ = (
        ForeignKeyConstraint(
            ["series_id"], [f"{RESEARCH}.macro_series.series_id"], ondelete="RESTRICT"
        ),
        CheckConstraint(
            "filing_revision_id IS NOT NULL OR chunk_id IS NOT NULL OR fact_id IS NOT NULL"
            " OR series_id IS NOT NULL",
            name="has_source",
        ),
        CheckConstraint(
            "span_start IS NULL OR (span_start >= 0 AND span_end >= span_start)",
            name="span_order",
        ),
        Index("ix_citation_run_id", "run_id"),
        {"schema": RESEARCH},
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey(f"{RESEARCH}.research_run.id", ondelete="CASCADE"), nullable=False
    )
    claim_id: Mapped[str] = mapped_column(String(64), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    filing_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{RESEARCH}.filing_revision.id", ondelete="RESTRICT")
    )
    chunk_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{RESEARCH}.chunk.id", ondelete="RESTRICT")
    )
    fact_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(f"{RESEARCH}.fact.id", ondelete="RESTRICT")
    )
    series_id: Mapped[str | None] = mapped_column(String(64))
    observation_date: Mapped[date | None] = mapped_column(Date)
    source_url: Mapped[str | None] = mapped_column(Text)
    quoted_span: Mapped[str | None] = mapped_column(Text)
    span_start: Mapped[int | None] = mapped_column(Integer)
    span_end: Mapped[int | None] = mapped_column(Integer)
    retrieval_date: Mapped[date] = mapped_column(Date, nullable=False)
