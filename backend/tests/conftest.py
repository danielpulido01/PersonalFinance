"""Shared pytest fixtures.

* ``settings`` / ``app`` / ``client``: an API instance configured for tests (no ``.env`` read).
* ``postgres_url``: session-scoped PostgreSQL 17 (testcontainers, random host port), migrated
  once to ``alembic upgrade head``. Used by ``@pytest.mark.integration`` tests only; the
  container starts lazily on first use. With pytest-xdist (``-n``) every worker is a session of
  its own, with its own container.
* ``db_engine`` / ``session_factory``: engine and sessions on that migrated database. Tests
  commit for real (deferred constraints fire at COMMIT), so each test creates its own
  workspace (``new_workspace``) instead of relying on rollback isolation.

Set ``WI_REQUIRE_DOCKER=1`` (CI does) to turn "Docker unavailable" into a failure instead of a
skip. On Windows, if the Ryuk reaper container misbehaves, set
``TESTCONTAINERS_RYUK_DISABLED=true``; the fixture stops its container explicitly either way.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import make_session_factory
from app.core.models import Workspace
from app.core.workspaces import create_workspace
from app.main import create_app
from tests.support.api import make_settings
from tests.support.db import upgrade_head

# respx only knows ``httpx``: let it mock ``httpx2`` instead, with the same classes the app uses.
# This raises if anything imported above (the app included) still imports ``httpx``. respx's own
# pytest plugin would, so it is switched off in ``pyproject.toml``.
httpx2.alias_httpx()

POSTGRES_IMAGE = "postgres:17-alpine"
# The running session container (set by ``postgres_url``), for tests that exec into it.
_RUNNING: dict[str, Any] = {}


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
def app(settings: Settings) -> FastAPI:
    return create_app(settings)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """SQLAlchemy URL (psycopg 3) of a throwaway PostgreSQL 17 database for this session."""
    from testcontainers.community.postgres import PostgresContainer

    try:
        container = PostgresContainer(
            POSTGRES_IMAGE, username="wi", password="wi-test", dbname="wi_test", driver="psycopg"
        ).with_tmpfs_mount("/var/lib/postgresql/data")  # throwaway data: keep it off the disk
        container.start()
    except Exception as exc:  # Docker missing/not running
        if os.environ.get("WI_REQUIRE_DOCKER") == "1":
            raise
        pytest.skip(f"Docker unavailable for integration tests: {type(exc).__name__}")
    try:
        url: str = container.get_connection_url()
        upgrade_head(url)
        _RUNNING["postgres"] = container
        yield url
    finally:
        _RUNNING.pop("postgres", None)
        container.stop()


@pytest.fixture(scope="session")
def postgres_container_id(postgres_url: str) -> str:
    """Docker id of the session PostgreSQL container (e.g. to run pg_dump inside it)."""
    container_id: str = _RUNNING["postgres"].get_wrapped_container().id
    return container_id


@pytest.fixture(scope="session")
def db_engine(postgres_url: str) -> Iterator[Engine]:
    engine = create_engine(postgres_url, hide_parameters=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def session_factory(db_engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(db_engine)


@pytest.fixture
def new_workspace(session_factory: sessionmaker[Session]) -> Workspace:
    """A fresh committed workspace (synthetic) for the current test."""
    with session_factory() as session, session.begin():
        return create_workspace(session, name="Synthetic test workspace")
