"""Fixtures for the WI-23 demo/evaluation/security suites.

The SYNTHETIC demo writes *global* rows (USD/CRC reference rates, instruments and prices, public
research data, the singleton owner), so it gets its own migrated database on the session
container: other integration tests never see demo data and vice versa.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.db import make_session_factory
from tests.support.db import create_database, upgrade_head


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
