"""Auth tables: single local owner account and server-side login sessions (WI-03).

Only hashes are stored (Argon2id password hash, SHA-256 of session/CSRF tokens). This
revision is self-contained: it must not import application code.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-25 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "owner_account",
        sa.Column("singleton", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("singleton", name="ck_owner_account_singleton_true"),
        sa.CheckConstraint(
            "username ~ '^[A-Za-z0-9._-]{1,64}$'", name="ck_owner_account_username_format"
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["private.workspace.id"],
            name="fk_owner_account_workspace_id_workspace",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_owner_account"),
        sa.UniqueConstraint("singleton", name="uq_owner_account_singleton"),
        schema="private",
    )
    op.create_table(
        "auth_session",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("csrf_token_hash", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'", name="ck_auth_session_token_hash_hex"
        ),
        sa.CheckConstraint(
            "csrf_token_hash ~ '^[0-9a-f]{64}$'", name="ck_auth_session_csrf_token_hash_hex"
        ),
        sa.CheckConstraint(
            "idle_expires_at <= absolute_expires_at", name="ck_auth_session_idle_before_absolute"
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["private.owner_account.id"],
            name="fk_auth_session_owner_id_owner_account",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_auth_session"),
        sa.UniqueConstraint("token_hash", name="uq_auth_session_token_hash"),
        schema="private",
    )
    op.create_index(
        "ix_auth_session_absolute_expires_at",
        "auth_session",
        ["absolute_expires_at"],
        schema="private",
    )


def downgrade() -> None:
    op.drop_index("ix_auth_session_absolute_expires_at", table_name="auth_session", schema="private")
    op.drop_table("auth_session", schema="private")
    op.drop_table("owner_account", schema="private")
