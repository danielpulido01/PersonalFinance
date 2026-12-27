"""Database errors at COMMIT, through every route that posts entries. SYNTHETIC data only.

The errors are real: a hook on the app's sessions breaks a ledger rule, or drops the
connection, just before the route commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, insert, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.ledger.models import JournalEntry
from tests.support import reconciliation_fixtures as fx
from tests.support.imports import drain, make_account, make_profile, upload

pytestmark = pytest.mark.integration
V1 = "/api/v1"
ROUTES = (
    "create_account",
    "correct_transaction",
    "categorize",
    "apply_suggestions",
    "confirm_transfer",
    "approve_import",
)


class Requests:
    """Builds a valid request for each route: ``(path, post() arguments)``."""

    def __init__(
        self, api: TestClient, factory: sessionmaker[Session], settings: Settings, ws: uuid.UUID
    ) -> None:
        self.api, self.factory, self.settings, self.ws = api, factory, settings, ws

    def _staged(self, *, card: bool) -> tuple[str, dict[str, Any]]:
        data, config = (
            (fx.card_csv(fx.CARD_MARCH), fx.USD_CARD_STATEMENT)
            if card
            else (fx.bank_csv(fx.BANK_MARCH), fx.USD_BANK)
        )
        code, body = upload(
            self.api,
            data,
            account_id=make_account(self.factory, self.ws, card=card),
            profile_id=make_profile(self.factory, self.ws, config),
        )
        assert code == 201, body
        drain(self.factory, self.settings)
        batch = self.api.get(f"{V1}/imports/{body['id']}").json()
        return f"/imports/{batch['id']}/approve", {"json": {"revision": batch["revision"]}}

    def _approved(self, *, card: bool) -> None:
        path, kwargs = self._staged(card=card)
        resp = self.api.post(f"{V1}{path}", **kwargs)
        assert resp.status_code == 201, resp.json()

    def create_account(self) -> tuple[str, dict[str, Any]]:
        body = {
            "label": "Synthetic checking",
            "type": "asset",
            "subtype": "checking",
            "currency": "USD",
            "opening_balance": {"amount": "10.00", "effective_date": "2026-01-01"},
        }
        return "/accounts", {"json": body}

    def correct_transaction(self) -> tuple[str, dict[str, Any]]:
        path, kwargs = self.create_account()
        entry_id = self.api.post(f"{V1}{path}", **kwargs).json()["opening_entry_id"]
        return f"/transactions/{entry_id}/corrections", {
            "json": {"reason_code": "duplicate"},
            "headers": {"Idempotency-Key": "synthetic-corr-0001"},
        }

    def categorize(self) -> tuple[str, dict[str, Any]]:
        self._approved(card=True)
        items = self.api.get(f"{V1}/transactions/review").json()["items"]
        event_id = next(i["event_id"] for i in items if "BOOKSTORE" in i["description"])
        categories = self.api.get(f"{V1}/categories").json()
        category_id = next(c["id"] for c in categories if c["path"] == "Living / Dining")
        return f"/transactions/review/{event_id}/category", {"json": {"category_id": category_id}}

    def apply_suggestions(self) -> tuple[str, dict[str, Any]]:
        self._approved(card=True)
        return "/transactions/review/apply-suggestions", {"json": {}}

    def confirm_transfer(self) -> tuple[str, dict[str, Any]]:
        self._approved(card=False)
        self._approved(card=True)
        (match,) = self.api.get(f"{V1}/transfers").json()
        return f"/transfers/{match['id']}/confirm", {}

    def approve_import(self) -> tuple[str, dict[str, Any]]:
        return self._staged(card=True)


@pytest.fixture
def requests(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> Requests:
    return Requests(api, session_factory, settings_db, ws)


@contextmanager
def _before_commit(api: TestClient, hook: Callable[[Session], None]) -> Iterator[None]:
    """Run ``hook`` before the app commits a transaction that wrote something.

    Requests also commit read-only transactions (the workspace lookup) before the route runs.
    """
    factory = api.app.state.session_factory  # type: ignore[attr-defined]
    wrote: set[Session] = set()

    def after_flush(session: Session, _context: Any) -> None:
        wrote.add(session)

    def before_commit(session: Session) -> None:
        if session in wrote:
            hook(session)

    event.listen(factory, "after_flush", after_flush)
    event.listen(factory, "before_commit", before_commit)
    try:
        yield
    finally:
        event.remove(factory, "before_commit", before_commit)
        event.remove(factory, "after_flush", after_flush)
    assert wrote, "the route wrote nothing, so the hook did not run"


def _count_entries(factory: sessionmaker[Session], ws: uuid.UUID) -> int:
    with factory() as s:
        stmt = select(func.count()).select_from(JournalEntry).where(JournalEntry.workspace_id == ws)
        return s.scalar(stmt) or 0


@pytest.mark.parametrize("route", ROUTES)
def test_ledger_violation_is_422(requests: Requests, route: str) -> None:
    path, kwargs = getattr(requests, route)()
    before = _count_entries(requests.factory, requests.ws)

    def add_entry_without_postings(session: Session) -> None:
        session.execute(
            insert(JournalEntry).values(
                workspace_id=requests.ws,
                effective_date=date(2026, 1, 15),
                type="standard",
                status="posted",
                posted_at=datetime(2026, 1, 15, tzinfo=UTC),
                policy_version="test-policy-1",
            )
        )

    with _before_commit(requests.api, add_entry_without_postings):
        resp = requests.api.post(f"{V1}{path}", **kwargs)
    assert resp.status_code == 422, resp.json()
    body = resp.json()
    assert body.pop("request_id") == resp.headers["x-request-id"]
    assert body == {
        "code": "ledger_invariant_violation",
        "message": "The database rejected the entry because it breaks a ledger rule.",
        "field": None,
    }
    assert _count_entries(requests.factory, requests.ws) == before


@pytest.mark.parametrize("route", ROUTES)
def test_lost_connection_is_not_a_ledger_rule(requests: Requests, route: str) -> None:
    path, kwargs = getattr(requests, route)()

    def drop_connection(session: Session) -> None:
        # The server ends this connection: the driver raises an OperationalError.
        session.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))

    with _before_commit(requests.api, drop_connection):
        resp = requests.api.post(f"{V1}{path}", **kwargs)
    assert resp.status_code == 500, resp.json()
    assert resp.json()["code"] == "internal_error"
