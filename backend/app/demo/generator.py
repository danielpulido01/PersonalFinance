"""Deterministic generator of the SYNTHETIC demo dataset (private-side files).

``generate(out_dir, seed=DEFAULT_SEED)`` writes, for the first quarter of 2026:

* ``bank_crc_checking_2026q1.csv`` - a colón checking statement (example profile
  "Synthetic CRC checking (CSV)": ``;`` separated, ``1.234,56`` numbers, preamble balances).
* ``checking_usd_2026q1.xlsx`` - a US dollar checking statement as XLSX (same layout, dollar
  numbers), and ``checking_usd_2026-03_reexport.xlsx``: March again, as an overlapping
  re-export whose rows have no provider ID (duplicate candidates needing a decision; used by
  the demo walkthrough and the E2E smoke test, NOT loaded by ``ingest_demo``).
* ``card_usd_2026q1_part1.csv`` / ``_part2.csv`` - credit-card exports with transaction IDs
  whose date ranges overlap (the overlapping IDs are recognized as exact duplicates).
* ``ibkr_flex_2026q1.xml`` - an IBKR Activity Flex statement (contribution, buys, a partial
  sell, dividend + withholding, fee, open positions and a matching cash report).
* ``fx_usd_crc_2026q1.csv`` - synthetic USD/CRC reference rates (CRC per USD, business days).
* ``prices_2026q1.csv`` - end-of-day prices: SYNA up to date, SYNB stale since 10 March and no
  SYNC price at all (holdings show SYNB stale on 31 March and SYNC missing on 27 February).
* ``manifest.json`` - files, SHA-256, profiles and independently computed expected totals.

All amounts are built from integer cents with :class:`decimal.Decimal` (never float) using a
seeded :class:`random.Random`, so the bytes are identical on every run and platform.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import random
import re
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

import openpyxl

from app.ingestion.examples import CRC_CHECKING, IBKR_FLEX, USD_CARD
from app.ingestion.profiles import ImportProfileConfig

DEFAULT_SEED = 20260331
PERIOD_START = date(2026, 1, 1)
PERIOD_END = date(2026, 3, 31)
SYNTHETIC_BANNER = "DATOS SINTÉTICOS - SYNTHETIC DEMO DATA"
IBKR_ACCOUNT = "SYNTH0042"

#: Profile names created by ``ingest_demo`` (must match the manifest).
PROFILE_CRC_CHECKING = "Demo CRC checking (CSV)"
PROFILE_USD_CHECKING = "Demo USD checking (XLSX)"
PROFILE_USD_CARD = "Demo USD credit card (CSV)"
PROFILE_IBKR = "Demo IBKR Activity Flex (XML)"

CRC_HEADER = ["Fecha", "Referencia", "Descripción", "Débito", "Crédito", "Saldo"]
CARD_HEADER = [
    "Transaction Date",
    "Posted Date",
    "Description",
    "Amount",
    "Currency",
    "Transaction ID",
]

#: Instruments (symbol -> (conid, ISIN)), all invented.
INSTRUMENTS: dict[str, tuple[str, str]] = {
    "SYNA": ("900001", "US00SYNA0001"),
    "SYNB": ("900002", "US00SYNB0002"),
    "SYNC": ("900003", "US00SYNC0003"),
}


def usd_checking_profile() -> ImportProfileConfig:
    """The CRC checking layout as XLSX with US dollar amounts (``1,234.56``)."""
    data = CRC_CHECKING.model_dump(mode="json")
    data.update(
        {
            "format": "xlsx",
            "sheet_name": "Movimientos",
            "fixed_currency": "USD",
            "number_format": {
                "decimal_separator": ".",
                "thousands_separator": ",",
                "currency_symbols": ["$"],
            },
        }
    )
    return ImportProfileConfig.model_validate(data)


def profiles() -> dict[str, dict[str, Any]]:
    """Profile name -> configuration JSON (as sent to ``POST /import-profiles``)."""
    return {
        PROFILE_CRC_CHECKING: CRC_CHECKING.model_dump(mode="json"),
        PROFILE_USD_CHECKING: usd_checking_profile().model_dump(mode="json"),
        PROFILE_USD_CARD: USD_CARD.model_dump(mode="json"),
        PROFILE_IBKR: IBKR_FLEX.model_dump(mode="json"),
    }


# -- helpers ---------------------------------------------------------------------------------


def _cents(rng: random.Random, low: int, high: int) -> Decimal:
    """A random amount in [low, high] whole units with random cents (exact Decimal)."""
    return Decimal(rng.randint(low * 100, high * 100)) / 100


def _business_day(day: date) -> date:
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def _business_days(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def fmt_es(value: Decimal) -> str:
    """``1.234,56`` (CRC statement locale)."""
    return f"{value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def fmt_en(value: Decimal) -> str:
    """``1,234.56``."""
    return f"{value:,.2f}"


@dataclass(frozen=True)
class StatementRow:
    booked: date
    reference: str
    description: str
    debit: Decimal | None = None
    credit: Decimal | None = None

    @property
    def signed(self) -> Decimal:
        return (self.credit or Decimal(0)) - (self.debit or Decimal(0))


@dataclass(frozen=True)
class Statement:
    opening: Decimal
    rows: tuple[StatementRow, ...]
    start: date
    end: date

    def balances(self) -> list[Decimal]:
        out, balance = [], self.opening
        for row in self.rows:
            balance += row.signed
            out.append(balance)
        return out

    @property
    def closing(self) -> Decimal:
        return self.opening + sum((r.signed for r in self.rows), Decimal(0))

    def subset(self, start: date, end: date) -> Statement:
        before = [r for r in self.rows if r.booked < start]
        rows = tuple(r for r in self.rows if start <= r.booked <= end)
        opening = self.opening + sum((r.signed for r in before), Decimal(0))
        return Statement(opening=opening, rows=rows, start=start, end=end)


def _sorted(rows: list[StatementRow]) -> tuple[StatementRow, ...]:
    return tuple(sorted(rows, key=lambda r: (r.booked, r.reference)))


# -- statements ------------------------------------------------------------------------------

CARD_PAYMENTS = (Decimal("500.00"), Decimal("550.00"), Decimal("600.00"))
BROKER_CONTRIBUTION = Decimal("5000.00")
BROKER_CONTRIBUTION_DAY = date(2026, 1, 15)


def crc_checking(rng: random.Random) -> Statement:
    rows: list[StatementRow] = []
    n = 0

    def add(
        day: date, desc: str, debit: Decimal | None = None, credit: Decimal | None = None
    ) -> None:
        nonlocal n
        n += 1
        rows.append(StatementRow(day, f"SYNC{n:04d}", desc, debit, credit))

    for month in (1, 2, 3):
        add(_business_day(date(2026, month, 2)), "SALARIO EMPRESA FICTICIA", None, Decimal(950000))
        add(
            _business_day(date(2026, month, 6)), "SUPERMERCADO SINTETICO", _cents(rng, 18000, 42000)
        )
        add(_business_day(date(2026, month, 12)), "CAFE DEMO", _cents(rng, 1500, 4500))
        add(
            _business_day(date(2026, month, 18)),
            "PAGO SERVICIO ELECTRICO",
            _cents(rng, 15000, 26000),
        )
        add(_business_day(date(2026, month, 22)), "FARMACIA FICTICIA", _cents(rng, 4000, 12000))
        add(_business_day(date(2026, month, 27)), "INTERESES GANADOS", None, _cents(rng, 200, 500))
    return Statement(Decimal("1250000.00"), _sorted(rows), PERIOD_START, PERIOD_END)


def usd_checking(rng: random.Random) -> Statement:
    rows: list[StatementRow] = []
    n = 0

    def add(
        day: date, desc: str, debit: Decimal | None = None, credit: Decimal | None = None
    ) -> None:
        nonlocal n
        n += 1
        rows.append(StatementRow(day, f"SYNU{n:04d}", desc, debit, credit))

    for month, payment in zip((1, 2, 3), CARD_PAYMENTS, strict=True):
        add(_business_day(date(2026, month, 1)), "NOMINA EMPRESA FICTICIA", None, Decimal(4200))
        add(_business_day(date(2026, month, 5)), "ALQUILER SINTETICO", Decimal(1350))
        add(_business_day(date(2026, month, 10)), "PAGO TARJETA SINTETICA", payment)
        for day, desc in ((8, "SUPERMERCADO DEMO"), (19, "GASOLINERA SINTETICA")):
            add(_business_day(date(2026, month, day)), desc, _cents(rng, 25, 180))
        add(_business_day(date(2026, month, 24)), "FARMACIA FICTICIA", _cents(rng, 10, 60))
    add(BROKER_CONTRIBUTION_DAY, "TRANSFERENCIA A CORREDOR SINTETICO", BROKER_CONTRIBUTION)
    return Statement(Decimal("8000.00"), _sorted(rows), PERIOD_START, PERIOD_END)


@dataclass(frozen=True)
class CardRow:
    transaction_date: date
    posted_date: date
    description: str
    amount: Decimal  # positive = charge (outflow)
    transaction_id: str


def card_rows(rng: random.Random) -> list[CardRow]:
    merchants = (
        "SYNTHETIC GROCERY",
        "DEMO STREAMING SERVICE",
        "FICTIONAL BOOKSTORE",
        "SYNTHETIC RESTAURANT",
        "DEMO HARDWARE STORE",
    )
    rows: list[CardRow] = []
    day = PERIOD_START
    while day <= PERIOD_END:
        day += timedelta(days=rng.randint(2, 5))
        if day > PERIOD_END:
            break
        merchant = merchants[rng.randrange(len(merchants))]
        amount = _cents(rng, 8, 140)
        rows.append(CardRow(day, min(day + timedelta(days=1), PERIOD_END), merchant, amount, ""))
    for month, payment in zip((1, 2, 3), CARD_PAYMENTS, strict=True):
        paid = _business_day(date(2026, month, 10)) + timedelta(days=1)
        rows.append(CardRow(paid, paid, "PAYMENT - THANK YOU", -payment, ""))
    rows.sort(key=lambda r: (r.posted_date, r.transaction_date, r.description, r.amount))
    return [
        CardRow(r.transaction_date, r.posted_date, r.description, r.amount, f"TXN-DEMO-{i:04d}")
        for i, r in enumerate(rows, start=1)
    ]


# -- renderers -------------------------------------------------------------------------------


def _preamble(statement: Statement, account: str, fmt: Any) -> list[list[str]]:
    return [
        [f"Banco Sintético ({SYNTHETIC_BANNER})"],
        ["Cuenta", account],
        ["Fecha inicial", statement.start.strftime("%d/%m/%Y")],
        ["Fecha final", statement.end.strftime("%d/%m/%Y")],
        ["Saldo inicial", fmt(statement.opening)],
        ["Saldo final", fmt(statement.closing)],
    ]


def render_crc_csv(statement: Statement) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";", lineterminator="\n")
    for line in _preamble(statement, "CR00-SYNTH-DEMO-0001", fmt_es):
        writer.writerow(line + [""] * (6 - len(line)))
    writer.writerow(CRC_HEADER)
    for row, balance in zip(statement.rows, statement.balances(), strict=True):
        writer.writerow(
            [
                row.booked.strftime("%d/%m/%Y"),
                row.reference,
                row.description,
                fmt_es(row.debit) if row.debit is not None else "",
                fmt_es(row.credit) if row.credit is not None else "",
                fmt_es(balance),
            ]
        )
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)
_CORE_TIMESTAMP = re.compile(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:)")


def _deterministic_zip(data: bytes) -> bytes:
    """Re-pack an XLSX with fixed member timestamps and document dates, uncompressed
    (``ZIP_STORED``): deflate output differs between zlib builds, stored bytes do not."""
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as target:
        for info in source.infolist():
            body = source.read(info.filename)
            if info.filename == "docProps/core.xml":
                body = _CORE_TIMESTAMP.sub(rb"\g<1>2026-01-01T00:00:00Z\g<2>", body)
            member = zipfile.ZipInfo(info.filename, date_time=_FIXED_ZIP_TIME)
            member.compress_type = zipfile.ZIP_STORED
            member.external_attr = 0o600 << 16
            member.create_system = 3  # ZipInfo defaults to the host OS (0 on Windows)
            target.writestr(member, body)
    return out.getvalue()


def render_usd_xlsx(statement: Statement) -> bytes:
    """Text cells only (no float money); dates as ``dd/mm/yyyy`` text."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None  # noqa: S101 - a new workbook always has one sheet
    sheet.title = "Movimientos"
    for line in _preamble(statement, "US00-SYNTH-DEMO-0002", fmt_en):
        sheet.append(line)
    sheet.append(CRC_HEADER)
    for row, balance in zip(statement.rows, statement.balances(), strict=True):
        sheet.append(
            [
                row.booked.strftime("%d/%m/%Y"),
                row.reference,
                row.description,
                fmt_en(row.debit) if row.debit is not None else None,
                fmt_en(row.credit) if row.credit is not None else None,
                fmt_en(balance),
            ]
        )
    out = io.BytesIO()
    workbook.save(out)
    return _deterministic_zip(out.getvalue())


