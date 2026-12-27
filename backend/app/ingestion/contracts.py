"""Adapter interface and typed parse results (blueprint section 4, adapter interface).

Every adapter (CSV, XLSX and later IBKR XML) returns the same :class:`ImportResult` shape, so the
staging step (WI-05) never cares which file format a row came from. Adapters are pure: they read
bytes and a profile and return results; they never touch the database or post anything.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, BinaryIO, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.core.money import CurrencyCode, MoneyStr, QuantityStr
from app.ingestion.profiles import ImportProfileRef
from app.tabular.errors import RowErrorCode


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


InstrumentNamespace = Literal["IBKR_CONID", "ISIN", "ticker_exchange"]


class InstrumentIdentifier(_Frozen):
    """One identifier of an instrument (``private.instrument_identifier``).

    ``ticker_exchange`` identifiers are ``"SYMBOL:EXCHANGE"`` (e.g. ``"SYNA:NASDAQ"``).
    """

    namespace: InstrumentNamespace
    identifier: str = Field(min_length=1, max_length=64)


class InstrumentRef(_Frozen):
    """An instrument as the broker reported it. ``key`` is how events refer to it.

    For IBKR the key is ``"IBKR_CONID:<conid>"``. Instruments are resolved to
    ``private.instrument`` rows by WI-15; the adapter never invents identifiers.
    """

    key: str = Field(min_length=1, max_length=80)
    symbol: str | None = None
    listing_exchange: str | None = None
    description: str | None = None
    asset_category: str | None = None
    currency: CurrencyCode | None = None
    identifiers: tuple[InstrumentIdentifier, ...]


class BrokerAccount(_Frozen):
    """Broker account facts. ``alias`` is a keyed hash; the raw account number is never kept."""

    alias: str = Field(pattern=r"^ibkr-[0-9a-f]{16}$")
    base_currency: CurrencyCode | None = None
    account_type: str | None = None


#: ``source_event.source_namespace`` of broker events; external IDs are unique within one.
TRADE_NAMESPACE: Final = "ibkr_trade"
CASH_NAMESPACE: Final = "ibkr_cash"
CORPORATE_ACTION_NAMESPACE: Final = "ibkr_corporate_action"
BROKER_NAMESPACES: Final = (TRADE_NAMESPACE, CASH_NAMESPACE, CORPORATE_ACTION_NAMESPACE)

# The three broker events share ``namespace``, ``event_date``, ``kind_code``, ``cash_amount`` and
# ``units``. They must stay plain properties: events are stored as JSON and forbid extra fields,
# so a ``computed_field`` would be saved and then rejected on reload.


class BrokerTradeEvent(_Frozen):
    """One execution. ``quantity`` is signed (buy > 0, sell < 0); ``proceeds`` is signed from the
    cash point of view (buy < 0, sell > 0) and excludes ``commission`` (signed, normally <= 0).

    Stable identity is ``(account_alias, external_id)``; ``external_id`` is the broker trade ID.
    """

    event_type: Literal["broker_trade"] = "broker_trade"
    row_number: int = Field(ge=1)
    account_alias: str
    external_id: str
    execution_id: str | None = None
    instrument_key: str
    side: Literal["buy", "sell"]
    trade_date: date
    settle_date: date | None = None
    quantity: QuantityStr
    price: QuantityStr
    currency: CurrencyCode
    proceeds: MoneyStr
    commission: MoneyStr | None = None
    commission_currency: CurrencyCode | None = None
    asset_category: str

    @property
    def namespace(self) -> str:
        return TRADE_NAMESPACE

    @property
    def event_date(self) -> date:
        return self.trade_date

    @property
    def kind_code(self) -> str:
        return self.side

    @property
    def cash_amount(self) -> Decimal | None:
        return self.proceeds

    @property
    def units(self) -> Decimal | None:
        return self.quantity


BrokerCashKind = Literal[
    "deposit",
    "withdrawal",
    "dividend",
    "payment_in_lieu",
    "withholding_tax",
    "interest_received",
    "interest_paid",
    "fee",
]


class BrokerCashEvent(_Frozen):
    """A broker cash movement (``amount`` > 0 is money into the broker cash account)."""

    event_type: Literal["broker_cash"] = "broker_cash"
    row_number: int = Field(ge=1)
    account_alias: str
    kind: BrokerCashKind
    booked_date: date
    settle_date: date | None = None
    amount: MoneyStr
    currency: CurrencyCode
    description: str
    external_id: str | None = None
    instrument_key: str | None = None

    @property
    def namespace(self) -> str:
        return CASH_NAMESPACE

    @property
    def event_date(self) -> date:
        return self.booked_date

    @property
    def kind_code(self) -> str:
        return self.kind

    @property
    def cash_amount(self) -> Decimal | None:
        return self.amount

    @property
    def units(self) -> Decimal | None:
        return None


class CorporateActionEvent(_Frozen):
    """A corporate action. Unsupported in the MVP: never posted automatically, and it blocks
    derived metrics (cost basis, P&L, returns) of ``instrument_key`` from ``report_date`` on."""

    event_type: Literal["corporate_action"] = "corporate_action"
    row_number: int = Field(ge=1)
    account_alias: str
    action_type: str
    report_date: date
    instrument_key: str | None = None
    quantity: QuantityStr | None = None
    amount: MoneyStr | None = None
    currency: CurrencyCode | None = None
    description: str
    external_id: str | None = None
    supported: Literal[False] = False
    blocks_derived_metrics: Literal[True] = True

    @property
    def namespace(self) -> str:
        return CORPORATE_ACTION_NAMESPACE

    @property
    def event_date(self) -> date:
        return self.report_date

    @property
    def kind_code(self) -> str:
        return self.action_type

    @property
    def cash_amount(self) -> Decimal | None:
        return self.amount

    @property
    def units(self) -> Decimal | None:
        return self.quantity


#: An event of a broker report, discriminated by ``event_type``.
BrokerEvent = Annotated[
    BrokerTradeEvent | BrokerCashEvent | CorporateActionEvent, Field(discriminator="event_type")
]

#: Every typed event an adapter can return, discriminated by ``event_type``.
TypedEvent = Annotated[CashTransactionEvent | BrokerEvent, Field(discriminator="event_type")]


class PositionSnapshot(_Frozen):
    """A reported holding (``private.position_snapshot``); for validation, not ledger entries.

    Reported price/value and cost basis stay ``None`` when not reported (never zero).
    """

    row_number: int = Field(ge=1)
    account_alias: str
    instrument_key: str
    as_of: date
    quantity: QuantityStr
    currency: CurrencyCode
    reported_price: QuantityStr | None = None
    reported_market_value: MoneyStr | None = None
    reported_cost_basis: MoneyStr | None = None


class ImportIssue(_Frozen):
    """A non-fatal finding the user reviews (duplicates, overlaps, unsupported actions...).

    Unlike row errors, issues do not make a record invalid; ``row_numbers`` point at every
    record involved (the first is the one kept, when a duplicate was dropped).
    """

    code: Literal[
        "duplicate_execution",
        "duplicate_cash_transaction",
        "duplicate_candidate",
        "cross_section_overlap",
        "section_total_mismatch",
        "unsupported_corporate_action",
        "conflicting_instrument_identifiers",
        "section_not_reported",
    ]
    section: str | None = None
    row_numbers: tuple[int, ...] = ()
    message: str


class BalanceSnapshot(_Frozen):
    """A balance reported by the statement. ``as_of`` is None when the file gives no date.

    ``account_alias`` is set by multi-account sources (IBKR); tabular files are one account.
    """

    kind: Literal["opening", "closing", "running"]
    as_of: date | None
    amount: MoneyStr
    currency: CurrencyCode
    row_number: int | None = Field(default=None, ge=1)
    account_alias: str | None = None


class StatementMetadata(_Frozen):
    """Statement-level facts reported by the file. Missing values stay ``None`` (never zero)."""

    period_start: date | None = None
    period_end: date | None = None
    opening_balance: MoneyStr | None = None
    closing_balance: MoneyStr | None = None
    currency: CurrencyCode | None = None
    sheet_name: str | None = None


class RowError(_Frozen):
    """A row-specific parse/validation error (no row is silently skipped or coerced).

    For XML sources ``row_number`` is the record's 1-based ordinal among the document's data
    records, ``section`` its section element and ``column`` the attribute name.
    """

    row_number: int = Field(ge=1)
    code: RowErrorCode
    column: str | None = None
    message: str
    section: str | None = None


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
    typed_events: tuple[TypedEvent, ...]
    balance_snapshots: tuple[BalanceSnapshot, ...]
    row_errors: tuple[RowError, ...]
    # Broker sources only (empty for bank/card files).
    accounts: tuple[BrokerAccount, ...] = ()
    instruments: tuple[InstrumentRef, ...] = ()
    position_snapshots: tuple[PositionSnapshot, ...] = ()
    issues: tuple[ImportIssue, ...] = ()

    @property
    def is_clean(self) -> bool:
        return not self.row_errors


class BrokerReport(_Frozen):
    """Report-level facts of a broker file, stored as ``import_batch.counters["broker"]``.

    Normalized values only, no raw text. ``sections_reported`` are the sections known to be
    present (see :func:`app.ingestion.broker_staging.broker_report`).
    """

    # Read tolerantly at the top level: a key this version does not know is ignored.
    model_config = ConfigDict(frozen=True, extra="ignore")

    sections_reported: tuple[str, ...] = ()
    accounts: tuple[BrokerAccount, ...]
    instruments: tuple[InstrumentRef, ...]
    positions: tuple[PositionSnapshot, ...]
    balances: tuple[BalanceSnapshot, ...]
    issues: tuple[ImportIssue, ...]
    period_start: date | None = None
    period_end: date | None = None


class ImportAdapter(Protocol):
    """Parse one file with one profile. Raises ``ImportFileError`` for whole-file rejection."""

    name: str
    version: str

    def parse(self, file: BinaryIO, profile: ImportProfileRef) -> ImportResult: ...
