"""SYNTHETIC bank and card statements for transfer/reconciliation golden scenarios.

Fictional layouts, institutions, references and amounts; nothing mimics a real statement.
Balances in the preamble use the *natural* sign (positive = money held for the bank account,
money owed for the card), as statements usually print them.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.ingestion.profiles import ColumnMap, ImportProfileConfig, StatementLabels
from app.tabular.parsing import NumberFormat

_PREAMBLE_LABELS = StatementLabels(
    period_start="Period start",
    period_end="Period end",
    opening_balance="Opening balance",
    closing_balance="Closing balance",
)

#: Synthetic USD bank statement: ISO dates, one signed amount (+ = deposit), a reference.
USD_BANK: ImportProfileConfig = ImportProfileConfig(
    format="csv",
    encoding="utf-8",
    delimiter=",",
    header_skip_rows=5,
    date_formats=("%Y-%m-%d",),
    number_format=NumberFormat(decimal_separator="."),
    columns=ColumnMap(
        booked_date="Date", reference="Reference", description="Description", amount="Amount"
    ),
    amount_mode="single",
    sign_rule="positive_is_inflow",
    fixed_currency="USD",
    statement_labels=_PREAMBLE_LABELS,
)

#: Synthetic USD card statement: charges positive (``positive_is_outflow``), transaction IDs.
USD_CARD_STATEMENT: ImportProfileConfig = ImportProfileConfig(
    format="csv",
    encoding="utf-8",
    delimiter=",",
    header_skip_rows=5,
    date_formats=("%Y-%m-%d",),
    number_format=NumberFormat(decimal_separator="."),
    columns=ColumnMap(
        booked_date="Date",
        description="Description",
        amount="Amount",
        external_id="Transaction ID",
    ),
    amount_mode="single",
    sign_rule="positive_is_outflow",
    fixed_currency="USD",
    statement_labels=_PREAMBLE_LABELS,
)


@dataclass(frozen=True)
class Line:
    day: date
    description: str
    amount: Decimal  # as printed in the file (profile sign rule applies)
    reference: str = ""


@dataclass(frozen=True)
class Statement:
    period: tuple[date, date]
    opening: Decimal | None
    lines: tuple[Line, ...]
    closing_override: Decimal | None = None

    def closing(self) -> Decimal | None:
        """Natural sign: bank deposits and card charges are both printed positive here."""
        if self.closing_override is not None:
            return self.closing_override
        if self.opening is None:
            return None
        return self.opening + sum((line.amount for line in self.lines), Decimal(0))


def _line(day: date, description: str, amount: str, reference: str = "") -> Line:
    return Line(day, description, Decimal(amount), reference)


def _preamble(statement: Statement) -> list[list[str]]:
    closing = statement.closing()
    return [
        ["SYNTHETIC TEST DATA - fictional institution", ""],
        ["Period start", statement.period[0].isoformat()],
        ["Period end", statement.period[1].isoformat()],
        ["Opening balance", "" if statement.opening is None else str(statement.opening)],
        ["Closing balance", "" if closing is None else str(closing)],
    ]


def bank_csv(statement: Statement) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerows(_preamble(statement))
    writer.writerow(["Date", "Reference", "Description", "Amount"])
    for line in statement.lines:
        writer.writerow([line.day.isoformat(), line.reference, line.description, str(line.amount)])
    return buffer.getvalue().encode("utf-8")


def card_csv(statement: Statement, *, id_prefix: str = "SYN-CARD") -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerows(_preamble(statement))
    writer.writerow(["Date", "Description", "Amount", "Transaction ID"])
    for i, line in enumerate(statement.lines, start=1):
        writer.writerow(
            [line.day.isoformat(), line.description, str(line.amount), f"{id_prefix}-{i:04d}"]
        )
    return buffer.getvalue().encode("utf-8")


MARCH = (date(2026, 3, 1), date(2026, 3, 31))
APRIL = (date(2026, 4, 1), date(2026, 4, 30))

#: Bank March: salary, card repayment (reference PAY-0310), grocery, fee and interest.
BANK_MARCH = Statement(
    MARCH,
    Decimal("2000.00"),
    (
        _line(date(2026, 3, 2), "SYNTHETIC EMPLOYER SALARY", "3000.00", "SAL-0302"),
        _line(date(2026, 3, 10), "CARD PAYMENT", "-500.00", "PAY-0310"),
        _line(date(2026, 3, 16), "SYNTHETIC GROCERY", "-120.50", "GRC-0316"),
        _line(date(2026, 3, 31), "MONTHLY ACCOUNT FEE", "-5.00", "FEE-0331"),
        _line(date(2026, 3, 31), "INTEREST EARNED", "0.42", "INT-0331"),
    ),
)
#: Card March: purchases (consumption), the repayment received and an interest charge.
CARD_MARCH = Statement(
    MARCH,
    Decimal("600.00"),
    (
        _line(date(2026, 3, 4), "SYNTHETIC BOOKSTORE", "84.17"),
        _line(date(2026, 3, 9), "DEMO STREAMING SERVICE", "15.99"),
        _line(date(2026, 3, 12), "PAYMENT RECEIVED PAY-0310 THANK YOU", "-500.00"),
        _line(date(2026, 3, 20), "INTEREST CHARGE", "3.10"),
    ),
)
#: Bank April continues from the March closing balance (opening must not be booked again).
BANK_APRIL = Statement(
    APRIL,
    Decimal("4374.92"),
    (_line(date(2026, 4, 6), "SYNTHETIC PHARMACY", "-100.00", "PHM-0406"),),
)

#: Card purchases + fees that stay consumption/fees (not transfers), as positive printed charges.
CARD_MARCH_CONSUMPTION = Decimal("84.17") + Decimal("15.99") + Decimal("3.10")
BANK_MARCH_OUTFLOWS_NOT_TRANSFER = Decimal("120.50") + Decimal("5.00")


def lines(*items: tuple[date, str, str, str]) -> tuple[Line, ...]:
    return tuple(_line(*item) for item in items)


def statement(
    period: tuple[date, date],
    opening: str | None,
    items: Sequence[tuple[date, str, str, str]],
    *,
    closing: str | None = None,
) -> Statement:
    return Statement(
        period,
        Decimal(opening) if opening is not None else None,
        lines(*items),
        Decimal(closing) if closing is not None else None,
    )
