"""XLSX statement adapter: bytes + profile -> :class:`ImportResult`.

Safety (blueprint section 4, steps 1 and 3):

* the archive is inspected first (:func:`inspect_xlsx_archive`): macro/VBA parts, encrypted
  members and excessive decompressed size are rejected before openpyxl parses anything;
* openpyxl runs ``read_only=True`` (streaming) and ``data_only=True`` (cached values; formulas
  are never evaluated). A second streaming pass with ``data_only=False`` identifies formula
  cells so a formula *without* a cached value is a row error instead of a silent blank;
* declared sheet dimensions are ignored (``reset_dimensions``) and rows/columns are bounded
  while streaming, so a forged ``<dimension>`` cannot force huge padding;
* XML is parsed with ``defusedxml`` (openpyxl uses it when installed).

``row_number`` is the spreadsheet row number.
"""

from __future__ import annotations

import io
import warnings
import zipfile
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from typing import Any, BinaryIO, Final

import openpyxl
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

from app.ingestion.contracts import ImportResult
from app.ingestion.file_validation import (
    DEFAULT_ARCHIVE_LIMITS,
    DEFAULT_MAX_FILE_BYTES,
    ArchiveLimits,
    check_signature,
    inspect_xlsx_archive,
    read_bounded,
)
from app.ingestion.profiles import ImportProfileRef
from app.ingestion.tabular import (
    MISSING_CACHED_VALUE,
    Cell,
    Record,
    TabularMapper,
)
from app.tabular.errors import FileErrorCode, ImportFileError
from app.tabular.reader import MAX_CELL_CHARS, MAX_COLUMNS, MAX_DATA_ROWS

ADAPTER_NAME: Final = "xlsx"
ADAPTER_VERSION: Final = "1.0.0"

if not openpyxl.DEFUSEDXML:  # pragma: no cover - defusedxml is a hard dependency
    raise RuntimeError("defusedxml must be installed for safe XLSX parsing")


def _load(data: bytes, *, data_only: bool) -> Any:
    try:
        with warnings.catch_warnings():
            # openpyxl warns about unsupported extensions/styles; those are not our concern.
            warnings.simplefilter("ignore")
            return openpyxl.load_workbook(
                io.BytesIO(data), read_only=True, data_only=data_only, keep_links=False
            )
    except (zipfile.BadZipFile, KeyError, ValueError, TypeError, OSError) as exc:
        raise ImportFileError(FileErrorCode.ARCHIVE_INVALID) from exc
    except Exception as exc:  # defusedxml / parser errors on hostile XML
        raise ImportFileError(FileErrorCode.ARCHIVE_INVALID) from exc


def _sheet(workbook: Any, name: str | None) -> ReadOnlyWorksheet:
    if name is None:
        sheet = workbook.worksheets[0] if workbook.worksheets else None
    else:
        sheet = workbook[name] if name in workbook.sheetnames else None
    if not isinstance(sheet, ReadOnlyWorksheet):
        raise ImportFileError(FileErrorCode.SHEET_NOT_FOUND)
    sheet.reset_dimensions()
    return sheet


def _convert(value: object) -> Cell:
    """Keep native spreadsheet types; anything else (times, durations, booleans) becomes text
    so the mapper reports a typed row error instead of guessing."""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, str):
        if len(value) > MAX_CELL_CHARS:
            raise ImportFileError(FileErrorCode.CELL_TOO_LARGE)
        return value
    if value is None or isinstance(value, int | float | Decimal | datetime | date):
        return value
    return str(value)


def _records(
    values_ws: ReadOnlyWorksheet, formula_ws: ReadOnlyWorksheet, max_rows: int
) -> Iterator[Record]:
    # No max_col: a row's width is its last real cell (<= 16384 by the XLSX format), and the
    # first over-wide row aborts the parse, so the padding cost is bounded.
    values_rows = values_ws.iter_rows()
    formula_rows = formula_ws.iter_rows()
    for number, (values_row, formula_row) in enumerate(
        zip(values_rows, formula_rows, strict=False), start=1
    ):
        if number > max_rows:
            raise ImportFileError(FileErrorCode.TOO_MANY_ROWS)
        if any(cell.value is not None for cell in values_row[MAX_COLUMNS:]):
            raise ImportFileError(FileErrorCode.TOO_MANY_COLUMNS)
        cells: list[Cell] = []
        for i, value_cell in enumerate(values_row[:MAX_COLUMNS]):
            formula_cell = formula_row[i] if i < len(formula_row) else None
            is_formula = getattr(formula_cell, "data_type", None) == "f"
            value = value_cell.value
            if is_formula and value is None:
                cells.append(MISSING_CACHED_VALUE)
            else:
                cells.append(_convert(value))
        yield number, cells


class XlsxAdapter:
    name: str = ADAPTER_NAME
    version: str = ADAPTER_VERSION

    def __init__(
        self,
        max_bytes: int = DEFAULT_MAX_FILE_BYTES,
        archive_limits: ArchiveLimits = DEFAULT_ARCHIVE_LIMITS,
    ) -> None:
        self.max_bytes = max_bytes
        self.archive_limits = archive_limits

    def parse(self, file: BinaryIO, profile: ImportProfileRef) -> ImportResult:
        config = profile.configuration
        if config.format != "xlsx":
            raise ImportFileError(FileErrorCode.FORMAT_PROFILE_MISMATCH)
        data, sha256 = read_bounded(file, self.max_bytes)
        check_signature(data, "xlsx")
        inspect_xlsx_archive(data, self.archive_limits)
        values_wb = _load(data, data_only=True)
        formula_wb = _load(data, data_only=False)
        try:
            values_ws = _sheet(values_wb, config.sheet_name)
            formula_ws = _sheet(formula_wb, values_ws.title)
            max_rows = MAX_DATA_ROWS + config.header_skip_rows + config.footer_skip_rows + 1
            try:
                records = list(_records(values_ws, formula_ws, max_rows))
            except ImportFileError:
                raise
            except Exception as exc:  # malformed sheet XML
                raise ImportFileError(FileErrorCode.ARCHIVE_INVALID) from exc
            sheet_name = values_ws.title
        finally:
            values_wb.close()
            formula_wb.close()
        return TabularMapper(profile).map(
            records,
            adapter=self.name,
            adapter_version=self.version,
            file_sha256=sha256,
            sheet_name=sheet_name,
        )
