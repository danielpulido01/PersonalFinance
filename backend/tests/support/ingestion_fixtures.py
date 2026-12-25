"""Generators for SYNTHETIC statement fixtures (no real people, banks, accounts or amounts).

``python -m uv run python -m tests.support.ingestion_fixtures`` rewrites the committed CSV files
under ``tests/fixtures/ingestion/``; a unit test fails if they drift from this generator. XLSX
fixtures and adversarial files are built in memory by the tests from the same data.
"""

from __future__ import annotations

import csv
import io
import zipfile
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "ingestion"
CRC_CHECKING_CSV = FIXTURE_DIR / "synthetic_crc_checking.csv"
USD_CARD_CSV = FIXTURE_DIR / "synthetic_usd_card.csv"

CRC_OPENING = Decimal("1250000.00")
CRC_PERIOD = (date(2026, 3, 1), date(2026, 3, 31))


@dataclass(frozen=True)
class CheckingRow:
    booked: date
    reference: str
    description: str
    debit: Decimal | None
    credit: Decimal | None


def _row(
    booked: date, reference: str, description: str, debit: str | None, credit: str | None
) -> CheckingRow:
    return CheckingRow(
        booked,
        reference,
        description,
        Decimal(debit) if debit is not None else None,
        Decimal(credit) if credit is not None else None,
    )


CRC_ROWS: tuple[CheckingRow, ...] = (
    _row(date(2026, 3, 2), "SYN0001", "  SUPERMERCADO SINTETICO  ", "25430.50", None),
    _row(date(2026, 3, 5), "SYN0002", "SALARIO EMPRESA FICTICIA", None, "950000.00"),
    _row(date(2026, 3, 9), "SYN0003", "CAFE DEMO", "2500.00", None),
    # A legitimate repeated identical purchase (same day, amount, description): must be kept.
    _row(date(2026, 3, 9), "SYN0003", "CAFE DEMO", "2500.00", None),
    _row(date(2026, 3, 12), "SYN0004", "TRANSFERENCIA A TARJETA", "300000.00", None),
    _row(date(2026, 3, 20), "SYN0005", "Pago   servicio  electrico", "18765.25", None),
    _row(date(2026, 3, 31), "SYN0006", "INTERESES GANADOS", None, "312.40"),
)


def crc_balances() -> list[Decimal]:
    balance = CRC_OPENING
    out = []
    for row in CRC_ROWS:
        balance = balance - (row.debit or 0) + (row.credit or 0)
        out.append(balance)
    return out


def crc_closing() -> Decimal:
    return crc_balances()[-1]


def fmt_crc(value: Decimal) -> str:
    """``1.234.567,89`` (dot thousands, comma decimal)."""
    us = f"{value:,.2f}"
    return us.replace(",", "_").replace(".", ",").replace("_", ".")


def _crc_preamble() -> list[list[str]]:
    return [
        ["Banco Sintético (DATOS SINTÉTICOS - SYNTHETIC TEST DATA)", "", "", "", "", ""],
        ["Cuenta", "CR00-SYNTH-0000-0001", "", "", "", ""],
        ["Fecha inicial", CRC_PERIOD[0].strftime("%d/%m/%Y"), "", "", "", ""],
        ["Fecha final", CRC_PERIOD[1].strftime("%d/%m/%Y"), "", "", "", ""],
        ["Saldo inicial", fmt_crc(CRC_OPENING), "", "", "", ""],
        ["Saldo final", "₡" + fmt_crc(crc_closing()), "", "", "", ""],
    ]


CRC_HEADER = ["Fecha", "Referencia", "Descripción", "Débito", "Crédito", "Saldo"]


def crc_checking_csv() -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";", lineterminator="\r\n")
    writer.writerows(_crc_preamble())
    writer.writerow(CRC_HEADER)
    for row, balance in zip(CRC_ROWS, crc_balances(), strict=True):
        writer.writerow(
            [
                row.booked.strftime("%d/%m/%Y"),
                row.reference,
                row.description,
                fmt_crc(row.debit) if row.debit is not None else "",
                fmt_crc(row.credit) if row.credit is not None else "",
                fmt_crc(balance),
            ]
        )
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def crc_checking_xlsx(*, sheet_name: str = "Movimientos") -> bytes:
    """Same statement as :func:`crc_checking_csv`, with native date and number cells."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = sheet_name
    sheet.append(["Banco Sintético (DATOS SINTÉTICOS - SYNTHETIC TEST DATA)"])
    sheet.append(["Cuenta", "CR00-SYNTH-0000-0001"])
    sheet.append(["Fecha inicial", CRC_PERIOD[0]])
    sheet.append(["Fecha final", CRC_PERIOD[1]])
    sheet.append(["Saldo inicial", float(CRC_OPENING)])
    sheet.append(["Saldo final", "₡" + fmt_crc(crc_closing())])  # text cell: locale-parsed
    sheet.append(CRC_HEADER)
    for row, balance in zip(CRC_ROWS, crc_balances(), strict=True):
        sheet.append(
            [
                row.booked,
                row.reference,
                row.description,
                float(row.debit) if row.debit is not None else None,
                float(row.credit) if row.credit is not None else None,
                float(balance),
            ]
        )
    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


USD_CARD_HEADER = [
    "Transaction Date",
    "Posted Date",
    "Description",
    "Amount",
    "Currency",
    "Transaction ID",
]
USD_CARD_ROWS: tuple[tuple[str, str, str, str, str, str], ...] = (
    ("04/01/2026", "04/02/2026", "SYNTHETIC GROCERY #12", "84.17", "USD", "TXN-SYN-0001"),
    ("04/03/2026", "04/03/2026", "DEMO STREAMING SERVICE", "15.99", "USD", "TXN-SYN-0002"),
    ("04/07/2026", "04/08/2026", "FICTIONAL AIRLINE", "1,245.60", "USD", "TXN-SYN-0003"),
    ("04/10/2026", "04/10/2026", "PAYMENT - THANK YOU", "-500.00", "USD", "TXN-SYN-0004"),
    ("04/12/2026", "04/13/2026", "RETURN: SYNTHETIC GROCERY #12", "-20.00", "USD", "TXN-SYN-0005"),
)


def usd_card_csv() -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow(USD_CARD_HEADER)
    writer.writerows(USD_CARD_ROWS)
    return buffer.getvalue().encode("utf-8")


# -- XLSX manipulation helpers for adversarial tests ---------------------------------------


def rewrite_zip(
    data: bytes, replace: dict[str, bytes], add: dict[str, bytes] | None = None
) -> bytes:
    """Copy an XLSX archive, replacing and/or adding members."""
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            dst.writestr(info.filename, replace.get(info.filename, src.read(info.filename)))
        for name, content in (add or {}).items():
            dst.writestr(name, content)
    return out.getvalue()


def write_fixtures() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    CRC_CHECKING_CSV.write_bytes(crc_checking_csv())
    USD_CARD_CSV.write_bytes(usd_card_csv())


if __name__ == "__main__":
    write_fixtures()
