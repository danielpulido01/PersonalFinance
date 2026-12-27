"""Two synthetic example import profiles (documentation, API examples and test fixtures).

Both describe *fictional* statement layouts; no real bank's format or data is reproduced.

* ``CRC_CHECKING``: a Costa Rican colón checking account statement - semicolon-separated,
  comma decimal with dot thousands (``1.234,56``), ``dd/mm/yyyy`` dates, separate debit and
  credit columns, a running balance and a statement preamble with period and balances.
  ``CRC_CHECKING_XLSX`` is the same layout as an XLSX workbook.
* ``USD_CARD``: a US dollar credit-card statement - comma-separated, dot decimal with comma
  thousands (``1,234.56``), ``mm/dd/yyyy`` dates, one signed amount column where charges are
  positive (so ``positive_is_outflow``), a currency column and a transaction ID.
"""

from __future__ import annotations

from typing import Final

from app.ingestion.profiles import (
    ColumnMap,
    IbkrFlexProfileConfig,
    ImportProfileConfig,
    ImportProfileRef,
    StatementLabels,
)
from app.tabular.parsing import NumberFormat

CRC_CHECKING: Final = ImportProfileConfig(
    format="csv",
    encoding="utf-8-sig",
    delimiter=";",
    header_skip_rows=6,
    timezone="America/Costa_Rica",
    date_formats=("%d/%m/%Y",),
    number_format=NumberFormat(
        decimal_separator=",", thousands_separator=".", currency_symbols=("₡",)
    ),
    columns=ColumnMap(
        booked_date="Fecha",
        reference="Referencia",
        description="Descripción",
        debit="Débito",
        credit="Crédito",
        balance="Saldo",
    ),
    amount_mode="debit_credit",
    fixed_currency="CRC",
    statement_labels=StatementLabels(
        period_start="Fecha inicial",
        period_end="Fecha final",
        opening_balance="Saldo inicial",
        closing_balance="Saldo final",
    ),
)

CRC_CHECKING_XLSX: Final = CRC_CHECKING.model_copy(
    update={"format": "xlsx", "sheet_name": "Movimientos"}
)

USD_CARD: Final = ImportProfileConfig(
    format="csv",
    encoding="utf-8",
    delimiter=",",
    header_skip_rows=0,
    timezone="America/New_York",
    date_formats=("%m/%d/%Y",),
    number_format=NumberFormat(decimal_separator=".", thousands_separator=","),
    columns=ColumnMap(
        booked_date="Posted Date",
        value_date="Transaction Date",
        description="Description",
        amount="Amount",
        currency="Currency",
        external_id="Transaction ID",
    ),
    amount_mode="single",
    sign_rule="positive_is_outflow",
)

EXAMPLE_PROFILES: Final[dict[str, ImportProfileConfig]] = {
    "Synthetic CRC checking (CSV)": CRC_CHECKING,
    "Synthetic CRC checking (XLSX)": CRC_CHECKING_XLSX,
    "Synthetic USD credit card (CSV)": USD_CARD,
}


def example_ref(name: str, version: int = 1) -> ImportProfileRef:
    return ImportProfileRef(name=name, version=version, configuration=EXAMPLE_PROFILES[name])


#: Default IBKR Activity Flex profile (mapping ``flex-v1``, all core sections required).
IBKR_FLEX: Final = IbkrFlexProfileConfig()
IBKR_FLEX_PROFILE_NAME: Final = "IBKR Activity Flex (XML)"


def ibkr_flex_ref(version: int = 1) -> ImportProfileRef:
    return ImportProfileRef(name=IBKR_FLEX_PROFILE_NAME, version=version, configuration=IBKR_FLEX)
