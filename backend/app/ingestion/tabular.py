"""Format-independent mapping of tabular rows to typed events.

CSV and XLSX adapters only turn their file into ``(row_number, cells)`` records; everything else
(header lookup, statement preamble, locale parsing, sign rules, row errors) happens here once.
That is what guarantees both formats map to the *same* typed staging events.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Final, Literal

from app.ingestion.contracts import (
    BalanceSnapshot,
    CashTransactionEvent,
    ImportManifest,
    ImportResult,
    RowError,
    StatementMetadata,
)
from app.ingestion.profiles import ImportProfileConfig, ImportProfileRef
from app.tabular.errors import (
    ROW_ERROR_MESSAGES,
    CellError,
    FileErrorCode,
    ImportFileError,
    RowErrorCode,
)
from app.tabular.parsing import (
    check_money,
    clean_text,
    date_from_cell,
    decimal_from_number,
    parse_currency,
    parse_date_text,
    parse_decimal_text,
    strip_text,
)
from app.tabular.reader import RowIssue, RowReader, header_index


class MissingCachedValue:
    """Marker for an XLSX formula cell whose cached (computed) value was never saved."""

    _instance: MissingCachedValue | None = None

    def __new__(cls) -> MissingCachedValue:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "MISSING_CACHED_VALUE"


MISSING_CACHED_VALUE: Final = MissingCachedValue()

Cell = str | int | float | Decimal | date | datetime | MissingCachedValue | None
Record = tuple[int, Sequence[Cell]]
_StatementKind = Literal["opening", "closing"]


def is_blank(cell: Cell) -> bool:
    return cell is None or (isinstance(cell, str) and not strip_text(cell))


def _parse_cell[T](cell: Cell, *, text: Callable[[str], T], other: Callable[[Cell], T]) -> T | None:
    """``None`` for blank cells; formula cells without a cached value are errors."""
    if isinstance(cell, MissingCachedValue):
        raise CellError(RowErrorCode.FORMULA_WITHOUT_CACHED_VALUE)
    if is_blank(cell):
        return None
    if isinstance(cell, str):
        return text(cell)
    return other(cell)


def _number_other(cell: Cell) -> Decimal:
    if isinstance(cell, int | float | Decimal) and not isinstance(cell, bool):
        return decimal_from_number(cell)
    raise CellError(RowErrorCode.UNEXPECTED_CELL_TYPE)


def _date_other(cell: Cell) -> date:
    if isinstance(cell, date):  # datetime is a date subclass
        return date_from_cell(cell)
    raise CellError(RowErrorCode.UNEXPECTED_CELL_TYPE)


def _text_other(cell: Cell) -> str:
    if isinstance(cell, int) and not isinstance(cell, bool):
        return str(cell)  # e.g. a numeric reference stored as a number in XLSX
    raise CellError(RowErrorCode.UNEXPECTED_CELL_TYPE)


def _currency_other(cell: Cell) -> str:
    raise CellError(RowErrorCode.UNEXPECTED_CELL_TYPE)


def _row_errors(issues: Iterable[RowIssue]) -> list[RowError]:
    out = []
    for issue in issues:
        code = RowErrorCode(issue.code)
        out.append(
            RowError(
                row_number=issue.row,
                code=code,
                column=issue.column,
                message=ROW_ERROR_MESSAGES[code],
            )
        )
    return out


def _optional[T](
    reader: RowReader[Cell], column: str | None, parser: Callable[[Cell], T | None]
) -> T | None:
    """A cell that may be blank, in a column the profile may not map."""
    return None if column is None else reader.parse(column, parser, required=False)


class TabularMapper:
    def __init__(self, profile: ImportProfileRef) -> None:
        self.profile = profile
        config = profile.configuration
        if not isinstance(config, ImportProfileConfig):
            raise ImportFileError(FileErrorCode.FORMAT_PROFILE_MISMATCH)
        self.config: ImportProfileConfig = config

    # -- cell parsers bound to the profile ------------------------------------------------
    def _amount(self, cell: Cell) -> Decimal | None:
        value = _parse_cell(
            cell,
            text=lambda s: parse_decimal_text(s, self.config.number_format),
            other=_number_other,
        )
        return None if value is None else check_money(value)

    def _date(self, cell: Cell) -> date | None:
        return _parse_cell(
            cell, text=lambda s: parse_date_text(s, self.config.date_formats), other=_date_other
        )

    def _text(self, cell: Cell) -> str | None:
        value = _parse_cell(cell, text=clean_text, other=_text_other)
        return value or None

    # -- structure ------------------------------------------------------------------------
    def _header_index(self, header: Sequence[Cell]) -> dict[str, int]:
        names: list[str | None] = []
        for cell in header:
            if isinstance(cell, str):
                names.append(strip_text(cell))
            elif cell is None or isinstance(cell, MissingCachedValue):
                names.append(None)
            else:
                names.append(str(cell))
        return header_index(names, required=sorted(self.config.columns.mapped().values()))

    def map(
        self,
        records: Iterable[Record],
        *,
        adapter: str,
        adapter_version: str,
        file_sha256: str,
        sheet_name: str | None = None,
    ) -> ImportResult:
        rows = list(records)
        # Trailing blank records (e.g. final newlines, empty sheet rows) are not footer rows.
        while rows and all(is_blank(c) for c in rows[-1][1]):
            rows.pop()
        cfg = self.config
        if len(rows) <= cfg.header_skip_rows:
            raise ImportFileError(FileErrorCode.MISSING_HEADER)
        preamble = rows[: cfg.header_skip_rows]
        _, header = rows[cfg.header_skip_rows]
        if all(is_blank(c) for c in header):
            raise ImportFileError(FileErrorCode.MISSING_HEADER)
        index = self._header_index(header)
        width = len(header)
        while width and is_blank(header[width - 1]):
            width -= 1
        data = rows[cfg.header_skip_rows + 1 :]
        if cfg.footer_skip_rows:
            data = data[: max(len(data) - cfg.footer_skip_rows, 0)]

        errors: list[RowError] = []
        metadata, statement_snapshots = self._preamble(preamble, errors)
        events: list[CashTransactionEvent] = []
        snapshots: list[BalanceSnapshot] = []
        row_count = 0
        error_rows: set[int] = set()
        for row_number, cells in data:
            if all(is_blank(c) for c in cells):
                continue
            row_count += 1
            reader = RowReader(row_number, cells, index)
            if any(not is_blank(c) for c in cells[width:]):
                reader.fail(None, RowErrorCode.EXTRA_CELLS)
            event, snapshot = self._row(reader)
            if reader.errors:
                errors.extend(_row_errors(reader.errors))
                error_rows.add(row_number)
                continue
            assert event is not None  # noqa: S101 - no errors implies an event
            events.append(event)
            if snapshot is not None:
                snapshots.append(snapshot)

        currencies = {e.currency for e in events}
        currency = cfg.fixed_currency or (currencies.pop() if len(currencies) == 1 else None)
        metadata = metadata.model_copy(update={"currency": currency, "sheet_name": sheet_name})
        if currency is not None:
            for kind, as_of, amount, number in statement_snapshots:
                snapshots.insert(
                    0 if kind == "opening" else len(snapshots),
                    BalanceSnapshot(
                        kind=kind, as_of=as_of, amount=amount, currency=currency, row_number=number
                    ),
                )
        manifest = ImportManifest(
            adapter=adapter,
            adapter_version=adapter_version,
            file_sha256=file_sha256,
            source_scope=self.profile.scope,
            reported_period_start=metadata.period_start,
            reported_period_end=metadata.period_end,
            row_count=row_count,
            event_count=len(events),
            error_row_count=len(error_rows | {e.row_number for e in errors}),
        )
        return ImportResult(
            manifest=manifest,
            statement_metadata=metadata,
            typed_events=tuple(events),
            balance_snapshots=tuple(snapshots),
            row_errors=tuple(sorted(errors, key=lambda e: e.row_number)),
        )

    def _preamble(
        self, preamble: Sequence[Record], errors: list[RowError]
    ) -> tuple[StatementMetadata, list[tuple[_StatementKind, date | None, Decimal, int]]]:
        labels = self.config.statement_labels
        if labels is None:
            return StatementMetadata(), []
        wanted = {
            label.casefold(): key
            for key, label in labels.model_dump().items()
            if isinstance(label, str)
        }
        values: dict[str, tuple[int, Cell]] = {}
        for row_number, cells in preamble:
            non_blank = [c for c in cells if not is_blank(c)]
            if len(non_blank) < 2 or not isinstance(non_blank[0], str):
                continue
            key = wanted.get(strip_text(non_blank[0]).casefold())
            if key is not None and key not in values:
                values[key] = (row_number, non_blank[1])
        found: dict[str, object] = {}
        for key, (row_number, cell) in values.items():
            try:
                found[key] = self._amount(cell) if key.endswith("balance") else self._date(cell)
            except CellError as exc:
                errors += _row_errors([RowIssue(row_number, f"statement.{key}", exc.code)])
        metadata = StatementMetadata.model_validate(found)
        snapshots: list[tuple[_StatementKind, date | None, Decimal, int]] = []
        if metadata.opening_balance is not None:
            row = values["opening_balance"][0]
            snapshots.append(("opening", metadata.period_start, metadata.opening_balance, row))
        if metadata.closing_balance is not None:
            row = values["closing_balance"][0]
            snapshots.append(("closing", metadata.period_end, metadata.closing_balance, row))
        return metadata, snapshots

    def _row(
        self, reader: RowReader[Cell]
    ) -> tuple[CashTransactionEvent | None, BalanceSnapshot | None]:
        cfg = self.config
        cols = cfg.columns
        booked = reader.parse(cols.booked_date, self._date)
        value_date = _optional(reader, cols.value_date, self._date)
        description = reader.parse(cols.description, self._text)
        reference = _optional(reader, cols.reference, self._text)
        external_id = _optional(reader, cols.external_id, self._text)
        currency = cfg.fixed_currency
        if currency is None and cols.currency is not None:
            currency = reader.parse(
                cols.currency, lambda c: _parse_cell(c, text=parse_currency, other=_currency_other)
            )
        amount = self._signed_amount(reader)
        balance = _optional(reader, cols.balance, self._amount)

        if reader.errors:
            return None, None
        assert booked is not None and description is not None  # noqa: S101
        assert amount is not None and currency is not None  # noqa: S101
        raw = reader.cell(cols.description)
        original = raw if isinstance(raw, str) else str(raw)
        event = CashTransactionEvent(
            row_number=reader.number,
            booked_date=booked,
            value_date=value_date,
            amount=amount,
            currency=currency,
            description=description,
            original_description=original,
            reference=reference,
            external_id=external_id,
        )
        snapshot = None
        if balance is not None:
            snapshot = BalanceSnapshot(
                kind="running",
                as_of=booked,
                amount=balance,
                currency=currency,
                row_number=reader.number,
            )
        return event, snapshot

    def _signed_amount(self, reader: RowReader[Cell]) -> Decimal | None:
        cfg = self.config
        cols = cfg.columns
        column: str | None
        if cfg.amount_mode == "single":
            column = cols.amount
            assert column is not None  # noqa: S101 - the profile validates its columns
            amount = reader.parse(column, self._amount)
        else:
            debit = _optional(reader, cols.debit, self._amount)
            credit = _optional(reader, cols.credit, self._amount)
            if reader.errors and (debit is None and credit is None):
                return None
            for value, name in ((debit, cols.debit), (credit, cols.credit)):
                if value is not None and value < 0:
                    reader.fail(name, RowErrorCode.NEGATIVE_SPLIT_AMOUNT)
                    return None
            # A zero in the unused column is common ("0,00"); two non-zero values are not.
            debit_set = debit is not None and not debit.is_zero()
            credit_set = credit is not None and not credit.is_zero()
            column = cols.debit if debit_set else cols.credit
            if debit_set and credit_set:
                reader.fail(None, RowErrorCode.AMBIGUOUS_DEBIT_CREDIT)
                return None
            if debit is None and credit is None:
                reader.fail(f"{cols.debit}|{cols.credit}", RowErrorCode.MISSING_VALUE)
                return None
            if debit_set and debit is not None:
                amount = -debit
            elif credit_set and credit is not None:
                amount = credit
            else:  # only zeros: reported below as zero_amount
                amount = Decimal(0)
        if amount is None:
            return None
        if amount.is_zero():
            reader.fail(column, RowErrorCode.ZERO_AMOUNT)
            return None
        return -amount if cfg.sign_rule == "positive_is_outflow" else amount


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
