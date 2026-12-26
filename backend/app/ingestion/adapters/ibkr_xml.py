"""IBKR Activity Flex Query XML adapter (blueprint sections 4 and 5.1).

Bytes + an :class:`~app.ingestion.profiles.IbkrFlexProfileConfig` profile ->
:class:`~app.ingestion.contracts.ImportResult`. The same adapter serves manual XML upload and
the Flex Web Service client (WI-14), which must feed it the exact saved bytes.

Security
    * The document is read with a size cap (``max_bytes``) and parsed with ``defusedxml`` with
      DTDs, entity declarations and external references forbidden (XXE, billion laughs,
      external DTD fetches are all rejected with ``xml_forbidden_construct``). The element
      count is bounded too.
    * Raw account numbers never leave this module: every account is replaced by a keyed hash
      alias (``ibkr-`` + 16 hex chars of HMAC-SHA256 under ``alias_key``) and occurrences of a
      raw account number inside description text are replaced by its alias. Owner names,
      addresses and other ``AccountInformation`` attributes are not read at all.

Mapping ``flex-v1`` (Flex columns depend on the owner's query setup, so this is versioned)
    * ``AccountInformation``: ``accountId``, ``currency`` (base), ``accountType``.
    * ``Trades/Trade`` at ``levelOfDetail="EXECUTION"`` (``Order``/``SymbolSummary``/``Lot``
      children and other levels are aggregates of executions and are not events).
    * ``CashTransactions/CashTransaction`` at ``levelOfDetail="DETAIL"`` (``SUMMARY`` rows
      aggregate details). Types are mapped by :data:`CASH_TYPE_MAP`.
    * ``OpenPositions/OpenPosition`` at ``levelOfDetail="SUMMARY"`` (``LOT`` rows are lots).
    * ``CashReport/CashReportCurrency`` per currency (``BASE_SUMMARY`` is a converted total and
      is skipped): ``startingCash``/``endingCash`` -> opening/closing balance snapshots.
    * ``CorporateActions/CorporateAction``: unsupported in the MVP; returned as
      :class:`~app.ingestion.contracts.CorporateActionEvent` that blocks derived metrics, plus
      an ``unsupported_corporate_action`` issue.

    A record without ``levelOfDetail`` is treated as the detail level. Dates are ``yyyyMMdd``
    or ``yyyy-MM-dd`` (an optional ``;HHmmss`` time part is ignored: dates are the report's
    dates). Numbers are plain ``-1234.5`` decimals.

Duplicates and overlaps (nothing is collapsed silently)
    * An execution repeating an earlier ``tradeID`` (same account) with identical content is
      dropped and reported as ``duplicate_execution``; with different content it is a
      ``conflicting_duplicate`` row error.
    * The same for cash transactions by ``transactionID`` (``duplicate_cash_transaction``).
      Cash transactions without an ID that are identical to an earlier one are *kept*
      (legitimate repeats exist) and flagged ``duplicate_candidate`` for review.
    * Cross-section overlap: per account and currency the ``CashReport`` totals for deposits/
      withdrawals, dividends, withholding tax, interest and fees are compared with the summed
      cash events; a deposit or dividend whose reported total is exceeded is a likely double
      report (``cross_section_overlap``), any other difference is ``section_total_mismatch``.
      Cash movements come only from ``CashTransactions``: ``CashReport`` gives balances, never
      extra events, so one movement is never recorded twice.

``row_number`` of events/errors is the 1-based ordinal of the record element among all records
of the mapped sections, in document order (stable for the same bytes). Parsing is pure and
deterministic: the same bytes and profile always give an equal ``ImportResult``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import BinaryIO, Final, Literal, TypeVar
from xml.etree.ElementTree import Element, ParseError

import defusedxml
import defusedxml.ElementTree as SafeET

from app.core.money import MoneyError, to_storage_quantity
from app.ingestion.contracts import (
    BalanceSnapshot,
    BrokerAccount,
    BrokerCashEvent,
    BrokerCashKind,
    BrokerTradeEvent,
    CorporateActionEvent,
    ImportIssue,
    ImportManifest,
    ImportResult,
    InstrumentIdentifier,
    InstrumentRef,
    PositionSnapshot,
    RowError,
    StatementMetadata,
    TypedEvent,
)
from app.ingestion.errors import (
    ROW_ERROR_MESSAGES,
    CellError,
    FileErrorCode,
    ImportFileError,
    RowErrorCode,
)
from app.ingestion.file_validation import DEFAULT_MAX_FILE_BYTES, read_bounded
from app.ingestion.parsing import MAX_DATE, MIN_DATE, check_money, clean_text, parse_currency
from app.ingestion.profiles import FlexSection, IbkrFlexProfileConfig, ImportProfileRef

ADAPTER_NAME: Final = "ibkr_flex_xml"
ADAPTER_VERSION: Final = "1.0.0"
MAPPING_VERSION: Final = "flex-v1"
MAX_ELEMENTS: Final = 250_000
MAX_ATTRIBUTE_CHARS: Final = 2_000
#: Default alias key. WI-15 passes a per-workspace secret so aliases are not linkable across
#: installations; the alias must stay stable for a workspace (it scopes stable trade IDs).
DEFAULT_ALIAS_KEY: Final = b"wealth-intelligence:ibkr-account-alias:v1"

ROOT_TAG: Final = "FlexQueryResponse"
STATEMENT_TAG: Final = "FlexStatement"

#: Section -> (record element tag, accepted ``levelOfDetail`` or None for "any").
SECTION_RECORDS: Final[dict[FlexSection, tuple[str, str | None]]] = {
    "AccountInformation": ("AccountInformation", None),
    "Trades": ("Trade", "EXECUTION"),
    "CashTransactions": ("CashTransaction", "DETAIL"),
    "OpenPositions": ("OpenPosition", "SUMMARY"),
    "CashReport": ("CashReportCurrency", None),
    "CorporateActions": ("CorporateAction", "DETAIL"),
}

#: IBKR cash transaction ``type`` -> kind. ``Deposits/Withdrawals`` splits by sign.
CASH_TYPE_MAP: Final[dict[str, BrokerCashKind | Literal["deposit_or_withdrawal"]]] = {
    "Deposits/Withdrawals": "deposit_or_withdrawal",
    "Deposits & Withdrawals": "deposit_or_withdrawal",
    "Dividends": "dividend",
    "Payment In Lieu Of Dividends": "payment_in_lieu",
    "Withholding Tax": "withholding_tax",
    "Broker Interest Received": "interest_received",
    "Bond Interest Received": "interest_received",
    "Broker Interest Paid": "interest_paid",
    "Bond Interest Paid": "interest_paid",
    "Other Fees": "fee",
    "Commission Adjustments": "fee",
}

#: CashReportCurrency attribute -> the cash kinds whose summed amounts it reports.
CASH_REPORT_TOTALS: Final[dict[str, frozenset[BrokerCashKind]]] = {
    "depositWithdrawals": frozenset({"deposit", "withdrawal"}),
    "dividends": frozenset({"dividend", "payment_in_lieu"}),
    "withholdingTax": frozenset({"withholding_tax"}),
    "brokerInterest": frozenset({"interest_received", "interest_paid"}),
    "otherFees": frozenset({"fee"}),
}
_OVERLAP_TOTALS: Final = frozenset({"depositWithdrawals", "dividends"})

SUPPORTED_ASSET_CATEGORIES: Final = frozenset({"STK"})
_BUY_SELL: Final[dict[str, Literal["buy", "sell"]]] = {"BUY": "buy", "SELL": "sell"}

_DECIMAL_RE: Final = re.compile(r"^-?\d{1,20}(\.\d{1,20})?$")
_DATE_RE: Final = re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})(?:[;, T]\d{2}:?\d{2}:?\d{2})?$")
_ID_RE: Final = re.compile(r"^[A-Za-z0-9._:/-]{1,64}$")

T = TypeVar("T")


def account_alias(raw_account_id: str, key: bytes = DEFAULT_ALIAS_KEY) -> str:
    """Keyed, irreversible alias of a broker account number (stable for the same key)."""
    digest = hmac.new(key, raw_account_id.strip().encode("utf-8"), hashlib.sha256).hexdigest()
    return f"ibkr-{digest[:16]}"


def _parse_decimal(raw: str) -> Decimal:
    if not _DECIMAL_RE.fullmatch(raw):
        raise CellError(RowErrorCode.INVALID_DECIMAL)
    return Decimal(raw)


def _parse_quantity(raw: str) -> Decimal:
    try:
        return to_storage_quantity(_parse_decimal(raw))
    except MoneyError as exc:
        code = (
            RowErrorCode.TOO_MANY_DECIMAL_PLACES
            if str(exc) == "too_many_decimal_places"
            else RowErrorCode.DECIMAL_OUT_OF_RANGE
        )
        raise CellError(code) from exc


def _parse_money(raw: str) -> Decimal:
    return check_money(_parse_decimal(raw))


def _parse_date(raw: str) -> date:
    match = _DATE_RE.fullmatch(raw)
    if match is None:
        raise CellError(RowErrorCode.INVALID_DATE)
    try:
        value = date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError as exc:
        raise CellError(RowErrorCode.INVALID_DATE) from exc
    if not MIN_DATE <= value <= MAX_DATE:
        raise CellError(RowErrorCode.DATE_OUT_OF_RANGE)
    return value


def _parse_id(raw: str) -> str:
    if not _ID_RE.fullmatch(raw):
        raise CellError(RowErrorCode.INVALID_VALUE)
    return raw


def _load(data: bytes) -> Element:
    try:
        root: Element = SafeET.fromstring(
            data, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except defusedxml.DefusedXmlException as exc:
        raise ImportFileError(FileErrorCode.XML_FORBIDDEN_CONSTRUCT) from exc
    except (ParseError, ValueError, UnicodeError) as exc:
        raise ImportFileError(FileErrorCode.MALFORMED_XML) from exc
    for count, element in enumerate(root.iter(), start=1):
        if count > MAX_ELEMENTS:
            raise ImportFileError(FileErrorCode.TOO_MANY_ELEMENTS)
        if any(len(v) > MAX_ATTRIBUTE_CHARS for v in element.attrib.values()):
            raise ImportFileError(FileErrorCode.CELL_TOO_LARGE)
    if root.tag != ROOT_TAG:
        raise ImportFileError(FileErrorCode.UNSUPPORTED_REPORT)
    return root


@dataclass
class _Record:
    """One record element with typed, error-collecting attribute accessors."""

    section: str
    row_number: int
    element: Element
    redact: Callable[[str], str]
    errors: list[RowError] = field(default_factory=list)

    def _error(self, code: RowErrorCode, column: str | None) -> None:
        self.errors.append(
            RowError(
                row_number=self.row_number,
                code=code,
                column=column,
                message=ROW_ERROR_MESSAGES[code],
                section=self.section,
            )
        )

    def raw(self, name: str) -> str | None:
        value = self.element.get(name)
        if value is None:
            return None
        value = value.strip()
        return value or None

    def get(self, name: str, parse: Callable[[str], T], *, required: bool = False) -> T | None:
        value = self.raw(name)
        if value is None:
            if required:
                self._error(RowErrorCode.MISSING_VALUE, name)
            return None
        try:
            return parse(value)
        except CellError as exc:
            self._error(exc.code, name)
            return None

    def text(self, name: str, *, required: bool = False) -> str | None:
        return self.get(name, lambda s: self.redact(clean_text(s)), required=required)

    def fail(self, code: RowErrorCode, column: str | None) -> None:
        self._error(code, column)


@dataclass
class _Statement:
    alias: str
    period_start: date | None
    period_end: date | None


@dataclass
class _Instruments:
    by_key: dict[str, InstrumentRef] = field(default_factory=dict)
    issues: list[ImportIssue] = field(default_factory=list)
    _conflicts: set[str] = field(default_factory=set)

    def add(self, rec: _Record, currency: str | None) -> str | None:
        """Register the record's instrument; returns its key (``None`` if no conid)."""
        conid = rec.get("conid", _parse_id, required=True)
        if conid is None:
            return None
        key = f"IBKR_CONID:{conid}"
        symbol = rec.text("symbol")
        exchange = rec.text("listingExchange")
        isin = rec.raw("isin")
        if isin is None and rec.raw("securityIDType") == "ISIN":
            isin = rec.raw("securityID")
        identifiers = [InstrumentIdentifier(namespace="IBKR_CONID", identifier=conid)]
        if isin is not None:
            identifiers.append(InstrumentIdentifier(namespace="ISIN", identifier=isin[:64]))
        if symbol is not None and exchange is not None:
            identifiers.append(
                InstrumentIdentifier(
                    namespace="ticker_exchange", identifier=f"{symbol}:{exchange}"[:64]
                )
            )
        ref = InstrumentRef(
            key=key,
            symbol=symbol,
            listing_exchange=exchange,
            description=rec.text("description"),
            asset_category=rec.raw("assetCategory"),
            currency=currency,
            identifiers=tuple(identifiers),
        )
        known = self.by_key.get(key)
        if known is None:
            self.by_key[key] = ref
        elif set(known.identifiers) != set(ref.identifiers) and key not in self._conflicts:
            # Keep the first; a symbol change or a different ISIN needs review (identifier
            # validity dates are WI-15's job).
            self._conflicts.add(key)
            self.issues.append(
                ImportIssue(
                    code="conflicting_instrument_identifiers",
                    section=rec.section,
                    row_numbers=(rec.row_number,),
                    message=f"Instrument {key} is reported with different identifiers.",
                )
            )
        return key


