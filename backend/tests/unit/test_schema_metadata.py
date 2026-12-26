"""Static checks of the ORM metadata (no database needed)."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import ForeignKeyConstraint, Numeric, Table

import app.models  # noqa: F401
from app.core.base import MARKET, OPS, PRIVATE, RESEARCH, Base

BACKEND_DIR = Path(__file__).resolve().parents[2]
TABLES = Base.metadata.tables


def _private_scoped() -> list[Table]:
    return [t for t in TABLES.values() if t.schema == PRIVATE and "workspace_id" in t.c]


def test_all_section_3_tables_present() -> None:
    expected = {
        PRIVATE: {
            "workspace",
            "account",
            "source_file",
            "import_batch",
            "import_profile",
            "staged_row",
            "source_event",
            "category",
            "journal_entry",
            "entry_source",
            "posting",
            "transfer_match",
            "balance_snapshot",
            "instrument",
            "instrument_identifier",
            "broker_event",
            "position_snapshot",
            "cost_lot",
            "lot_disposal",
            "category_feedback",
            "valuation_run",
            "valuation_item",
            "audit_event",
            # WI-03 auth tables (migration 0002).
            "owner_account",
            "auth_session",
            # WI-09 (migration 0006): owner-editable category rules.
            "category_rule",
        },
        MARKET: {"currency", "fx_rate", "security_price"},
        RESEARCH: {
            "issuer",
            "filing",
            "filing_revision",
            "fact",
            "chunk",
            "macro_series",
            "macro_observation",
            "research_run",
            "citation",
            # WI-19 (migration 0003): SEC watchlist and source response cache.
            "watchlist",
            "source_cache",
        },
        OPS: {"job"},
    }
    actual: dict[str, set[str]] = {}
    for t in TABLES.values():
        actual.setdefault(str(t.schema), set()).add(t.name)
    assert actual == expected


def test_private_children_use_workspace_scoped_foreign_keys() -> None:
    """Every FK from a workspace-scoped table to another workspace-scoped table includes
    ``workspace_id`` so a child can never reference another workspace's parent."""
    scoped = {t.fullname for t in _private_scoped()}
    for table in _private_scoped():
        for fk in table.foreign_key_constraints:
            assert isinstance(fk, ForeignKeyConstraint)
            target = fk.referred_table.fullname
            if target in scoped:
                assert fk.column_keys[0] == "workspace_id", (table.fullname, fk.column_keys)
                assert next(e.column.name for e in fk.elements) == "workspace_id"


def test_no_cascading_deletes_from_private_parents() -> None:
    allowed = {("private.valuation_item", "private.valuation_run")}  # derived, recomputable
    for table in TABLES.values():
        for fk in table.foreign_key_constraints:
            if fk.ondelete and fk.ondelete.upper() == "CASCADE":
                pair = (table.fullname, fk.referred_table.fullname)
                assert pair in allowed or table.schema == RESEARCH, pair


def test_research_tables_never_reference_private_schema() -> None:
    for table in TABLES.values():
        if table.schema == RESEARCH:
            for fk in table.foreign_key_constraints:
                assert fk.referred_table.schema == RESEARCH, table.fullname


def test_money_columns_have_fixed_precision() -> None:
    for table in TABLES.values():
        for col in table.c:
            if isinstance(col.type, Numeric) and table.schema != RESEARCH:
                assert col.type.asdecimal
                assert col.type.precision is not None, col


def test_constraint_names_fit_postgres_limit() -> None:
    for table in TABLES.values():
        for constraint in [*table.constraints, *table.indexes]:
            assert constraint.name is not None, table.fullname
            assert len(str(constraint.name)) <= 63, constraint.name


def test_single_alembic_head() -> None:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1
