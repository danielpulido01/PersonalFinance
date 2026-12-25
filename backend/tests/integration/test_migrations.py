"""Migration smoke tests: empty database -> head -> base -> head, and no model drift."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, create_engine, inspect, text

import app.models  # noqa: F401
from app.core.base import SCHEMAS, Base
from tests.support.db import create_database, downgrade_base, upgrade_head

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def scratch_url(postgres_url: str) -> str:
    return create_database(postgres_url, "wi_migration_smoke")


@pytest.fixture
def scratch_engine(scratch_url: str) -> Iterator[Engine]:
    engine = create_engine(scratch_url)
    try:
        yield engine
    finally:
        engine.dispose()


def include_name(name: str | None, type_: str, parent_names: object) -> bool:
    """Same filter as ``migrations/env.py``: only the application schemas."""
    return name in SCHEMAS if type_ == "schema" else True


def _tables(engine: Engine) -> set[str]:
    insp = inspect(engine)
    return {f"{schema}.{t}" for schema in SCHEMAS for t in insp.get_table_names(schema=schema)}


def _schemas(engine: Engine) -> set[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT schema_name FROM information_schema.schemata WHERE schema_name = ANY(:s)"),
            {"s": list(SCHEMAS)},
        )
        return {r[0] for r in rows}


def test_upgrade_from_empty_then_downgrade_to_base(
    scratch_url: str, scratch_engine: Engine
) -> None:
    assert _schemas(scratch_engine) == set()

    upgrade_head(scratch_url)
    assert _schemas(scratch_engine) == set(SCHEMAS)
    assert _tables(scratch_engine) == {t.fullname for t in Base.metadata.sorted_tables}
    with scratch_engine.connect() as conn:
        codes = conn.execute(text("SELECT code FROM market.currency ORDER BY code")).scalars()
        assert list(codes) == ["CRC", "USD"]

    downgrade_base(scratch_url)
    assert _tables(scratch_engine) == set()
    assert _schemas(scratch_engine) == set()
    with scratch_engine.connect() as conn:
        leftover = conn.execute(
            text(
                "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace"
                " WHERE n.nspname = ANY(:s)"
            ),
            {"s": list(SCHEMAS)},
        ).scalar_one()
    assert leftover == 0

    # Re-applying after a full downgrade works (the revision is repeatable).
    upgrade_head(scratch_url)
    assert _tables(scratch_engine) == {t.fullname for t in Base.metadata.sorted_tables}


def test_models_match_migrated_schema(db_engine: Engine) -> None:
    """ORM metadata and the migrated database agree (no pending autogenerate operations)."""
    with db_engine.connect() as conn:
        ctx = MigrationContext.configure(
            conn,
            opts={
                "include_schemas": True,
                "include_name": include_name,
                "compare_type": True,
            },
        )
        diff = compare_metadata(ctx, Base.metadata)
    assert diff == []


def test_required_indexes_exist(db_engine: Engine) -> None:
    insp = inspect(db_engine)

    def index_defs(schema: str, table: str) -> dict[str, list[str | None]]:
        return {
            str(ix["name"]): list(ix["column_names"])
            for ix in insp.get_indexes(table, schema=schema)
        }

    assert index_defs("private", "posting")["ix_posting_ws_account_entry"] == [
        "workspace_id",
        "account_id",
        "entry_id",
    ]
    assert index_defs("private", "journal_entry")["ix_journal_entry_ws_effective_date_status"] == [
        "workspace_id",
        "effective_date",
        "status",
    ]
    assert index_defs("private", "source_event")["ix_source_event_ws_account_booked"] == [
        "workspace_id",
        "account_id",
        "booked_date",
    ]
    assert index_defs("private", "staged_row")["ix_staged_row_batch_status"] == [
        "batch_id",
        "status",
    ]
    assert index_defs("research", "fact")["ix_fact_cik_tag_end_filed"] == [
        "cik",
        "tag",
        "end_date",
        "filed_date",
    ]
    assert index_defs("ops", "job")["ix_job_state_next_run_at"] == ["state", "next_run_at"]
    with db_engine.connect() as conn:
        defs = dict(
            conn.execute(
                text("SELECT indexname, indexdef FROM pg_indexes WHERE indexname = ANY(:n)"),
                {
                    "n": [
                        "ix_chunk_search_vector",
                        "ix_security_price_instrument_date_desc",
                        "ix_fx_rate_pair_date_desc",
                    ]
                },
            ).all()
        )
    assert "USING gin (search_vector)" in defs["ix_chunk_search_vector"]
    assert "price_date DESC" in defs["ix_security_price_instrument_date_desc"]
    assert "rate_date DESC" in defs["ix_fx_rate_pair_date_desc"]
