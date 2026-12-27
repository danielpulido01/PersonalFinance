"""Generators for SYNTHETIC IBKR Activity Flex XML fixtures (modeled on the Flex schema).

No real account, instrument, person or amount: the account ``SYNTH0001``, the symbols
``SYNA``/``SYNB`` and their conids/ISINs are invented. ``python -m uv run python -m
tests.support.ibkr_fixtures`` rewrites the committed files under
``tests/fixtures/ingestion/ibkr/``; a unit test fails if they drift from this generator.
Oversized documents are built in memory by the tests.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "ingestion" / "ibkr"
ACCOUNT_ID = "SYNTH0001"
SECOND_ACCOUNT_ID = "SYNTH0002"

Attrs = dict[str, str]
Section = tuple[str, Sequence[tuple[str, Attrs]]]


def _el(tag: str, attrs: Attrs, indent: str) -> str:
    rendered = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
    return f"{indent}<{tag} {rendered} />"


def render(statements: Sequence[tuple[Attrs, Sequence[Section | tuple[str, Attrs]]]]) -> bytes:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<FlexQueryResponse queryName="Synthetic activity" type="AF">',
        f'  <FlexStatements count="{len(statements)}">',
    ]
    for stmt_attrs, sections in statements:
        attrs = " ".join(f"{k}={quoteattr(v)}" for k, v in stmt_attrs.items())
        lines.append(f"    <FlexStatement {attrs}>")
        for name, body in sections:
            if isinstance(body, dict):  # single-element section (AccountInformation)
                lines.append(_el(name, body, "      "))
                continue
            if not body:
                lines.append(f"      <{name} />")
                continue
            lines.append(f"      <{name}>")
            lines.extend(_el(tag, a, "        ") for tag, a in body)
            lines.append(f"      </{name}>")
        lines.append("    </FlexStatement>")
    lines += ["  </FlexStatements>", "</FlexQueryResponse>", ""]
    return "\n".join(lines).encode("utf-8")


def _stmt(account: str = ACCOUNT_ID) -> Attrs:
    return {
        "accountId": account,
        "fromDate": "20260401",
        "toDate": "20260430",
        "period": "LastMonth",
        "whenGenerated": "20260501;083000",
    }


def account_info(account: str = ACCOUNT_ID) -> tuple[str, Attrs]:
    return (
        "AccountInformation",
        {
            "accountId": account,
            "acctAlias": "",
            "currency": "USD",
            "accountType": "Individual",
            "name": "Synthetic Owner",
        },
    )


def _instrument(symbol: str) -> Attrs:
    conid, isin = {
        "SYNA": ("900001", "US00SYNA0001"),
        "SYNB": ("900002", "US00SYNB0002"),
        "SYNC": ("900003", "US00SYNC0003"),
    }[symbol]
    return {
        "currency": "USD",
        "assetCategory": "STK",
        "symbol": symbol,
        "description": f"SYNTHETIC {symbol} INC",
        "conid": conid,
        "securityID": isin,
        "securityIDType": "ISIN",
        "isin": isin,
        "listingExchange": "NASDAQ",
    }


def trade(
    trade_id: str,
    symbol: str,
    side: str,
    quantity: str,
    price: str,
    proceeds: str,
    commission: str,
    trade_date: str,
    settle_date: str,
    level: str = "EXECUTION",
    account: str = ACCOUNT_ID,
    currency: str = "USD",
    commission_currency: str = "USD",
) -> tuple[str, Attrs]:
    return (
        "Trade",
        {
            "accountId": account,
            **_instrument(symbol),
            "currency": currency,
            "tradeID": trade_id,
            "ibExecID": f"0000e{trade_id}.01",
            "transactionType": "ExchTrade",
            "tradeDate": trade_date,
            "settleDateTarget": settle_date,
            "quantity": quantity,
            "tradePrice": price,
            "proceeds": proceeds,
            "ibCommission": commission,
            "ibCommissionCurrency": commission_currency,
            "buySell": side,
            "levelOfDetail": level,
        },
    )


def cash(
    tx_id: str | None,
    kind: str,
    amount: str,
    when: str,
    description: str,
    symbol: str | None = None,
    level: str = "DETAIL",
    account: str = ACCOUNT_ID,
) -> tuple[str, Attrs]:
    attrs: Attrs = {"accountId": account, "currency": "USD"}
    if symbol is not None:
        attrs.update(_instrument(symbol))
    attrs.update(
        {
            "dateTime": f"{when};000000",
            "settleDate": when,
            "amount": amount,
            "type": kind,
            "description": description,
            "levelOfDetail": level,
        }
    )
    if tx_id is not None:
        attrs["transactionID"] = tx_id
    return ("CashTransaction", attrs)


def position(
    symbol: str, qty: str, mark: str, value: str, basis: str | None, account: str = ACCOUNT_ID
) -> tuple[str, Attrs]:
    attrs: Attrs = {
        "accountId": account,
        **_instrument(symbol),
        "reportDate": "20260430",
        "position": qty,
        "markPrice": mark,
        "positionValue": value,
        "side": "Long",
        "levelOfDetail": "SUMMARY",
    }
    if basis is not None:
        attrs["costBasisMoney"] = basis
    return ("OpenPosition", attrs)


TRADES = [
    trade("5000001", "SYNA", "BUY", "10", "100.25", "-1002.5", "-1", "20260406", "20260408"),
    # ORDER-level aggregate of the execution above: not an event.
    trade(
        "5000001", "SYNA", "BUY", "10", "100.25", "-1002.5", "-1", "20260406", "20260408", "ORDER"
    ),
    trade("5000002", "SYNA", "SELL", "-4", "110", "440", "-1", "20260413", "20260415"),
    trade(
        "5000003", "SYNB", "BUY", "5", "50.123456", "-250.61728", "-0.35", "20260420", "20260422"
    ),
]

CASH = [
    cash(
        "7000001", "Deposits/Withdrawals", "5000", "20260401", "SYNTHETIC ELECTRONIC FUND TRANSFER"
    ),
    cash("7000002", "Deposits/Withdrawals", "-200", "20260424", "SYNTHETIC DISBURSEMENT"),
    cash("7000003", "Dividends", "4.00", "20260415", "SYNA CASH DIVIDEND USD 0.40", "SYNA"),
    cash("7000003", "Dividends", "4.00", "20260415", "SYNA CASH DIVIDEND", "SYNA", "SUMMARY"),
    cash("7000004", "Withholding Tax", "-0.60", "20260415", "SYNA US TAX", "SYNA"),
    cash("7000005", "Broker Interest Received", "1.23", "20260403", "USD CREDIT INT MAR-2026"),
    cash("7000006", "Other Fees", "-10", "20260402", f"{ACCOUNT_ID} SYNTHETIC MONTHLY FEE"),
]

OPENING_CASH = Decimal("0")
#: deposits - withdrawals + trades (proceeds + commissions) + dividend - tax + interest - fee
CLOSING_CASH = (
    Decimal("5000")
    - Decimal("200")
    + Decimal("-1002.5")
    - 1
    + 440
    - 1
    + Decimal("-250.61728")
    - Decimal("0.35")
    + Decimal("4.00")
    - Decimal("0.60")
    + Decimal("1.23")
    - 10
)


def cash_report(account: str = ACCOUNT_ID, deposits: str = "4800") -> Section:
    return (
        "CashReport",
        [
            (
                "CashReportCurrency",
                {
                    "accountId": account,
                    "currency": "BASE_SUMMARY",
                    "levelOfDetail": "BaseCurrency",
                    "startingCash": "0",
                    "endingCash": str(CLOSING_CASH),
                },
            ),
            (
                "CashReportCurrency",
                {
                    "accountId": account,
                    "currency": "USD",
                    "levelOfDetail": "Currency",
                    "fromDate": "20260401",
                    "toDate": "20260430",
                    "startingCash": str(OPENING_CASH),
                    "endingCash": str(CLOSING_CASH),
                    "depositWithdrawals": deposits,
                    "dividends": "4.00",
                    "withholdingTax": "-0.60",
                    "brokerInterest": "1.23",
                    "otherFees": "-10",
                },
            ),
        ],
    )


POSITIONS = [
    position("SYNA", "6", "112.5", "675", "601.5"),
    position("SYNB", "5", "51", "255", None),
]


def sections(
    *,
    trades: Sequence[tuple[str, Attrs]] = TRADES,
    cash_rows: Sequence[tuple[str, Attrs]] = CASH,
    positions: Sequence[tuple[str, Attrs]] = POSITIONS,
    corporate_actions: Sequence[tuple[str, Attrs]] | None = (),
    report: Section | None = None,
    omit: Sequence[str] = (),
    account: str = ACCOUNT_ID,
) -> list[Section | tuple[str, Attrs]]:
    result: list[Section | tuple[str, Attrs]] = [
        account_info(account),
        ("Trades", list(trades)),
        ("CashTransactions", list(cash_rows)),
        ("OpenPositions", list(positions)),
        report or cash_report(account),
    ]
    if corporate_actions is not None:
        result.append(("CorporateActions", list(corporate_actions)))
    return [s for s in result if s[0] not in omit]


def success() -> bytes:
    return render([(_stmt(), sections())])


def duplicated_executions() -> bytes:
    return render([(_stmt(), sections(trades=[*TRADES, TRADES[0], TRADES[2]]))])


def deposit_dividend_overlap() -> bytes:
    """The dividend repeats its transaction ID (dropped); the deposit is reported twice under a
    second ID, so only the CashReport cross-check reveals the overlap."""
    extra = [
        CASH[2],
        cash("7000099", "Deposits/Withdrawals", "5000", "20260401", "SYNTHETIC FUND TRANSFER"),
    ]
    return render([(_stmt(), sections(cash_rows=[*CASH, *extra]))])


def missing_sections() -> bytes:
    return render([(_stmt(), sections(omit=("OpenPositions", "CashReport")))])


def corporate_action() -> bytes:
    action = (
        "CorporateAction",
        {
            "accountId": ACCOUNT_ID,
            **_instrument("SYNA"),
            "reportDate": "20260428",
            "dateTime": "20260428;202500",
            "actionDescription": "SYNA(US00SYNA0001) SPLIT 2 FOR 1 (SYNTHETIC)",
            "type": "FS",
            "quantity": "6",
            "amount": "0",
            "actionID": "8000001",
            "levelOfDetail": "DETAIL",
        },
    )
    return render([(_stmt(), sections(corporate_actions=[action]))])


def stored_report() -> bytes:
    """The report behind ``stored_broker_batch.json``: every kind of broker event.

    The deposit is reported twice, one fee has no ID, and the corporate action has the same date
    as the SYNA sell but comes after it in the file.
    """
    extra = [
        cash("7000099", "Deposits/Withdrawals", "5000", "20260401", "SYNTHETIC FUND TRANSFER"),
        cash(None, "Other Fees", "-2.50", "20260403", "SYNTHETIC FEE WITHOUT ID"),
    ]
    action = (
        "CorporateAction",
        {
            "accountId": ACCOUNT_ID,
            **_instrument("SYNA"),
            "reportDate": "20260413",
            "actionDescription": "SYNA(US00SYNA0001) SPIN-OFF (SYNTHETIC)",
            "type": "SO",
            "quantity": "1.50",
            "amount": "12.340",
            "actionID": "8000002",
            "levelOfDetail": "DETAIL",
        },
    )
    return render([(_stmt(), sections(cash_rows=[*CASH, *extra], corporate_actions=[action]))])


def stored_batch() -> dict[str, Any]:
    """What the code before issue #53 stored for :func:`stored_report`.

    ``counters`` is ``import_batch.counters["broker"]``, ``rows`` the staged rows. Rows like these
    exist in databases, so the file must not be regenerated to make a test pass.
    """
    text = (FIXTURE_DIR / "stored_broker_batch.json").read_text(encoding="utf-8")
    stored: dict[str, Any] = json.loads(text)
    return stored


#: WI-15 golden scenario: contribution, fee, buy, dividend, partial sell with known basis and a
#: sell of SYNC, whose purchase predates the report (unknown basis, opening position unknown).
GOLDEN_TRADES = [
    trade("5100001", "SYNA", "BUY", "10", "100.25", "-1002.5", "-1", "20260406", "20260408"),
    trade("5100002", "SYNA", "SELL", "-4", "110", "440", "-1", "20260413", "20260415"),
    trade("5100003", "SYNC", "SELL", "-3", "20", "60", "-1", "20260420", "20260422"),
]
GOLDEN_CASH = [
    cash("7100001", "Deposits/Withdrawals", "5000", "20260401", "SYNTHETIC CONTRIBUTION"),
    cash("7100002", "Other Fees", "-10", "20260402", "SYNTHETIC MONTHLY FEE"),
    cash("7100003", "Dividends", "4.00", "20260415", "SYNA CASH DIVIDEND USD 0.40", "SYNA"),
]
GOLDEN_CLOSING_CASH = Decimal("5000") - 10 - Decimal("1003.5") + 4 + 439 + 59
GOLDEN_POSITIONS = [
    position("SYNA", "6", "112.5", "675", "601.5"),
    position("SYNC", "2", "21", "42", None),
]


def cross_currency_commissions() -> bytes:
    """A USD trade charged a CRC commission and a CRC trade charged a USD commission."""
    trades = [
        trade(
            "5000101",
            "SYNA",
            "BUY",
            "2",
            "100",
            "-200",
            "-750",
            "20260406",
            "20260408",
            commission_currency="CRC",
        ),
        trade(
            "5000102",
            "SYNC",
            "BUY",
            "3",
            "25000",
            "-75000",
            "-2",
            "20260407",
            "20260409",
            currency="CRC",
        ),
    ]
    return render(
        [
            (
                _stmt(),
                sections(trades=trades, cash_rows=[CASH[0]]),
            )
        ]
    )


def golden() -> bytes:
    report = (
        "CashReport",
        [
            (
                "CashReportCurrency",
                {
                    "accountId": ACCOUNT_ID,
                    "currency": "USD",
                    "levelOfDetail": "Currency",
                    "fromDate": "20260401",
                    "toDate": "20260430",
                    "startingCash": "0",
                    "endingCash": str(GOLDEN_CLOSING_CASH),
                    "depositWithdrawals": "5000",
                    "dividends": "4.00",
                    "otherFees": "-10",
                },
            )
        ],
    )
    return render(
        [
            (
                _stmt(),
                sections(
                    trades=GOLDEN_TRADES,
                    cash_rows=GOLDEN_CASH,
                    positions=GOLDEN_POSITIONS,
                    report=report,
                ),
            )
        ]
    )


def malformed() -> bytes:
    return success()[:-60]


def xxe() -> bytes:
    return (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<!DOCTYPE FlexQueryResponse [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>\n'
        b'<FlexQueryResponse queryName="x" type="AF"><FlexStatements count="1">'
        b'<FlexStatement accountId="SYNTH0001" fromDate="20260401" toDate="20260430">'
        b'<AccountInformation accountId="SYNTH0001" currency="USD" accountType="&xxe;" />'
        b"</FlexStatement></FlexStatements></FlexQueryResponse>\n"
    )


FIXTURES = {
    "synthetic_flex_success.xml": success,
    "synthetic_flex_duplicated_executions.xml": duplicated_executions,
    "synthetic_flex_deposit_dividend_overlap.xml": deposit_dividend_overlap,
    "synthetic_flex_missing_sections.xml": missing_sections,
    "synthetic_flex_corporate_action.xml": corporate_action,
    "synthetic_flex_malformed.xml": malformed,
    "synthetic_flex_xxe.xml": xxe,
    "synthetic_flex_golden.xml": golden,
}


def write_fixtures() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    for name, build in FIXTURES.items():
        (FIXTURE_DIR / name).write_bytes(build())


if __name__ == "__main__":
    write_fixtures()
