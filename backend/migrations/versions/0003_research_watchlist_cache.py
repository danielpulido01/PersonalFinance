"""Research: SEC watchlist and public source response cache (WI-19).

``research.watchlist`` limits SEC syncing to the issuers the owner follows (no market crawl);
``research.source_cache`` keeps fetched SEC JSON with provenance (SHA-256, ETag/Last-Modified,
fetch and validation times) for conditional requests. Public data only. This revision is
self-contained: it must not import application code.

Revision ID: 0003_research_watchlist
Revises: 0002
Create Date: 2026-12-25 22:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_research_watchlist"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "watchlist",
        sa.Column("cik", sa.CHAR(length=10), nullable=False),
        sa.Column("ticker", sa.String(length=16), nullable=True),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column(
            "added_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("cik ~ '^[0-9]{10}$'", name="ck_watchlist_cik_format"),
        sa.PrimaryKeyConstraint("cik", name="pk_watchlist"),
        schema="research",
    )
    op.create_table(
        "source_cache",
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("etag", sa.Text(), nullable=True),
        sa.Column("last_modified", sa.Text(), nullable=True),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=True),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("validated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "content_sha256 ~ '^[0-9a-f]{64}$'", name="ck_source_cache_content_sha256_hex"
        ),
        sa.CheckConstraint(
            "validated_at >= fetched_at", name="ck_source_cache_validated_after_fetched"
        ),
        sa.PrimaryKeyConstraint("url", name="pk_source_cache"),
        schema="research",
    )


def downgrade() -> None:
    op.drop_table("source_cache", schema="research")
    op.drop_table("watchlist", schema="research")
