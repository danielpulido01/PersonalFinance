"""Import profile configuration (blueprint section 4, step 3).

A profile says *exactly* how to read one kind of statement file: encoding, delimiter, where the
header is, which column holds what, the locale number format, the date format(s), the sign
convention and the currency. Nothing is guessed: ambiguous dates/numbers need an explicit
profile. Profiles are immutable; editing one stores a new version (``private.import_profile``).

Amount convention for every adapter: ``amount`` is signed from the account's point of view,
positive = money into the account (deposit, refund, card payment), negative = money out
(withdrawal, purchase, card charge).
"""

from __future__ import annotations

import re
import zoneinfo
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.money import SUPPORTED_CURRENCIES

#: Tabular formats (handled by :class:`~app.ingestion.tabular.TabularMapper`).
ImportFormat = Literal["csv", "xlsx"]
#: Every profile/adapter format, tabular or not.
ProfileFormat = Literal["csv", "xlsx", "ibkr_flex_xml"]
Encoding = Literal["utf-8", "utf-8-sig", "latin-1", "cp1252"]
Delimiter = Literal[",", ";", "\t", "|"]
DecimalSeparator = Literal[".", ","]
ThousandsSeparator = Literal[",", ".", " ", "'", "\u00a0", "\u202f"]
AmountMode = Literal["single", "debit_credit"]
SignRule = Literal["positive_is_inflow", "positive_is_outflow"]

#: strptime directives accepted in profile date formats (no locale-dependent names).
_ALLOWED_DIRECTIVES = frozenset("dmyYHMS%")
_DIRECTIVE_RE = re.compile(r"%(.)")
MAX_HEADER_SKIP_ROWS = 50


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class NumberFormat(_Frozen):
    """Locale number format. ``thousands_separator=None`` means no grouping is accepted."""

    decimal_separator: DecimalSeparator
    thousands_separator: ThousandsSeparator | None = None
    parentheses_negative: bool = False
    #: Literal currency symbols/codes allowed directly around the number (e.g. "₡", "$").
    currency_symbols: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _separators_differ(self) -> Self:
        if self.thousands_separator == self.decimal_separator:
            raise ValueError("decimal and thousands separators must differ")
        for symbol in self.currency_symbols:
            if not symbol or any(ch.isdigit() or ch in ".,-+()" for ch in symbol):
                raise ValueError("currency symbols must be non-empty and contain no digits/signs")
        return self


class ColumnMap(_Frozen):
    """Header names (exact match after trimming) of the columns the adapter reads."""

    booked_date: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=200)
    amount: str | None = Field(default=None, min_length=1, max_length=200)
    debit: str | None = Field(default=None, min_length=1, max_length=200)
    credit: str | None = Field(default=None, min_length=1, max_length=200)
    value_date: str | None = Field(default=None, min_length=1, max_length=200)
    currency: str | None = Field(default=None, min_length=1, max_length=200)
    reference: str | None = Field(default=None, min_length=1, max_length=200)
    external_id: str | None = Field(default=None, min_length=1, max_length=200)
    balance: str | None = Field(default=None, min_length=1, max_length=200)

    def mapped(self) -> dict[str, str]:
        """``field -> header`` for every configured column."""
        return {k: v for k, v in self.model_dump().items() if v is not None}


class StatementLabels(_Frozen):
    """Labels of key/value lines in the rows *above* the header (the statement preamble).

    A preamble row matches when its first non-empty cell equals the label (trimmed,
    case-insensitive); the value is the next non-empty cell in that row.
    """

    period_start: str | None = Field(default=None, min_length=1, max_length=200)
    period_end: str | None = Field(default=None, min_length=1, max_length=200)
    opening_balance: str | None = Field(default=None, min_length=1, max_length=200)
    closing_balance: str | None = Field(default=None, min_length=1, max_length=200)


