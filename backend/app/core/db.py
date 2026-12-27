"""Database engine, session factory, FastAPI session dependency and transaction helpers.

Application services own transactions: use :func:`transaction` (or ``with session.begin():``)
so a unit of work commits or rolls back as a whole. Deferred ledger constraints are checked at
COMMIT, so a violation surfaces from the commit as ``sqlalchemy.exc.DBAPIError``/
``IntegrityError``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings

PURGE_SETTING = "app.allow_purge"


def create_db_engine(settings: Settings) -> Engine:
    """Create the (lazy, pooled) engine. No connection is opened until first use."""
    return create_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,
        # Never log statements/parameters: they may contain private values.
        echo=False,
        hide_parameters=True,
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=True)


@contextmanager
def transaction(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Open a session and a transaction; commit on success, roll back on any exception."""
    with factory() as session, session.begin():
        yield session


def advisory_xact_lock(session: Session, key: str) -> None:
    """Serialize work on ``key`` until the current transaction ends (waits for the holder).

    The key is hashed by the database, so every place that must exclude the others has to build
    exactly the same string. Read the state to protect *after* taking the lock.
    """
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


def enable_coordinated_purge(session: Session) -> None:
    """Allow deleting/updating posted ledger rows for the rest of the *current transaction only*.

    Reserved for the explicit privacy purge of a whole workspace (``SET LOCAL`` semantics; the
    flag resets at commit/rollback). Never call it from normal correction flows: those use a
    reversal plus a replacement entry.
    """
    session.execute(text("SELECT set_config(:name, 'on', true)"), {"name": PURGE_SETTING})


def get_session_factory(request: Request) -> sessionmaker[Session]:
    factory: sessionmaker[Session] = request.app.state.session_factory
    return factory


def get_db_session(
    factory: Annotated[sessionmaker[Session], Depends(get_session_factory)],
) -> Iterator[Session]:
    """FastAPI dependency: one session per request, closed afterwards.

    The route/service decides transaction boundaries (``with session.begin(): ...``); anything
    left uncommitted is rolled back when the session closes.
    """
    with factory() as session:
        yield session


DbSession = Annotated[Session, Depends(get_db_session)]
