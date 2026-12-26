"""Job dead-letter state and import batch review revision (WI-05).

* ``ops.job.state`` gains ``dead_letter`` (retry limit exhausted), distinct from ``failed``
  (permanent error).
* ``private.import_batch.revision``: optimistic-concurrency revision for review transitions.

Self-contained: must not import application code.

Revision ID: 0004
Revises: 0003_research_watchlist
Create Date: 2026-12-25 22:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003_research_watchlist"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_STATES = ("queued", "running", "succeeded", "failed", "cancelled")
_NEW_STATES = (*_OLD_STATES, "dead_letter")


def _state_check(states: tuple[str, ...]) -> str:
    return "state IN (" + ", ".join(f"'{s}'" for s in states) + ")"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_job_state"), "job", schema="ops", type_="check")
    op.create_check_constraint(op.f("ck_job_state"), "job", _state_check(_NEW_STATES), schema="ops")
    op.add_column(
        "import_batch",
        sa.Column("revision", sa.Integer(), server_default="1", nullable=False),
        schema="private",
    )
    op.create_check_constraint(
        op.f("ck_import_batch_revision_positive"), "import_batch", "revision >= 1", schema="private"
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_import_batch_revision_positive"), "import_batch", schema="private", type_="check"
    )
    op.drop_column("import_batch", "revision", schema="private")
    op.execute("UPDATE ops.job SET state = 'failed' WHERE state = 'dead_letter'")
    op.drop_constraint(op.f("ck_job_state"), "job", schema="ops", type_="check")
    op.create_check_constraint(op.f("ck_job_state"), "job", _state_check(_OLD_STATES), schema="ops")