def render_card_csv(rows: Sequence[CardRow]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow(CARD_HEADER)
    for r in rows:
        writer.writerow(
            [
                r.transaction_date.strftime("%m/%d/%Y"),
                r.posted_date.strftime("%m/%d/%Y"),
                r.description,
                fmt_en(r.amount),
                "USD",
                r.transaction_id,
            ]
        )
    return buffer.getvalue().encode("utf-8")


# -- IBKR Flex XML ---------------------------------------------------------------------------


def _d(day: date) -> str:
    return day.strftime("%Y%m%d")


def _instrument(symbol: str) -> dict[str, str]:
    conid, isin = INSTRUMENTS[symbol]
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


@dataclass(frozen=True)
class Trade:
    trade_id: str
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    commission: Decimal  # negative
    day: date

    @property
    def proceeds(self) -> Decimal:
        return -(self.quantity * self.price)


TRADES = (
    Trade("5900001", "SYNA", "BUY", Decimal(20), Decimal("100.00"), Decimal(-1), date(2026, 1, 20)),
    Trade("5900002", "SYNB", "BUY", Decimal(30), Decimal("50.00"), Decimal(-1), date(2026, 1, 22)),
    Trade("5900003", "SYNC", "BUY", Decimal(10), Decimal("40.00"), Decimal(-1), date(2026, 2, 3)),
    Trade("5900004", "SYNA", "SELL", Decimal(-5), Decimal("110.00"), Decimal(-1), date(2026, 3, 2)),
)
#: (transaction id, type, amount, day, description, symbol)
CASH = (
    (
        "7900001",
        "Deposits/Withdrawals",
        BROKER_CONTRIBUTION,
        date(2026, 1, 16),
        "SYNTHETIC ELECTRONIC FUND TRANSFER",
        None,
    ),
    ("7900002", "Other Fees", Decimal("-10.00"), date(2026, 2, 2), "SYNTHETIC MONTHLY FEE", None),
    (
        "7900003",
        "Dividends",
        Decimal("6.00"),
        date(2026, 3, 16),
        "SYNA CASH DIVIDEND USD 0.40",
        "SYNA",
    ),
    ("7900004", "Withholding Tax", Decimal("-0.90"), date(2026, 3, 16), "SYNA US TAX", "SYNA"),
)
#: Reported marks on the statement date (symbol -> mark price).
MARKS = {"SYNA": Decimal("112.00"), "SYNB": Decimal("49.00"), "SYNC": Decimal("41.00")}


def broker_positions() -> dict[str, tuple[Decimal, Decimal]]:
    """symbol -> (quantity, FIFO cost basis incl. commissions) at period end."""
    lots: dict[str, list[tuple[Decimal, Decimal]]] = {}
    for t in TRADES:
        if t.side == "BUY":
            unit = (t.quantity * t.price - t.commission) / t.quantity
            lots.setdefault(t.symbol, []).append((t.quantity, unit))
        else:
            remaining = -t.quantity
            queue = lots[t.symbol]
            while remaining > 0:
                qty, unit = queue[0]
                used = min(qty, remaining)
                remaining -= used
                queue[0] = (qty - used, unit)
                if queue[0][0] == 0:
                    queue.pop(0)
    return {
        sym: (sum((q for q, _ in ls), Decimal(0)), sum((q * u for q, u in ls), Decimal(0)))
        for sym, ls in lots.items()
    }


def broker_closing_cash() -> Decimal:
    trades = sum((t.proceeds + t.commission for t in TRADES), Decimal(0))
    return trades + sum((c[2] for c in CASH), Decimal(0))


def _el(tag: str, attrs: dict[str, str], indent: str) -> str:
    rendered = " ".join(f"{k}={quoteattr(v)}" for k, v in attrs.items())
    return f"{indent}<{tag} {rendered} />"


def render_ibkr_xml() -> bytes:
    acct = {"accountId": IBKR_ACCOUNT}
    trades = [
        {
            **acct,
            **_instrument(t.symbol),
            "tradeID": t.trade_id,
            "ibExecID": f"0000d{t.trade_id}.01",
            "transactionType": "ExchTrade",
            "tradeDate": _d(t.day),
            "settleDateTarget": _d(t.day + timedelta(days=2)),
            "quantity": str(t.quantity),
            "tradePrice": str(t.price),
            "proceeds": str(t.proceeds),
            "ibCommission": str(t.commission),
            "ibCommissionCurrency": "USD",
            "buySell": t.side,
            "levelOfDetail": "EXECUTION",
        }
        for t in TRADES
    ]
    cash = []
    for tx_id, kind, amount, day, desc, symbol in CASH:
        attrs = {**acct, "currency": "USD"}
        if symbol is not None:
            attrs.update(_instrument(symbol))
        attrs.update(
            {
                "dateTime": f"{_d(day)};000000",
                "settleDate": _d(day),
                "amount": str(amount),
                "type": kind,
                "description": desc,
                "levelOfDetail": "DETAIL",
                "transactionID": tx_id,
            }
        )
        cash.append(attrs)
    positions = []
    for symbol, (qty, basis) in sorted(broker_positions().items()):
        positions.append(
            {
                **acct,
                **_instrument(symbol),
                "reportDate": _d(PERIOD_END),
                "position": str(qty),
                "markPrice": str(MARKS[symbol]),
                "positionValue": str(qty * MARKS[symbol]),
                "side": "Long",
                "levelOfDetail": "SUMMARY",
                "costBasisMoney": str(basis),
            }
        )
    closing = broker_closing_cash()
    report = {
        **acct,
        "currency": "USD",
        "levelOfDetail": "Currency",
        "fromDate": _d(PERIOD_START),
        "toDate": _d(PERIOD_END),
        "startingCash": "0",
        "endingCash": str(closing),
        "depositWithdrawals": str(BROKER_CONTRIBUTION),
        "dividends": "6.00",
        "withholdingTax": "-0.90",
        "otherFees": "-10.00",
    }
    stmt = {
        **acct,
        "fromDate": _d(PERIOD_START),
        "toDate": _d(PERIOD_END),
        "period": "LastQuarter",
        "whenGenerated": "20260401;083000",
    }
    info = {
        **acct,
        "acctAlias": "",
        "currency": "USD",
        "accountType": "Individual",
        "name": "Synthetic Demo Owner",
    }
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f"<!-- {SYNTHETIC_BANNER}: invented account, instruments and amounts -->",
        '<FlexQueryResponse queryName="Synthetic demo activity" type="AF">',
        '  <FlexStatements count="1">',
        "    <FlexStatement " + " ".join(f"{k}={quoteattr(v)}" for k, v in stmt.items()) + ">",
        _el("AccountInformation", info, "      "),
        "      <Trades>",
        *(_el("Trade", a, "        ") for a in trades),
        "      </Trades>",
        "      <CashTransactions>",
        *(_el("CashTransaction", a, "        ") for a in cash),
        "      </CashTransactions>",
        "      <OpenPositions>",
        *(_el("OpenPosition", a, "        ") for a in positions),
        "      </OpenPositions>",
        "      <CashReport>",
        _el("CashReportCurrency", report, "        "),
        "      </CashReport>",
        "      <CorporateActions />",
        "    </FlexStatement>",
        "  </FlexStatements>",
        "</FlexQueryResponse>",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


# -- market data -----------------------------------------------------------------------------


def fx_rates(rng: random.Random) -> list[tuple[date, Decimal]]:
    """USD/CRC reference (CRC per USD) on business days, a bounded random walk near 505."""
    rate = Decimal("505.00")
    out = []
    for day in _business_days(PERIOD_START - timedelta(days=7), PERIOD_END):
        rate = min(max(rate + Decimal(rng.randint(-150, 150)) / 100, Decimal(495)), Decimal(515))
        out.append((day, rate))
    return out


def render_fx_csv(rates: Sequence[tuple[date, Decimal]]) -> bytes:
    lines = [
        f"# {SYNTHETIC_BANNER}: illustrative USD/CRC values, NOT real exchange rates.",
        "date,base_currency,quote_currency,kind,rate,source,source_uri",
    ]
    lines += [
        f"{d.isoformat()},USD,CRC,reference,{r:.2f},SYNTHETIC-REF,https://example.invalid/fx"
        for d, r in rates
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


#: A day on which SYNC is held but has no price at all (the broker mark is dated later).
MISSING_PRICE_AS_OF = date(2026, 2, 27)
#: Last price date per symbol (SYNB goes stale; SYNC has no price at all).
PRICE_LAST_DAY = {"SYNA": PERIOD_END, "SYNB": date(2026, 3, 10)}


def prices(rng: random.Random) -> list[tuple[date, str, Decimal]]:
    out: list[tuple[date, str, Decimal]] = []
    for symbol, start in (("SYNA", Decimal("98.00")), ("SYNB", Decimal("50.50"))):
        price = start
        for day in _business_days(PERIOD_START, PRICE_LAST_DAY[symbol]):
            price = max(price + Decimal(rng.randint(-120, 140)) / 100, Decimal(1))
            out.append((day, symbol, price))
        # The last close equals the broker's reported mark for SYNA (reconciles cleanly).
        if symbol == "SYNA":
            out[-1] = (out[-1][0], symbol, MARKS["SYNA"])
    return out


def render_prices_csv(rows: Sequence[tuple[date, str, Decimal]]) -> bytes:
    lines = [
        f"# {SYNTHETIC_BANNER}: invented instruments and prices.",
        "date,instrument,currency,close,adjusted_close,source",
    ]
    lines += [
        f"{d.isoformat()},IBKR_CONID:{INSTRUMENTS[s][0]},USD,{p:.2f},,SYNTHETIC-EOD"
        for d, s, p in rows
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


# -- orchestration ---------------------------------------------------------------------------


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build(seed: int = DEFAULT_SEED) -> tuple[dict[str, bytes], dict[str, Any]]:
    """All files (name -> bytes) and the manifest, without touching the disk."""
    rng = random.Random(seed)  # noqa: S311 - synthetic data, not security
    crc = crc_checking(rng)
    usd = usd_checking(rng)
    cards = card_rows(rng)
    rates = fx_rates(rng)
    price_rows = prices(rng)

    overlap_from, overlap_to = date(2026, 2, 10), date(2026, 2, 20)
    part1 = [c for c in cards if c.posted_date <= overlap_to]
    part2 = [c for c in cards if c.posted_date >= overlap_from]
    march = usd.subset(date(2026, 3, 1), PERIOD_END)

    files = {
        "bank_crc_checking_2026q1.csv": render_crc_csv(crc),
        "checking_usd_2026q1.xlsx": render_usd_xlsx(usd),
        "checking_usd_2026-03_reexport.xlsx": render_usd_xlsx(march),
        "card_usd_2026q1_part1.csv": render_card_csv(part1),
        "card_usd_2026q1_part2.csv": render_card_csv(part2),
        "ibkr_flex_2026q1.xml": render_ibkr_xml(),
        "fx_usd_crc_2026q1.csv": render_fx_csv(rates),
        "prices_2026q1.csv": render_prices_csv(price_rows),
    }
    card_balance = sum((c.amount for c in cards), Decimal(0))
    positions = broker_positions()
    statements: list[dict[str, Any]] = [
        {
            "file": "bank_crc_checking_2026q1.csv",
            "kind": "statement",
            "profile": PROFILE_CRC_CHECKING,
            "account": {
                "label": "Demo colon checking",
                "type": "asset",
                "subtype": "checking",
                "currency": "CRC",
            },
            "rows": len(crc.rows),
        },
        {
            "file": "checking_usd_2026q1.xlsx",
            "kind": "statement",
            "profile": PROFILE_USD_CHECKING,
            "account": {
                "label": "Demo dollar checking",
                "type": "asset",
                "subtype": "checking",
                "currency": "USD",
            },
            "rows": len(usd.rows),
        },
        {
            "file": "card_usd_2026q1_part1.csv",
            "kind": "statement",
            "profile": PROFILE_USD_CARD,
            "account": {
                "label": "Demo dollar card",
                "type": "liability",
                "subtype": "credit_card",
                "currency": "USD",
            },
            "rows": len(part1),
        },
        {
            "file": "card_usd_2026q1_part2.csv",
            "kind": "statement",
            "profile": PROFILE_USD_CARD,
            "account": {
                "label": "Demo dollar card",
                "type": "liability",
                "subtype": "credit_card",
                "currency": "USD",
            },
            "rows": len(part2),
            "overlapping_ids": len([c for c in part2 if c.posted_date <= overlap_to]),
        },
    ]
    manifest: dict[str, Any] = {
        "synthetic": True,
        "notice": (
            "SYNTHETIC demo data generated by app.demo.generator; invented institutions, "
            "accounts, merchants, instruments and amounts. Not real financial data."
        ),
        "seed": seed,
        "period": {"start": PERIOD_START.isoformat(), "end": PERIOD_END.isoformat()},
        "profiles": profiles(),
        "load_order": [
            {"file": "fx_usd_crc_2026q1.csv", "kind": "fx"},
            *statements,
            {"file": "ibkr_flex_2026q1.xml", "kind": "ibkr", "profile": PROFILE_IBKR},
            {"file": "prices_2026q1.csv", "kind": "prices"},
        ],
        "walkthrough_only": [
            {
                "file": "checking_usd_2026-03_reexport.xlsx",
                "kind": "statement",
                "profile": PROFILE_USD_CHECKING,
                "account_label": "Demo dollar checking",
                "duplicate_candidates": len(march.rows),
            }
        ],
        "expected": {
            "crc_checking_closing": str(crc.closing),
            "usd_checking_closing": str(usd.closing),
            "card_balance_owed": str(card_balance),
            "card_rows_unique": len(cards),
            "card_payment_transfers": len(CARD_PAYMENTS),
            "broker_closing_cash": str(broker_closing_cash()),
            "broker_positions": {s: str(q) for s, (q, _b) in sorted(positions.items())},
            "price_fresh": ["SYNA"],
            "price_stale": ["SYNB"],
            # SYNC never gets a price: valued from the broker's own mark on the statement date,
            # and missing (unknown, not zero) on any earlier day, e.g. MISSING_PRICE_AS_OF.
            "price_missing": ["SYNC"],
            "missing_price_as_of": MISSING_PRICE_AS_OF.isoformat(),
        },
        "files": {name: {"sha256": _sha(data), "bytes": len(data)} for name, data in files.items()},
    }
    return files, manifest


def generate(out_dir: Path, seed: int = DEFAULT_SEED) -> dict[str, Any]:
    files, manifest = build(seed)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (out_dir / name).write_bytes(data)
    text = json.dumps(manifest, indent=2, sort_keys=False) + "\n"
    (out_dir / "manifest.json").write_bytes(text.encode("utf-8"))
    return manifest
