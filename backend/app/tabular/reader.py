"""CSV text -> records, header names -> positions, and cells -> values with row errors."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from app.tabular.errors import FileErrorCode, ImportFileError, RowErrorCode

MAX_DATA_ROWS: Final = 100_000
MAX_COLUMNS: Final = 256
MAX_CELL_CHARS: Final = 10_000

ZIP_SIGNATURE: Final = b"PK\x03\x04"
OLE_SIGNATURE: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # legacy .xls / encrypted OOXML
_BINARY_SIGNATURES: Final = (
    ZIP_SIGNATURE,
    b"PK\x05\x06",
    OLE_SIGNATURE,
    b"%PDF",
    b"MZ",
    b"\x1f\x8b",
    b"\x7fELF",
    b"\x89PNG",
    b"\xff\xd8\xff",
    b"Rar!",
    b"7z\xbc\xaf",
)


def check_text_content(data: bytes) -> None:
    """Refuse empty content and binary content posing as text."""
    if not data:
        raise ImportFileError(FileErrorCode.EMPTY_FILE)
    if any(data.startswith(sig) for sig in _BINARY_SIGNATURES):
        raise ImportFileError(FileErrorCode.SIGNATURE_MISMATCH)
    if b"\x00" in data:
        raise ImportFileError(FileErrorCode.BINARY_CONTENT)


def decode_text(data: bytes, encoding: str) -> str:
    """Decode strictly (no replacement characters) after refusing binary content."""
    check_text_content(data)
    try:
        return data.decode(encoding, errors="strict")
    except UnicodeDecodeError as exc:
        raise ImportFileError(FileErrorCode.INVALID_ENCODING) from exc


def read_csv_records(text: str, *, delimiter: str, max_records: int) -> list[tuple[int, list[str]]]:
    """``(1-based record number, cells)`` of the whole file, within the size limits."""
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    records: list[tuple[int, list[str]]] = []
    try:
        for number, row in enumerate(reader, start=1):
            if number > max_records:
                raise ImportFileError(FileErrorCode.TOO_MANY_ROWS)
            if len(row) > MAX_COLUMNS:
                raise ImportFileError(FileErrorCode.TOO_MANY_COLUMNS)
            if any(len(value) > MAX_CELL_CHARS for value in row):
                raise ImportFileError(FileErrorCode.CELL_TOO_LARGE)
            records.append((number, row))
    except csv.Error as exc:
        raise ImportFileError(FileErrorCode.MALFORMED_CSV) from exc
    return records


def header_index(
    names: Sequence[str | None], *, required: Sequence[str], optional: Sequence[str] = ()
) -> dict[str, int]:
    """Position of each known column. ``names`` are already normalized by the importer.

    Unknown names are ignored. A known name that appears twice, or a required one that does not
    appear, rejects the file; missing names are listed in the order of ``required``.
    """
    known = {*required, *optional}
    index: dict[str, int] = {}
    for position, name in enumerate(names):
        if name is None or name not in known:
            continue
        if name in index:
            raise ImportFileError(FileErrorCode.DUPLICATE_COLUMNS, name)
        index[name] = position
    missing = [name for name in required if name not in index]
    if missing:
        raise ImportFileError(FileErrorCode.MISSING_COLUMNS, ", ".join(missing))
    return index


@dataclass(frozen=True, slots=True)
class RowIssue:
    """One invalid value: record number, column (``None``: the whole row) and error code."""

    row: int
    column: str | None
    code: str


class RowReader[C]:
    """Reads the cells of one record by column name and collects every error."""

    def __init__(self, number: int, cells: Sequence[C | None], index: Mapping[str, int]) -> None:
        self.number = number
        self.errors: list[RowIssue] = []
        self._cells = cells
        self._index = index

    def cell(self, column: str) -> C | None:
        position = self._index.get(column)
        return None if position is None or position >= len(self._cells) else self._cells[position]

    def fail(self, column: str | None, code: str) -> None:
        self.errors.append(RowIssue(self.number, column, code))

    def parse[T](
        self, column: str, parser: Callable[[C], T | None], *, required: bool = True
    ) -> T | None:
        """The parsed cell, or ``None`` when it is blank or invalid.

        A parser returns ``None`` for a cell it considers blank, and rejects one by raising a
        ``ValueError`` whose text is the error code (``CellError`` and ``MoneyError`` do).
        """
        raw = self.cell(column)
        try:
            value = None if raw is None else parser(raw)
        except ValueError as exc:
            self.fail(column, str(exc) or RowErrorCode.INVALID_VALUE.value)
            return None
        if value is None and required:
            self.fail(column, RowErrorCode.MISSING_VALUE.value)
        return value
