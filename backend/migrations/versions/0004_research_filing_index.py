"""Research: versioned filing chunks and filing revision provenance (WI-21).

* ``research.chunk.index_version`` records the extractor + chunker version (size/overlap) that
  produced a chunk, so a re-chunk with new settings is stored next to the old rows instead of
  overwriting them. The ordinal is unique per revision *and* version.
* ``research.chunk.section_title`` keeps the heading text as found in the document.
* ``research.filing_revision.source_url`` / ``content_type`` / ``byte_size`` record where and
  what was retrieved (``fetched_at`` is the retrieval time).

Public data only. This revision is self-contained: it must not import application code.

Revision ID: 0004_research_filing_index
Revises: 0003_research_watchlist
Create Date: 2026-12-25 23:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004_research_filing_index"
down_revision: str | Sequence[str] | None = "0003_research_watchlist"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "chunk",
        sa.Column("index_version", sa.String(length=32), nullable=False, server_default="v0"),
        schema="research",
    )
    op.alter_column("chunk", "index_version", server_default=None, schema="research")
    op.add_column("chunk", sa.Column("section_title", sa.Text(), nullable=True), schema="research")
    op.drop_constraint(
        "uq_chunk_filing_revision_id_ordinal", "chunk", type_="unique", schema="research"
    )
    op.create_unique_constraint(
        "uq_chunk_filing_revision_id_index_version_ordinal",
        "chunk",
        ["filing_revision_id", "index_version", "ordinal"],
        schema="research",
    )
    op.add_column(
        "filing_revision", sa.Column("source_url", sa.Text(), nullable=True), schema="research"
    )
    op.add_column(
        "filing_revision", sa.Column("content_type", sa.Text(), nullable=True), schema="research"
    )
    op.add_column(
        "filing_revision", sa.Column("byte_size", sa.Integer(), nullable=True), schema="research"
    )
    op.create_check_constraint(
        "ck_filing_revision_content_hash_hex",
        "filing_revision",
        "content_hash ~ '^[0-9a-f]{64}$'",
        schema="research",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_filing_revision_content_hash_hex", "filing_revision", type_="check", schema="research"
    )
    op.drop_column("filing_revision", "byte_size", schema="research")
    op.drop_column("filing_revision", "content_type", schema="research")
    op.drop_column("filing_revision", "source_url", schema="research")
    op.drop_constraint(
        "uq_chunk_filing_revision_id_index_version_ordinal",
        "chunk",
        type_="unique",
        schema="research",
    )
    # Older index versions may share ordinals; keep only one version per revision.
    op.execute(
        "DELETE FROM research.chunk c WHERE c.index_version <> ("
        " SELECT max(c2.index_version) FROM research.chunk c2"
        " WHERE c2.filing_revision_id = c.filing_revision_id)"
    )
    op.create_unique_constraint(
        "uq_chunk_filing_revision_id_ordinal",
        "chunk",
        ["filing_revision_id", "ordinal"],
        schema="research",
    )
    op.drop_column("chunk", "section_title", schema="research")
    op.drop_column("chunk", "index_version", schema="research")
