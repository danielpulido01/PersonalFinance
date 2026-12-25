"""Smoke test for the shared testcontainers PostgreSQL fixture."""

import pytest
from sqlalchemy import create_engine, text

pytestmark = pytest.mark.integration


def test_postgres_17_reachable(postgres_url: str) -> None:
    engine = create_engine(postgres_url)
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SHOW server_version_num")).scalar_one()
    finally:
        engine.dispose()
    assert 170000 <= int(version) < 180000
