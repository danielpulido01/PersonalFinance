"""Session dependency and transaction helper (no real database)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.core.db import DbSession, make_session_factory, transaction


def test_app_exposes_lazy_engine_and_session_factory(app: FastAPI) -> None:
    assert app.state.engine is not None
    assert app.state.session_factory is not None


def test_session_dependency_yields_and_closes_session(app: FastAPI) -> None:
    engine = create_engine("sqlite://")
    app.state.session_factory = make_session_factory(engine)
    seen: dict[str, Any] = {}

    @app.get("/_test/session")
    def handler(session: DbSession) -> dict[str, int]:
        seen["session"] = session
        return {"value": session.execute(text("SELECT 1")).scalar_one()}

    with TestClient(app) as client:
        assert client.get("/_test/session").json() == {"value": 1}
    assert isinstance(seen["session"], Session)
    assert not seen["session"].in_transaction()


def test_transaction_commits_and_rolls_back() -> None:
    engine = create_engine("sqlite://")
    factory = make_session_factory(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER)"))
    # In-memory SQLite keeps one connection per thread, so every session sees table ``t``.
    with transaction(factory) as s:
        s.execute(text("INSERT INTO t VALUES (1)"))
    with pytest.raises(RuntimeError), transaction(factory) as s:
        s.execute(text("INSERT INTO t VALUES (2)"))
        raise RuntimeError("boom")
    with factory() as s:
        assert s.execute(text("SELECT x FROM t")).scalars().all() == [1]
