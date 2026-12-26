"""Prefix mode metadata queries (WI-24): the Compose database has no host port, so a backup or
restore driven from the host must read the Alembic revision and check the target through
``psql`` inside the container instead of connecting directly."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from app.backup import archive
from app.backup.errors import PgToolError, RestoreTargetNotEmptyError
from app.backup.pgtools import PgConnection, psql_scalar

# Port 1 on loopback: any direct connection attempt would fail loudly.
UNREACHABLE_DB = "postgresql+psycopg://wi:synthetic-pw@127.0.0.1:1/wi_db"


def _fake_psql(tmp_path: Path, answers: dict[str, str], exit_code: int = 0) -> list[str]:
    """A prefix whose 'psql' prints a canned answer chosen by a substring of the query."""
    script = tmp_path / "fake_psql.py"
    script.write_text(
        "import sys\n"
        f"answers = {answers!r}\n"
        "argv = sys.argv[1:]\n"
        "assert argv[0] == 'psql', argv\n"
        "assert '--host' not in argv and 'synthetic-pw' not in ' '.join(argv)\n"
        "sql = argv[argv.index('--command') + 1]\n"
        "for key, value in answers.items():\n"
        "    if key in sql:\n"
        "        print(value)\n"
        "        break\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


def test_psql_scalar_returns_first_value(tmp_path: Path) -> None:
    prefix = _fake_psql(tmp_path, {"server_version": "17.2"})
    conn = PgConnection.from_url(UNREACHABLE_DB)
    assert psql_scalar(conn, "SHOW server_version", prefix=prefix) == "17.2"
    assert psql_scalar(conn, "SELECT nothing", prefix=prefix) is None


def test_psql_failure_is_a_typed_error(tmp_path: Path) -> None:
    prefix = _fake_psql(tmp_path, {}, exit_code=3)
    with pytest.raises(PgToolError) as info:
        psql_scalar(PgConnection.from_url(UNREACHABLE_DB), "SELECT 1", prefix=prefix)
    assert info.value.code == "psql_failed"


def test_database_info_uses_psql_in_prefix_mode(tmp_path: Path) -> None:
    prefix = _fake_psql(tmp_path, {"server_version": "17.2", "alembic_version": "0001"})
    assert archive.database_info(UNREACHABLE_DB, prefix) == ("0001", "17.2")


def test_database_info_without_revision(tmp_path: Path) -> None:
    prefix = _fake_psql(tmp_path, {"server_version": "17.2"})
    assert archive.database_info(UNREACHABLE_DB, prefix) == (None, "17.2")


def test_target_check_uses_psql_in_prefix_mode(tmp_path: Path) -> None:
    archive._assert_target_empty(UNREACHABLE_DB, _fake_psql(tmp_path, {"count(*)": "0"}))
    with pytest.raises(RestoreTargetNotEmptyError):
        archive._assert_target_empty(UNREACHABLE_DB, _fake_psql(tmp_path, {"count(*)": "12"}))


def test_target_query_names_every_app_schema() -> None:
    for schema in archive.APP_SCHEMAS:
        assert f"'{schema}'" in archive._TARGET_TABLES_SQL
