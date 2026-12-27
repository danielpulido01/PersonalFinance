"""Broker deposits and withdrawals as internal transfers (issue #35). SYNTHETIC data only.

The IBKR report (``ibkr_fixtures.success``) has a 5000 deposit, a 200 withdrawal and other cash
rows (dividend, withholding tax, interest, fee). The bank statement holds the other side of the
two movements plus decoys with the mirrored amount and date of every other broker cash row.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.db import transaction
from app.ingestion.examples import IBKR_FLEX
from app.ingestion.profile_service import create_profile_version
from app.ledger.enums import AccountSubtype
from app.ledger.models import Account, Posting
from tests.support import ibkr_fixtures, reconciliation_fixtures
from tests.support.imports import drain, make_account, make_profile

pytestmark = pytest.mark.integration
V1 = "/api/v1"

BANK_STATEMENT = reconciliation_fixtures.bank_csv(
    reconciliation_fixtures.statement(
        (date(2026, 3, 31), date(2026, 4, 30)),
        "9000.00",
        [
            (date(2026, 3, 31), "SYNTHETIC TRANSFER TO BROKER", "-5000.00", "SYN-OUT-1"),
            (date(2026, 4, 2), "DECOY LIKE THE BROKER FEE", "10.00", "SYN-DEC-1"),
            (date(2026, 4, 3), "DECOY LIKE THE BROKER INTEREST", "-1.23", "SYN-DEC-2"),
            (date(2026, 4, 15), "DECOY LIKE THE DIVIDEND", "-4.00", "SYN-DEC-3"),
            (date(2026, 4, 15), "DECOY LIKE THE WITHHOLDING TAX", "0.60", "SYN-DEC-4"),
            (date(2026, 4, 27), "SYNTHETIC TRANSFER FROM BROKER", "200.00", "SYN-IN-1"),
        ],
    )
)


class Books:
    def __init__(
        self, api: TestClient, factory: sessionmaker[Session], settings: Settings, ws: uuid.UUID
    ) -> None:
        self.api, self.factory, self.settings, self.ws = api, factory, settings, ws

    def _load(self, name: str, content: bytes, **form: str) -> None:
        created = self.api.post(
            f"{V1}/imports",
            files={"file": (name, content, "application/octet-stream")},
            data=form,
        )
        assert created.status_code == 201, created.json()
        drain(self.factory, self.settings)
        batch = self.api.get(f"{V1}/imports/{created.json()['id']}").json()
        approved = self.api.post(
            f"{V1}/imports/{batch['id']}/approve", json={"revision": batch["revision"]}
        )
        assert approved.status_code == 201, approved.json()

    def load_bank(self) -> None:
        account = make_account(self.factory, self.ws, card=False)
        profile = make_profile(self.factory, self.ws, reconciliation_fixtures.USD_BANK)
        self._load(
            "synthetic.csv", BANK_STATEMENT, account_id=str(account), profile_id=str(profile)
        )

    def load_broker(self) -> None:
        with transaction(self.factory) as s:
            profile = create_profile_version(
                s, workspace_id=self.ws, name="Synthetic IBKR Flex", configuration=IBKR_FLEX
            ).id
        self._load("synthetic.xml", ibkr_fixtures.success(), profile_id=str(profile))

    def transfers(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = self.api.get(f"{V1}/transfers").json()
        return sorted(found, key=lambda t: Decimal(t["inflow"]["amount"]), reverse=True)

    def confirm(self, transfer: dict[str, Any]) -> dict[str, Any]:
        response = self.api.post(f"{V1}/transfers/{transfer['id']}/confirm")
        assert response.status_code == 200, response.json()
        confirmed: dict[str, Any] = response.json()
        return confirmed

    def flows(self) -> tuple[Decimal, Decimal, int, int]:
        """(contributions, withdrawals, count, listed items) of April."""
        response = self.api.get(
            f"{V1}/portfolio/performance",
            params={"start": "2026-03-31", "end": "2026-04-30", "currency": "USD"},
        )
        assert response.status_code == 200, response.json()
        f = response.json()["flows"]
        return Decimal(f["contributions"]), Decimal(f["withdrawals"]), f["count"], len(f["items"])

    def balance(self, subtype: AccountSubtype) -> tuple[Decimal, Decimal]:
        """(native, book) sum of every posting on the accounts of ``subtype``."""
        with self.factory() as s:
            native, book = s.execute(
                select(
                    func.coalesce(func.sum(Posting.signed_amount_native), 0),
                    func.coalesce(func.sum(Posting.signed_amount_book), 0),
                )
                .join(Account, Account.id == Posting.account_id)
                .where(Posting.workspace_id == self.ws, Account.subtype == subtype)
            ).one()
            return Decimal(native), Decimal(book)


@pytest.fixture
def books(
    api: TestClient, session_factory: sessionmaker[Session], settings_db: Settings, ws: uuid.UUID
) -> Books:
    return Books(api, session_factory, settings_db, ws)


@pytest.mark.parametrize("bank_first", [True, False], ids=["bank_first", "broker_first"])
def test_broker_cash_is_proposed_and_confirmed_once(books: Books, bank_first: bool) -> None:
    first, second = (
        (books.load_bank, books.load_broker) if bank_first else (books.load_broker, books.load_bank)
    )
    first()
    assert books.transfers() == []
    second()

    # One proposal per movement; the dividend, tax, interest and fee decoys match nothing.
    deposit, withdrawal = books.transfers()
    for transfer, amount, out_subtype, in_subtype in (
        (deposit, 5000, "checking", "broker_cash"),
        (withdrawal, 200, "broker_cash", "checking"),
    ):
        assert transfer["kind"] == "internal_transfer" and transfer["requires_confirmation"]
        assert not transfer["ambiguous"]
        assert Decimal(transfer["outflow"]["amount"]) == -amount
        assert Decimal(transfer["inflow"]["amount"]) == amount
        assert transfer["outflow"]["account_subtype"] == out_subtype
        assert transfer["inflow"]["account_subtype"] == in_subtype

    flows = books.flows()
    assert flows == (5000, -200, 2, 2)
    cash, bank = books.balance(AccountSubtype.BROKER_CASH), books.balance(AccountSubtype.CHECKING)
    decoys = Decimal("-5.37")  # -(10.00 - 1.23 - 4.00 + 0.60): still waiting for a category

    books.confirm(deposit)
    assert books.flows() == flows
    assert books.balance(AccountSubtype.TRANSFER_CLEARING) == (0, 0)
    books.confirm(withdrawal)
    assert books.confirm(withdrawal)["status"] == "confirmed"  # idempotent
    assert books.flows() == flows
    assert books.balance(AccountSubtype.TRANSFER_CLEARING) == (0, 0)
    assert books.balance(AccountSubtype.SUSPENSE) == (decoys, decoys)
    assert books.balance(AccountSubtype.BROKER_CASH) == cash
    assert books.balance(AccountSubtype.CHECKING) == bank
    assert books.transfers() == []
