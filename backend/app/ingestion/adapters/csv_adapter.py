"""CSV statement adapter: bytes + profile -> :class:`ImportResult`.

Decodes strictly with the profile's encoding (no replacement characters), refuses binary
content, bounds rows/columns/cell size and hands ``(row_number, cells)`` records to the shared
:class:`~app.ingestion.tabular.TabularMapper`. ``row_number`` is the 1-based CSV record number.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from typing import BinaryIO, Final

from app.ingestion.contracts import ImportResult
from app.ingestion.errors import FileErrorCode, ImportFileError
from app.ingestion.file_validation import DEFAULT_MAX_FILE_BYTES, check_signature, read_bounded
from app.ingestion.profiles import ImportProfileRef
from app.ingestion.tabular import (
    MAX_CELL_CHARS,
    MAX_COLUMNS,
    MAX_DATA_ROWS,
    Cell,
    Record,
    TabularMapper,
)

ADAPTER_NAME: Final = "csv"
ADAPTER_VERSION: Final = "1.0.0"


def _records(text: str, delimiter: str, max_records: int) -> Iterator[Record]:
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    number = 0
    try:
        for row in reader:
            number += 1
            if number > max_records:
                raise ImportFileError(FileErrorCode.TOO_MANY_ROWS)
            if len(row) > MAX_COLUMNS:
                raise ImportFileError(FileErrorCode.TOO_MANY_COLUMNS)
            if any(len(value) > MAX_CELL_CHARS for value in row):
                raise ImportFileError(FileErrorCode.CELL_TOO_LARGE)
            cells: list[Cell] = [value if value != "" else None for value in row]
            yield number, cells
    except csv.Error as exc:
        raise ImportFileError(FileErrorCode.MALFORMED_CSV) from exc


class CsvAdapter:
    name: str = ADAPTER_NAME
    version: str = ADAPTER_VERSION

    def __init__(self, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> None:
        self.max_bytes = max_bytes

    def parse(self, file: BinaryIO, profile: ImportProfileRef) -> ImportResult:
        config = profile.configuration
        if config.format != "csv":
            raise ImportFileError(FileErrorCode.FORMAT_PROFILE_MISMATCH)
        data, sha256 = read_bounded(file, self.max_bytes)
        check_signature(data, "csv")
        try:
            text = data.decode(config.encoding, errors="strict")
        except UnicodeDecodeError as exc:
            raise ImportFileError(FileErrorCode.INVALID_ENCODING) from exc
        if text.startswith("\ufeff"):  # BOM under a non-sig encoding: drop it explicitly
            text = text[1:]
        max_records = MAX_DATA_ROWS + config.header_skip_rows + config.footer_skip_rows + 1
        records = list(_records(text, config.delimiter, max_records))
        return TabularMapper(profile).map(
            records, adapter=self.name, adapter_version=self.version, file_sha256=sha256
        )