class ImportProfileConfig(_Frozen):
    """Immutable parsing configuration stored in ``private.import_profile.configuration``."""

    schema_version: Literal[1] = 1
    format: ImportFormat
    encoding: Encoding = "utf-8-sig"
    delimiter: Delimiter = ","
    sheet_name: str | None = Field(default=None, min_length=1, max_length=31)
    header_skip_rows: int = Field(default=0, ge=0, le=MAX_HEADER_SKIP_ROWS)
    footer_skip_rows: int = Field(default=0, ge=0, le=50)
    timezone: str = "UTC"
    date_formats: tuple[str, ...] = Field(min_length=1, max_length=4)
    number_format: NumberFormat
    columns: ColumnMap
    amount_mode: AmountMode
    sign_rule: SignRule = "positive_is_inflow"
    fixed_currency: str | None = None
    statement_labels: StatementLabels | None = None

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            zoneinfo.ZoneInfo(value)
        except (zoneinfo.ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("unknown timezone") from exc
        return value

    @field_validator("date_formats")
    @classmethod
    def _explicit_date_formats(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for fmt in value:
            directives = _DIRECTIVE_RE.findall(fmt)
            if not set(directives) <= _ALLOWED_DIRECTIVES:
                raise ValueError("date formats may only use %d %m %y %Y %H %M %S")
            if "d" not in directives or "m" not in directives:
                raise ValueError("date formats must contain %d and %m")
            if ("Y" in directives) == ("y" in directives):
                raise ValueError("date formats must contain exactly one of %Y or %y")
        if len(set(value)) != len(value):
            raise ValueError("date formats must be unique")
        return value

    @field_validator("fixed_currency")
    @classmethod
    def _supported_currency(cls, value: str | None) -> str | None:
        if value is not None and value not in SUPPORTED_CURRENCIES:
            raise ValueError("unsupported currency")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        cols = self.columns
        if self.amount_mode == "single":
            if cols.amount is None or cols.debit is not None or cols.credit is not None:
                raise ValueError("amount_mode 'single' needs columns.amount and no debit/credit")
        elif cols.debit is None or cols.credit is None or cols.amount is not None:
            raise ValueError("amount_mode 'debit_credit' needs columns.debit and columns.credit")
        if (self.fixed_currency is None) == (cols.currency is None):
            raise ValueError("set exactly one of fixed_currency or columns.currency")
        headers = list(cols.mapped().values())
        if len(set(headers)) != len(headers):
            raise ValueError("each mapped column must use a distinct header")
        if self.format == "csv" and self.sheet_name is not None:
            raise ValueError("sheet_name only applies to xlsx profiles")
        if self.statement_labels is not None and self.header_skip_rows == 0:
            raise ValueError("statement_labels need header_skip_rows > 0 (preamble rows)")
        return self


FlexSection = Literal[
    "AccountInformation",
    "Trades",
    "CashTransactions",
    "OpenPositions",
    "CashReport",
    "CorporateActions",
]
FLEX_DEFAULT_REQUIRED_SECTIONS: tuple[FlexSection, ...] = (
    "AccountInformation",
    "Trades",
    "CashTransactions",
    "OpenPositions",
    "CashReport",
)


class IbkrFlexProfileConfig(_Frozen):
    """How to read an IBKR Activity Flex Query XML report (blueprint section 5.1).

    Exact Flex columns depend on how the owner set the query up, so the section/attribute
    mapping is versioned (``mapping_version``; the mapping itself lives in
    :mod:`app.ingestion.adapters.ibkr_xml`) and the sections the import relies on are
    validated up front (``required_sections``). ``CorporateActions`` is optional by default:
    an absent section means "none reported", which the adapter records as a coverage gap.
    """

    schema_version: Literal[1] = 1
    format: Literal["ibkr_flex_xml"] = "ibkr_flex_xml"
    mapping_version: Literal["flex-v1"] = "flex-v1"
    required_sections: tuple[FlexSection, ...] = Field(
        default=FLEX_DEFAULT_REQUIRED_SECTIONS, min_length=1
    )

    @field_validator("required_sections")
    @classmethod
    def _unique_sections(cls, value: tuple[FlexSection, ...]) -> tuple[FlexSection, ...]:
        if len(set(value)) != len(value):
            raise ValueError("required sections must be unique")
        return value


#: Any stored profile configuration, discriminated by ``format``.
ProfileConfiguration = Annotated[
    ImportProfileConfig | IbkrFlexProfileConfig, Field(discriminator="format")
]


class ImportProfileRef(_Frozen):
    """A stored profile version as the adapters see it."""

    name: str = Field(min_length=1, max_length=120)
    version: int = Field(ge=1)
    configuration: ProfileConfiguration

    @property
    def scope(self) -> str:
        return f"{self.configuration.format}:{self.name}@v{self.version}"
