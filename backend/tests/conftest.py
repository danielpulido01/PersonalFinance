"""Shared pytest fixtures.

* ``settings`` / ``app`` / ``client``: an API instance configured for tests (no ``.env`` read).
* ``postgres_url``: session-scoped PostgreSQL 17 (testcontainers, random host port). Used by
  ``@pytest.mark.integration`` tests only; the container starts lazily on first use.

Set ``WI_REQUIRE_DOCKER=1`` (CI does) to turn "Docker unavailable" into a failure instead of a
skip. On Windows, if the Ryuk reaper container misbehaves, set
``TESTCONTAINERS_RYUK_DISABLED=true``; the fixture stops its container explicitly either way.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.core.config import Settings
from app.main import create_app

POSTGRES_IMAGE = "postgres:17-alpine"


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        log_json=True,
        database_url=SecretStr("postgresql+psycopg://wi:wi@127.0.0.1:1/unused"),
    )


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
        )
        container.start()
    except Exception as exc:  # Docker missing/not running
        if os.environ.get("WI_REQUIRE_DOCKER") == "1":
            raise
        pytest.skip(f"Docker unavailable for integration tests: {type(exc).__name__}")
    try:
        url: str = container.get_connection_url()
        # TODO(WI-02): run `alembic upgrade head` against `url` once, here, for the session.
        yield url
    finally:
        container.stop()
