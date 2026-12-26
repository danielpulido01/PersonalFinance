"""Category rules (WI-09).

``private.category_rule``: owner-editable deterministic categorization rules. A rule maps
normalized description keywords (plus an optional account subtype and money direction) to a
category; ``priority`` orders evaluation and ``version`` increases on every edit so reasons can
quote the exact rule version. Rules never store raw IDs or card numbers.

Self-contained: must not import application code.

Revision ID: 0006_category_rules
Revises: 0005_research_filing_index
Create Date: 2026-12-26 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_category_rules"
down_revision: str | Sequence[str] | None = "0005_research_filing_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "category_rule",
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("category_id", sa.Uuid(), nullable=False),
        sa.Column("priority", sa.Integer(), server_default="100", nullable=False),
        sa.Column("version", sa.Integer(), server_default="1", nullable=False),
        sa.Column("keywords", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("match_mode", sa.String(length=8), server_default="any", nullable=False),
        sa.Column("account_subtype", sa.String(length=32), nullable=True),
        sa.Column("direction", sa.String(length=8), nullable=True),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("length(btrim(name)) > 0", name=op.f("ck_category_rule_name_not_blank")),
        sa.CheckConstraint(
            "priority >= 0 AND priority <= 100000", name=op.f("ck_category_rule_priority_range")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_category_rule_version_positive")),
        sa.CheckConstraint(
            "match_mode IN ('any', 'all')", name=op.f("ck_category_rule_match_mode_valid")
        ),
        sa.CheckConstraint(
            "direction IS NULL OR direction IN ('inflow', 'outflow')",
            name=op.f("ck_category_rule_direction_valid"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(keywords) = 'array'", name=op.f("ck_category_rule_keywords_array")
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "category_id"],
            ["private.category.workspace_id", "private.category.id"],
            name=op.f("fk_category_rule_workspace_id_category_id_category"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["private.workspace.id"],
            name=op.f("fk_category_rule_workspace_id_workspace"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_category_rule")),
        sa.UniqueConstraint("workspace_id", "id", name=op.f("uq_category_rule_workspace_id_id")),
        sa.UniqueConstraint(
            "workspace_id", "name", name=op.f("uq_category_rule_workspace_id_name")
        ),
        schema="private",
    )


def downgrade() -> None:
    op.drop_table("category_rule", schema="private")
