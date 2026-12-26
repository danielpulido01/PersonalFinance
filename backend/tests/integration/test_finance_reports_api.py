"""/api/v1/finance against PostgreSQL: golden synthetic ledger -> cash flow and net worth.

Entries are posted through the WI-07 posting service (opening balances, a correction by
reversal + replacement, transfers through clearing, a cross-currency leg with a recorded rate).
FX rates are public rows shared by the whole test session, so this scenario uses dates in 2033
that no other test uses. All amounts are synthetic.

Expected (hand computed), 2033-01-01..2033-02-28, USD:
  income 3000; purchase 120 corrected to 100, refund 30 -> consumption 70; fee 4 recategorized
  by category flow group; savings 3000 - 70 - 4 = 2926; rate 2926 / 3000 = 0.9753
  transfers out 50 (card repayment) + 100 (USD->CRC) = 150; in 100 (51000 CRC at 510 booked)
Net worth 2033-02-28, USD (rate 500 dated 2033-02-25):
  bank USD 1000 + 3000 - 50 - 100 - 4 = 3846; bank CRC 551000 / 500 = 1102
  clearing +100 USD, -51000 CRC / 500 = -102; card -200 - 100 + 30 + 50 = -220
  net worth 3846 + 1102 + 100 - 102 - 220 = 4726
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.api.finance import get_today
from app.auth.deps import AuthContext, require_auth
from app.auth.service import utcnow
from app.core.config import Settings
from app.core.db import transaction
from app.core.models import Workspace
from app.core.workspaces import create_workspace
from app.intelligence.categorization.service import ensure_categories
from app.ledger.domain import DraftEntry, DraftPosting
from app.ledger.enums import AccountSubtype, AccountType, EntryType, FlowGroup
from app.ledger.models import Account, Category
from app.ledger.service import (
    correct_entry,
    create_account,
    post_entry,
    post_opening_balance,
    suspense_account,
    transfer_clearing_account,
)
from app.main import create_app
from app.market_data.models import FxRate, PriceKind

pytestmark = pytest.mark.integration
V1 = "/api/v1"
D = Decimal


def _client(postgres_url: str, workspace_id: uuid.UUID) -> TestClient:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env="test",
        log_level="WARNING",
        database_url=SecretStr(postgres_url),
    )
    app = create_app(settings)
    now = utcnow()
    app.dependency_overrides[require_auth] = lambda: AuthContext(
        owner_id=uuid.uuid4(),
        username="synthetic-owner",
        workspace_id=workspace_id,
        session_id=uuid.uuid4(),
        idle_expires_at=now,
        absolute_expires_at=now,
    )
    app.dependency_overrides[get_today] = lambda: date(2033, 2, 28)
    return TestClient(app, raise_server_exceptions=False, headers={"Origin": "http://testserver"})


@pytest.fixture
def api(postgres_url: str, new_workspace: Workspace) -> Iterator[TestClient]:
    with _client(postgres_url, new_workspace.id) as client:
        yield client


@dataclass(frozen=True)
class Ledger:
    accounts: dict[str, uuid.UUID]
    corrected_entry: uuid.UUID


def _rate(s: Session, day: str, rate: str, kind: PriceKind = PriceKind.REFERENCE) -> uuid.UUID:
    row = FxRate(
        base_currency="USD",
        quote_currency="CRC",
        rate_date=date.fromisoformat(day),
        price_kind=kind,
        rate=D(rate),
        source=f"synthetic-wi11-{uuid.uuid4().hex[:8]}",
    )
    s.add(row)
    s.flush()
    return row.id


@pytest.fixture
def ledger(session_factory: sessionmaker[Session], new_workspace: Workspace) -> Ledger:
    ws = new_workspace.id
    with transaction(session_factory) as s:
        # Rates exist only on 2032-12-31 (book rate), 2033-01-14, 2033-02-04 (actual) and
        # 2033-02-25 so lookups are unambiguous.
        r_open = _rate(s, "2032-12-31", "500")
        _rate(s, "2033-01-14", "500")
        r_actual = _rate(s, "2033-02-04", "510", PriceKind.ACTUAL)
        _rate(s, "2033-02-25", "500")

        def acct(label: str, t: AccountType, st: AccountSubtype, ccy: str | None) -> uuid.UUID:
            return create_account(s, ws, label=label, type=t, subtype=st, currency=ccy).id

        a = {
            "bank_usd": acct(
                "Synthetic bank USD", AccountType.ASSET, AccountSubtype.CHECKING, "USD"
            ),
            "bank_crc": acct(
                "Synthetic bank CRC", AccountType.ASSET, AccountSubtype.CHECKING, "CRC"
            ),
            "card": acct(
                "Synthetic card", AccountType.LIABILITY, AccountSubtype.CREDIT_CARD, "USD"
            ),
            "salary": acct("Synthetic salary", AccountType.INCOME, AccountSubtype.SALARY, None),
            "spend": acct(
                "Synthetic spending", AccountType.EXPENSE, AccountSubtype.CONSUMPTION, None
            ),
        }
        a["clear_usd"] = transfer_clearing_account(s, ws, "USD").id
        a["clear_crc"] = transfer_clearing_account(s, ws, "CRC").id

        def get(key: str) -> Account:
            found = s.get(Account, a[key])
            assert found is not None
            return found

        post_opening_balance(
            s, ws, get("bank_usd"), balance="1000", effective_date=date(2032, 12, 31)
        )
        post_opening_balance(
            s,
            ws,
            get("bank_crc"),
            balance="500000",
            effective_date=date(2032, 12, 31),
            fx_rate_id=r_open,
        )
        post_opening_balance(s, ws, get("card"), balance="200", effective_date=date(2032, 12, 31))

        def post(day: str, kind: str, *legs: tuple[str, str, str], **extra: Any) -> uuid.UUID:
            rate_id = extra.get("rate_id")
            category_id = extra.get("category_id")
            return post_entry(
                s,
                ws,
                DraftEntry(
                    effective_date=date.fromisoformat(day),
                    type=kind,
                    description="Synthetic entry",
                    postings=tuple(
                        DraftPosting(
                            a[k],
                            D(amt),
                            ccy,
                            fx_rate_id=rate_id if ccy == "CRC" else None,
                            category_id=category_id if k == "spend" else None,
                        )
                        for k, amt, ccy in legs
                    ),
                ),
            ).entry.id

        post(
            "2033-01-15", EntryType.INCOME, ("bank_usd", "3000", "USD"), ("salary", "-3000", "USD")
        )
        wrong = post(
            "2033-01-20", EntryType.STANDARD, ("spend", "120", "USD"), ("card", "-120", "USD")
        )
        correct_entry(
            s,
            ws,
            wrong,
            idempotency_key="wi11-fix-purchase",
            reason_code="amount_fix",
            replacement=DraftEntry(
                effective_date=date(2033, 1, 20),
                postings=(
                    DraftPosting(a["spend"], D("100"), "USD"),
                    DraftPosting(a["card"], D("-100"), "USD"),
                ),
            ),
            reversal_date=date(2033, 2, 1),
        )
        post("2033-01-25", EntryType.STANDARD, ("card", "30", "USD"), ("spend", "-30", "USD"))
        post("2033-01-28", EntryType.TRANSFER, ("card", "50", "USD"), ("bank_usd", "-50", "USD"))
        post(
            "2033-02-03",
            EntryType.TRANSFER,
            ("clear_usd", "100", "USD"),
            ("bank_usd", "-100", "USD"),
        )
        post(
            "2033-02-04",
            EntryType.TRANSFER,
            ("bank_crc", "51000", "CRC"),
            ("clear_crc", "-51000", "CRC"),
            rate_id=r_actual,
        )
        ensure_categories(s, ws)
        fee_category = s.scalars(
            select(Category).where(
                Category.workspace_id == ws,
                Category.flow_group == FlowGroup.FEE,
                Category.parent_id.is_(None),
            )
        ).one()
        post(
            "2033-02-10",
            EntryType.STANDARD,
            ("spend", "4", "USD"),
            ("bank_usd", "-4", "USD"),
            category_id=fee_category.id,
        )
        return Ledger(a, wrong)


def _total(body: dict[str, Any], key: str) -> Decimal | None:
    value = body["totals"][key]["value"]
    return None if value is None else D(value)


def test_cash_flow_golden_usd(api: TestClient, ledger: Ledger) -> None:
    res = api.get(f"{V1}/finance/cash-flow", params={"start": "2033-01-01", "end": "2033-02-28"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["report_currency"] == "USD"  # workspace home currency
    assert body["status"] == "complete", body["missing_inputs"]
    assert _total(body, "operating_income") == D("3000")
    assert _total(body, "consumption_gross") == D("100")
    assert _total(body, "refunds") == D("30")
    assert _total(body, "consumption") == D("70")
    assert _total(body, "fees") == D("4")
    assert _total(body, "household_savings") == D("2926")
    assert _total(body, "savings_rate") == D("0.9753")
    assert _total(body, "transfers_out") == D("150")
    assert _total(body, "transfers_in") == D("100")
    assert _total(body, "card_repayments") == D("50")
    assert len(body["input_manifest_hash"]) == 64
    assert body["calculation_version"] == "finance-v1"
    # Provenance: the CRC inflow item used the recorded (actual) book rate.
    crc_in = next(i for i in body["items"] if i["metric"] == "transfers_in")
    assert crc_in["currency"] == "CRC" and crc_in["rate_ids"]
    # Reversal (dated in February) nets the corrected purchase inside its bucket.
    purchases = {
        i["month"]: D(i["reporting_amount"]) for i in body["items"] if i["metric"] == "consumption"
    }
    assert purchases == {"2033-01": D("220"), "2033-02": D("-120")}
    months = {m["month"]: m["totals"] for m in body["monthly"]}
    assert D(months["2033-01"]["operating_income"]["value"]) == D("3000")


def test_cash_flow_crc_and_account_filter(api: TestClient, ledger: Ledger) -> None:
    res = api.get(
        f"{V1}/finance/cash-flow",
        params={"start": "2033-01-01", "end": "2033-01-31", "currency": "CRC"},
    )
    body = res.json()
    assert res.status_code == 200, res.text
    assert _total(body, "operating_income") == D("1500000")  # 3000 x 500 (2033-01-14)
    res = api.get(
        f"{V1}/finance/cash-flow",
        params={
            "start": "2033-01-01",
            "end": "2033-02-28",
            "account": str(ledger.accounts["card"]),
        },
    )
    body = res.json()
    assert _total(body, "operating_income") == D("0")
    assert _total(body, "consumption") == D("70")
    assert body["account_id"] == str(ledger.accounts["card"])


def test_net_worth_golden(api: TestClient, ledger: Ledger) -> None:
    res = api.get(f"{V1}/finance/net-worth")  # as_of defaults to the injected "today"
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["as_of"] == "2033-02-28"
    assert body["status"] == "complete", body["missing_inputs"]
    assert _total(body, "net_worth") == D("4726")
    assert _total(body, "debts") == D("-220")
    crc = next(i for i in body["items"] if i["account_id"] == str(ledger.accounts["bank_crc"]))
    assert D(crc["native_balance"]) == D("551000")
    assert D(crc["reporting_value"]) == D("1102")
    assert crc["rate_date"] == "2033-02-25"
    assert crc["opening_anchor_date"] == "2032-12-31"


def test_net_worth_stale_and_partial(api: TestClient, ledger: Ledger) -> None:
    res = api.get(f"{V1}/finance/net-worth", params={"as_of": "2033-02-12"})
    body = res.json()
    # The latest reference rate on/before 02-12 is 2033-01-14 (29 days old): stale.
    assert body["status"] == "partial"
    crc = next(i for i in body["items"] if i["account_id"] == str(ledger.accounts["bank_crc"]))
    assert crc["quality"] == "stale_fx" and crc["rate_date"] == "2033-01-14"
    assert body["totals"]["net_worth"]["status"] == "partial"
    assert any(m["kind"] == "fx_rate" and m["reason"] == "stale" for m in body["missing_inputs"])


def test_validation_errors(api: TestClient, ledger: Ledger) -> None:
    bad = api.get(f"{V1}/finance/cash-flow", params={"start": "2033-02-01", "end": "2033-01-01"})
    assert bad.status_code == 422
    assert bad.json()["code"] == "invalid_period"
    eur = api.get(f"{V1}/finance/net-worth", params={"currency": "EUR"})
    assert eur.status_code == 422
    missing = api.get(
        f"{V1}/finance/cash-flow",
        params={"start": "2033-01-01", "end": "2033-01-31", "account": str(uuid.uuid4())},
    )
    assert missing.status_code == 404


def test_other_workspace_sees_nothing(
    postgres_url: str, session_factory: sessionmaker[Session], ledger: Ledger
) -> None:
    with transaction(session_factory) as s:
        other = create_workspace(s, name="Synthetic other workspace").id
    with _client(postgres_url, other) as client:
        body = client.get(f"{V1}/finance/net-worth").json()
    assert body["items"] == []
    assert _total(body, "net_worth") == D("0")


def test_recategorized_suspense_import_leaves_cash_flow_complete(
    api: TestClient, session_factory: sessionmaker[Session], new_workspace: Workspace
) -> None:
    """Same correction shape as ``categorize_event``: suspense leg re-pointed by reversal +
    replacement. The reversed original and its reversal net out, so nothing is unreconciled."""
    ws = new_workspace.id
    with transaction(session_factory) as s:
        bank = create_account(
            s,
            ws,
            label="Synthetic bank USD",
            type=AccountType.ASSET,
            subtype=AccountSubtype.CHECKING,
            currency="USD",
        )
        spend = create_account(
            s,
            ws,
            label="Synthetic spending",
            type=AccountType.EXPENSE,
            subtype=AccountSubtype.CONSUMPTION,
            currency=None,
        )
        suspense = suspense_account(s, ws, "USD")
        post_opening_balance(s, ws, bank, balance="1000", effective_date=date(2033, 3, 1))

        def imported(day: str, amount: str) -> uuid.UUID:
            return post_entry(
                s,
                ws,
                DraftEntry(
                    effective_date=date.fromisoformat(day),
                    type=EntryType.STANDARD,
                    description="Synthetic imported row",
                    postings=(
                        DraftPosting(bank.id, -D(amount), "USD"),
                        DraftPosting(suspense.id, D(amount), "USD"),
                    ),
                ),
            ).entry.id

        booked = imported("2033-03-05", "40")
        correct_entry(
            s,
            ws,
            booked,
            idempotency_key=f"wi11-categorize:{booked}",
            reason_code="recategorized",
            replacement=DraftEntry(
                effective_date=date(2033, 3, 5),
                type=EntryType.STANDARD,
                description="Synthetic imported row",
                postings=(
                    DraftPosting(bank.id, D("-40"), "USD"),
                    DraftPosting(spend.id, D("40"), "USD"),
                ),
            ),
        )

    params = {"start": "2033-03-01", "end": "2033-03-31"}
    body = api.get(f"{V1}/finance/cash-flow", params=params).json()
    assert body["status"] == "complete", body["missing_inputs"]
    assert body["missing_inputs"] == []
    assert body["data_coverage"]["postings_unclassified"] == 0
    assert _total(body, "consumption") == D("40")
    assert body["totals"]["consumption"]["status"] == "complete"
    assert all(i["quality"] == "ok" for i in body["items"])

    # A second import left in suspense is still reported as unreconciled.
    with transaction(session_factory) as s:
        imported_open = post_entry(
            s,
            ws,
            DraftEntry(
                effective_date=date(2033, 3, 6),
                type=EntryType.STANDARD,
                description="Synthetic imported row",
                postings=(
                    DraftPosting(bank.id, D("-25"), "USD"),
                    DraftPosting(suspense.id, D("25"), "USD"),
                ),
            ),
        )
        assert imported_open.entry.id
    body = api.get(f"{V1}/finance/cash-flow", params=params).json()
    assert body["status"] == "partial"
    assert [(m["reason"], m["count"]) for m in body["missing_inputs"]] == [
        ("suspense_unreconciled", 1)
    ]
    assert _total(body, "unclassified_outflows") == D("25")
    assert body["totals"]["consumption"]["status"] == "partial"
