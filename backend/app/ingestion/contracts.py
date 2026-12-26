"""Adapter interface and typed parse results (blueprint section 4, adapter interface).

Every adapter (CSV, XLSX and later IBKR XML) returns the same :class:`ImportResult` shape, so the
staging step (WI-05) never cares which file format a row came from. Adapters are pure: they read
bytes and a profile and return results; they never touch the database or post anything.
"""

from __future__ import annotations

from datetime import date
from typing import BinaryIO, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.core.money import CurrencyCode, MoneyStr
from app.ingestion.errors import RowErrorCode
from app.ingestion.profiles import ImportProfileRef


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CashTransactionEvent(_Frozen):
    """One statement line, normalized. ``amount`` > 0 is money into the account.

    ``row_number`` is the 1-based record/row number in the source file (spreadsheet row; CSV
    record), so errors and previews point at the exact line. ``original_description`` is the
    cell text untouched; ``description`` is trimmed. Running balances become
    :class:`BalanceSnapshot` entries, not fields here.
    """

    event_type: Literal["cash_transaction"] = "cash_transaction"
    row_number: int = Field(ge=1)
    booked_date: date
    value_date: date | None = None
    amount: MoneyStr
    currency: CurrencyCode
    description: str
    original_description: str
    reference: str | None = None
    external_id: str | None = None


class BalanceSnapshot(_Frozen):
    """A balance reported by the statement. ``as_of`` is None when the file gives no date."""

    kind: Literal["opening", "closing", "running"]
    as_of: date | None
    amount: MoneyStr
    currency: CurrencyCode
    row_number: int | None = Field(default=None, ge=1)


class StatementMetadata(_Frozen):
    """Statement-level facts reported by the file. Missing values stay ``None`` (never zero)."""

    period_start: date | None = None
    period_end: date | None = None
    opening_balance: MoneyStr | None = None
    closing_balance: MoneyStr | None = None
    currency: CurrencyCode | None = None
    sheet_name: str | None = None


class RowError(_Frozen):
    """A row-specific parse/validation error (no row is silently skipped or coerced)."""

    row_number: int = Field(ge=1)
    code: RowErrorCode
    column: str | None = None
    message: str


class ImportManifest(_Frozen):
    """Provenance of one parse: ``{adapter, version, file hash, source scope, period, rows}``."""

    adapter: str
    adapter_version: str
    file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_scope: str
    reported_period_start: date | None = None
    reported_period_end: date | None = None
    row_count: int = Field(ge=0, description="Non-blank data rows read (valid + invalid).")
    event_count: int = Field(ge=0)
    error_row_count: int = Field(ge=0)


class ImportResult(_Frozen):
    manifest: ImportManifest
    statement_metadata: StatementMetadata
    typed_events: tuple[CashTransactionEvent, ...]
    balance_snapshots: tuple[BalanceSnapshot, ...]
    row_errors: tuple[RowError, ...]

    @property
    def is_clean(self) -> bool:
        return not self.row_errors


class ImportAdapter(Protocol):
    """Parse one file with one profile. Raises ``ImportFileError`` for whole-file rejection."""

    name: str
    version: str

    def parse(self, file: BinaryIO, profile: ImportProfileRef) -> ImportResult: ...
