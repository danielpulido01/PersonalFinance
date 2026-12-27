"""Fixtures shared by the integration tests (SYNTHETIC data only).

* ``ws``: id of the test's fresh workspace.
* ``blob_dir``: one private blob directory per test module.
* ``settings_db``: settings on the migrated session database, with that blob directory.
* ``api``: client logged in to ``ws`` (stubbed session, see ``tests/support/api.py``).

A module overrides only the fixture it needs to change; the others pick the override up.

The WI-23 demo/evaluation/security suites write *global* rows (USD/CRC reference rates,
instruments and prices, public research data, the singleton owner), so the demo gets its own
migrated database on the session container: other integration tests never see demo data and vice
versa.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import make_session_factory
from app.core.models import Workspace
from tests.support.api import api_client
from tests.support.db import create_database, upgrade_head
from tests.support.imports import import_settings


@pytest.fixture
def ws(new_workspace: Workspace) -> uuid.UUID:
    return new_workspace.id


@pytest.fixture(scope="module")
def blob_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("blobs")


@pytest.fixture
def settings_db(postgres_url: str, blob_dir: Path) -> Settings:
    return import_settings(postgres_url, blob_dir)


@pytest.fixture
def api(settings_db: Settings, ws: uuid.UUID) -> Iterator[TestClient]:
    with api_client(settings_db, ws) as client:
        yield client


@pytest.fixture(scope="session")
def demo_postgres_url(postgres_url: str) -> str:
    url = create_database(postgres_url, "wi_demo")
    upgrade_head(url)
    return url


@pytest.fixture(scope="session")
def demo_session_factory(demo_postgres_url: str) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(demo_postgres_url, hide_parameters=True)
    try:
        yield make_session_factory(engine)
    finally:
        engine.dispose()