class IbkrFlexXmlAdapter:
    """:class:`~app.ingestion.contracts.ImportAdapter` for IBKR Activity Flex XML."""

    name: str = ADAPTER_NAME
    version: str = ADAPTER_VERSION

    def __init__(
        self, max_bytes: int = DEFAULT_MAX_FILE_BYTES, alias_key: bytes = DEFAULT_ALIAS_KEY
    ) -> None:
        self.max_bytes = max_bytes
        self.alias_key = alias_key

    def parse(self, file: BinaryIO, profile: ImportProfileRef) -> ImportResult:
        config = profile.configuration
        if not isinstance(config, IbkrFlexProfileConfig):
            raise ImportFileError(FileErrorCode.FORMAT_PROFILE_MISMATCH)
        data, sha256 = read_bounded(file, self.max_bytes)
        root = _load(data)
        return _Parser(config, self.alias_key).run(root, profile.scope, sha256, self.version)


class _Parser:
    def __init__(self, config: IbkrFlexProfileConfig, alias_key: bytes) -> None:
        self.config = config
        self.alias_key = alias_key
        self.raw_ids: dict[str, str] = {}
        self.row_number = 0
        self.records_read = 0
        self.errors: list[RowError] = []
        self.issues: list[ImportIssue] = []
        self.events: list[TypedEvent] = []
        self.balances: list[BalanceSnapshot] = []
        self.positions: list[PositionSnapshot] = []
        self.accounts: dict[str, BrokerAccount] = {}
        self.instruments = _Instruments()
        self.error_rows: set[int] = set()
        # duplicate detection: (alias, id) -> (row_number, event)
        self.trade_ids: dict[tuple[str, str], tuple[int, BrokerTradeEvent]] = {}
        self.cash_ids: dict[tuple[str, str], tuple[int, BrokerCashEvent]] = {}
        self.cash_no_id: dict[tuple[object, ...], int] = {}
        self.cash_events: list[BrokerCashEvent] = []
        # (alias, currency, total attribute) -> (row_number, reported total)
        self.reported_totals: dict[tuple[str, str, str], tuple[int, Decimal]] = {}

    # -- account aliasing -------------------------------------------------------------------
    def alias(self, raw: str) -> str:
        raw = raw.strip()
        if raw not in self.raw_ids:
            self.raw_ids[raw] = account_alias(raw, self.alias_key)
        return self.raw_ids[raw]

    def redact(self, text: str) -> str:
        for raw, alias in self.raw_ids.items():
            if raw and raw in text:
                text = text.replace(raw, alias)
        return text

    # -- driver -----------------------------------------------------------------------------
    def run(self, root: Element, scope: str, sha256: str, version: str) -> ImportResult:
        statements = root.findall(f"./FlexStatements/{STATEMENT_TAG}")
        if not statements:
            raise ImportFileError(FileErrorCode.MISSING_SECTIONS, detail=STATEMENT_TAG)
        missing: set[str] = set()
        for stmt in statements:
            present = {child.tag for child in stmt}
            missing.update(s for s in self.config.required_sections if s not in present)
            raw_id = stmt.get("accountId", "").strip()
            if not raw_id:
                raise ImportFileError(FileErrorCode.MISSING_SECTIONS, detail="accountId")
            self.alias(raw_id)
        if missing:
            # Only section names (from the profile) are echoed; never document content.
            order = [s for s in SECTION_RECORDS if s in missing]
            raise ImportFileError(FileErrorCode.MISSING_SECTIONS, detail=", ".join(order))

        periods: list[_Statement] = []
        for stmt in statements:
            periods.append(self._statement(stmt))

        self._check_totals()
        self.issues.extend(self.instruments.issues)
        starts = [p.period_start for p in periods if p.period_start is not None]
        ends = [p.period_end for p in periods if p.period_end is not None]
        period_start = min(starts) if len(starts) == len(periods) else None
        period_end = max(ends) if len(ends) == len(periods) else None
        base_currencies = {a.base_currency for a in self.accounts.values()}
        currency = base_currencies.pop() if len(base_currencies) == 1 else None
        self.issues.sort(key=lambda i: (i.row_numbers[:1] or (0,), i.code))
        self.errors.sort(key=lambda e: e.row_number)
        manifest = ImportManifest(
            adapter=ADAPTER_NAME,
            adapter_version=version,
            file_sha256=sha256,
            source_scope=scope,
            reported_period_start=period_start,
            reported_period_end=period_end,
            row_count=self.records_read,
            event_count=len(self.events),
            error_row_count=len(self.error_rows),
        )
        return ImportResult(
            manifest=manifest,
            statement_metadata=StatementMetadata(
                period_start=period_start, period_end=period_end, currency=currency
            ),
            typed_events=tuple(self.events),
            balance_snapshots=tuple(self.balances),
            row_errors=tuple(self.errors),
            accounts=tuple(self.accounts[k] for k in sorted(self.accounts)),
            instruments=tuple(self.instruments.by_key[k] for k in sorted(self.instruments.by_key)),
            position_snapshots=tuple(self.positions),
            issues=tuple(self.issues),
        )

    def _statement(self, stmt: Element) -> _Statement:
        alias = self.alias(stmt.get("accountId", ""))
        header = self._next(STATEMENT_TAG, stmt)  # the statement header is a record too
        start = header.get("fromDate", _parse_date)
        end = header.get("toDate", _parse_date)
        self._collect(header)
        for child in stmt:
            section = child.tag
            if section not in SECTION_RECORDS:
                continue
            tag, level = SECTION_RECORDS[section]
            if section == "AccountInformation":
                self._account(self._next(section, child), alias)
                continue
            for element in child:
                if element.tag != tag:
                    continue
                rec = self._next(section, element)
                record_level = rec.raw("levelOfDetail")
                if level is not None and record_level is not None and record_level != level:
                    continue
                record_alias = self._record_alias(rec, alias)
                handler = self._handlers[section]
                handler(self, rec, record_alias)
                self._collect(rec)
        if "CorporateActions" not in {c.tag for c in stmt}:
            self.issues.append(
                ImportIssue(
                    code="section_not_reported",
                    section="CorporateActions",
                    message="The report has no CorporateActions section; corporate actions "
                    "for this period are unknown.",
                )
            )
        if start is not None and end is not None and start > end:
            start, end = None, None
        return _Statement(alias, start, end)

    def _next(self, section: str, element: Element) -> _Record:
        self.row_number += 1
        self.records_read += 1
        return _Record(section, self.row_number, element, self.redact)

    def _record_alias(self, rec: _Record, default: str) -> str:
        raw = rec.raw("accountId")
        return default if raw is None else self.alias(raw)

    def _collect(self, rec: _Record) -> None:
        if rec.errors:
            self.errors.extend(rec.errors)
            self.error_rows.add(rec.row_number)
            rec.errors = []

    def _currency(
        self, rec: _Record, name: str = "currency", *, required: bool = True
    ) -> str | None:
        return rec.get(name, parse_currency, required=required)

    # -- sections ---------------------------------------------------------------------------
    def _account(self, rec: _Record, alias: str) -> None:
        record_alias = self._record_alias(rec, alias)
        account = BrokerAccount(
            alias=record_alias,
            base_currency=self._currency(rec, required=False),
            account_type=rec.text("accountType"),
        )
        self._collect(rec)
        self.accounts.setdefault(record_alias, account)

    def _trade(self, rec: _Record, alias: str) -> None:
        category = rec.raw("assetCategory")
        if category not in SUPPORTED_ASSET_CATEGORIES:
            rec.fail(RowErrorCode.UNSUPPORTED_TYPE, "assetCategory")
            return
        currency = self._currency(rec)
        key = self.instruments.add(rec, currency)
        trade_id = rec.get("tradeID", _parse_id, required=True)
        exec_id = rec.get("ibExecID", _parse_id)
        side_raw = rec.raw("buySell")
        side = _BUY_SELL.get(side_raw or "")
        if side_raw is None:
            rec.fail(RowErrorCode.MISSING_VALUE, "buySell")
        elif side is None:  # e.g. "BUY (Ca.)" cancellations: unsupported in the MVP
            rec.fail(RowErrorCode.UNSUPPORTED_TYPE, "buySell")
        trade_date = rec.get("tradeDate", _parse_date, required=True)
        settle_date = rec.get("settleDateTarget", _parse_date)
        quantity = rec.get("quantity", _parse_quantity, required=True)
        price = rec.get("tradePrice", _parse_quantity, required=True)
        proceeds = rec.get("proceeds", _parse_money, required=True)
        commission = rec.get("ibCommission", _parse_money)
        commission_currency = self._currency(
            rec, "ibCommissionCurrency", required=commission is not None and commission != 0
        )
        if side is not None and quantity is not None and proceeds is not None:
            sign = 1 if side == "buy" else -1
            if quantity * sign <= 0:
                rec.fail(RowErrorCode.SIGN_MISMATCH, "quantity")
            elif proceeds * sign > 0:
                rec.fail(RowErrorCode.SIGN_MISMATCH, "proceeds")
        if price is not None and price < 0:
            rec.fail(RowErrorCode.SIGN_MISMATCH, "tradePrice")
        if rec.errors:
            return
        assert key is not None and trade_id is not None and side is not None  # noqa: S101
        assert trade_date is not None and quantity is not None  # noqa: S101
        assert price is not None and proceeds is not None and currency is not None  # noqa: S101
        event = BrokerTradeEvent(
            row_number=rec.row_number,
            account_alias=alias,
            external_id=trade_id,
            execution_id=exec_id,
            instrument_key=key,
            side=side,
            trade_date=trade_date,
            settle_date=settle_date,
            quantity=quantity,
            price=price,
            currency=currency,
            proceeds=proceeds,
            commission=commission,
            commission_currency=commission_currency,
            asset_category=category,
        )
        seen = self.trade_ids.get((alias, trade_id))
        if seen is None:
            self.trade_ids[(alias, trade_id)] = (rec.row_number, event)
            self.events.append(event)
        elif _same(seen[1], event):
            self.issues.append(
                ImportIssue(
                    code="duplicate_execution",
                    section=rec.section,
                    row_numbers=(seen[0], rec.row_number),
                    message="The execution repeats an earlier trade ID; the repeat was dropped.",
                )
            )
        else:
            rec.fail(RowErrorCode.CONFLICTING_DUPLICATE, "tradeID")

    def _cash(self, rec: _Record, alias: str) -> None:
        type_raw = rec.raw("type")
        mapped = CASH_TYPE_MAP.get(type_raw or "")
        if type_raw is None:
            rec.fail(RowErrorCode.MISSING_VALUE, "type")
            return
        if mapped is None:
            rec.fail(RowErrorCode.UNSUPPORTED_TYPE, "type")
            return
        currency = self._currency(rec)
        booked = rec.get("dateTime", _parse_date)
        if booked is None and rec.raw("dateTime") is None:
            booked = rec.get("reportDate", _parse_date, required=True)
        settle = rec.get("settleDate", _parse_date)
        amount = rec.get("amount", _parse_money, required=True)
        transaction_id = rec.get("transactionID", _parse_id)
        description = rec.text("description") or ""
        key = self.instruments.add(rec, currency) if rec.raw("conid") is not None else None
        if amount is not None and amount == 0:
            rec.fail(RowErrorCode.ZERO_AMOUNT, "amount")
        kind: BrokerCashKind | None = None
        if amount is not None and amount != 0:
            if mapped == "deposit_or_withdrawal":
                kind = "deposit" if amount > 0 else "withdrawal"
            else:
                kind = mapped
                expected = _EXPECTED_SIGN.get(kind)
                # Reversals of dividends/withholding exist (opposite sign) and are kept;
                # deposits/withdrawals are split by sign. Only kinds with one direction
                # (fees paid) are checked here.
                if expected is not None and (amount > 0) != (expected > 0):
                    rec.fail(RowErrorCode.SIGN_MISMATCH, "amount")
        if rec.errors:
            return
        assert kind is not None and amount is not None and currency is not None  # noqa: S101
        assert booked is not None  # noqa: S101
        event = BrokerCashEvent(
            row_number=rec.row_number,
            account_alias=alias,
            kind=kind,
            booked_date=booked,
            settle_date=settle,
            amount=amount,
            currency=currency,
            description=description,
            external_id=transaction_id,
            instrument_key=key,
        )
        if transaction_id is not None:
            seen = self.cash_ids.get((alias, transaction_id))
            if seen is not None:
                if _same(seen[1], event):
                    self.issues.append(
                        ImportIssue(
                            code="duplicate_cash_transaction",
                            section=rec.section,
                            row_numbers=(seen[0], rec.row_number),
                            message="The cash transaction repeats an earlier transaction ID; "
                            "the repeat was dropped.",
                        )
                    )
                else:
                    rec.fail(RowErrorCode.CONFLICTING_DUPLICATE, "transactionID")
                return
            self.cash_ids[(alias, transaction_id)] = (rec.row_number, event)
        else:
            content = (alias, kind, booked, amount, currency, description, key)
            first = self.cash_no_id.get(content)
            if first is None:
                self.cash_no_id[content] = rec.row_number
            else:
                self.issues.append(
                    ImportIssue(
                        code="duplicate_candidate",
                        section=rec.section,
                        row_numbers=(first, rec.row_number),
                        message="Identical cash transaction without an ID; both were kept "
                        "and need review.",
                    )
                )
        self.events.append(event)
        self.cash_events.append(event)

    def _position(self, rec: _Record, alias: str) -> None:
        category = rec.raw("assetCategory")
        if category not in SUPPORTED_ASSET_CATEGORIES:
            rec.fail(RowErrorCode.UNSUPPORTED_TYPE, "assetCategory")
            return
        currency = self._currency(rec)
        key = self.instruments.add(rec, currency)
        as_of = rec.get("reportDate", _parse_date, required=True)
        quantity = rec.get("position", _parse_quantity, required=True)
        price = rec.get("markPrice", _parse_quantity)
        value = rec.get("positionValue", _parse_money)
        basis = rec.get("costBasisMoney", _parse_money)
        if rec.errors:
            return
        assert key is not None and as_of is not None  # noqa: S101
        assert quantity is not None and currency is not None  # noqa: S101
        self.positions.append(
            PositionSnapshot(
                row_number=rec.row_number,
                account_alias=alias,
                instrument_key=key,
                as_of=as_of,
                quantity=quantity,
                currency=currency,
                reported_price=price,
                reported_market_value=value,
                reported_cost_basis=basis,
            )
        )

    def _cash_report(self, rec: _Record, alias: str) -> None:
        if rec.raw("currency") == "BASE_SUMMARY":
            return
        currency = self._currency(rec)
        start = rec.get("fromDate", _parse_date)
        end = rec.get("toDate", _parse_date)
        opening = rec.get("startingCash", _parse_money)
        closing = rec.get("endingCash", _parse_money)
        totals = {name: rec.get(name, _parse_money) for name in CASH_REPORT_TOTALS}
        if rec.errors or currency is None:
            return
        for kind, as_of, amount in (("opening", start, opening), ("closing", end, closing)):
            if amount is not None:
                self.balances.append(
                    BalanceSnapshot(
                        kind=kind,  # type: ignore[arg-type]
                        as_of=as_of,
                        amount=amount,
                        currency=currency,
                        row_number=rec.row_number,
                        account_alias=alias,
                    )
                )
        for name, total in totals.items():
            if total is not None:
                self.reported_totals[(alias, currency, name)] = (rec.row_number, total)

    def _corporate_action(self, rec: _Record, alias: str) -> None:
        currency = self._currency(rec, required=False)
        key = self.instruments.add(rec, currency) if rec.raw("conid") is not None else None
        report_date = rec.get("reportDate", _parse_date)
        if report_date is None and rec.raw("reportDate") is None:
            report_date = rec.get("dateTime", _parse_date, required=True)
        action_type = rec.text("type", required=True)
        quantity = rec.get("quantity", _parse_quantity)
        amount = rec.get("amount", _parse_money)
        description = rec.text("actionDescription") or rec.text("description") or ""
        action_id = rec.get("actionID", _parse_id) or rec.get("transactionID", _parse_id)
        if rec.errors:
            return
        assert report_date is not None and action_type is not None  # noqa: S101
        self.events.append(
            CorporateActionEvent(
                row_number=rec.row_number,
                account_alias=alias,
                action_type=action_type,
                report_date=report_date,
                instrument_key=key,
                quantity=quantity,
                amount=amount,
                currency=currency,
                description=description,
                external_id=action_id,
            )
        )
        self.issues.append(
            ImportIssue(
                code="unsupported_corporate_action",
                section=rec.section,
                row_numbers=(rec.row_number,),
                message="Corporate actions are not supported yet: the action is not posted and "
                "derived metrics of the affected instrument are blocked.",
            )
        )

    _handlers: Final[dict[str, Callable[[_Parser, _Record, str], None]]] = {
        "Trades": _trade,
        "CashTransactions": _cash,
        "OpenPositions": _position,
        "CashReport": _cash_report,
        "CorporateActions": _corporate_action,
    }

    # -- cross-section checks ---------------------------------------------------------------
    def _check_totals(self) -> None:
        for (alias, currency, name), (row, reported) in sorted(self.reported_totals.items()):
            kinds = CASH_REPORT_TOTALS[name]
            events = [
                e
                for e in self.cash_events
                if e.account_alias == alias and e.currency == currency and e.kind in kinds
            ]
            summed = sum((e.amount for e in events), Decimal(0))
            if summed == reported:
                continue
            overlap = name in _OVERLAP_TOTALS and abs(summed) > abs(reported)
            self.issues.append(
                ImportIssue(
                    code="cross_section_overlap" if overlap else "section_total_mismatch",
                    section="CashReport",
                    row_numbers=(row, *(e.row_number for e in events)),
                    message=(
                        f"CashTransactions {name} for {currency} sum to more than the CashReport "
                        "total: a movement is probably reported twice."
                        if overlap
                        else f"CashTransactions {name} for {currency} do not match the "
                        "CashReport total."
                    ),
                )
            )


_EXPECTED_SIGN: Final[dict[BrokerCashKind, int]] = {"interest_paid": -1}


def _same(a: BrokerTradeEvent | BrokerCashEvent, b: BrokerTradeEvent | BrokerCashEvent) -> bool:
    return a.model_dump(exclude={"row_number"}) == b.model_dump(exclude={"row_number"})
