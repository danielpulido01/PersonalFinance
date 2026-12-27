"""CSV statement adapter: bytes + profile -> :class:`ImportResult`.

Decodes strictly with the profile's encoding (no replacement characters), refuses binary
content, bounds rows/columns/cell size and hands ``(row_number, cells)`` records to the shared
:class:`~app.ingestion.tabular.TabularMapper`. ``row_number`` is the 1-based CSV record number.
"""

from __future__ import annotations

from typing import BinaryIO, Final

from app.ingestion.contracts import ImportResult
from app.ingestion.file_validation import DEFAULT_MAX_FILE_BYTES, read_bounded
from app.ingestion.profiles import ImportProfileRef
from app.ingestion.tabular import TabularMapper
from app.tabular.errors import FileErrorCode, ImportFileError
from app.tabular.reader import MAX_DATA_ROWS, decode_text, read_csv_records

ADAPTER_NAME: Final = "csv"
ADAPTER_VERSION: Final = "1.0.0"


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
        text = decode_text(data, config.encoding)
        if text.startswith("\ufeff"):  # BOM under a non-sig encoding: drop it explicitly
            text = text[1:]
        max_records = MAX_DATA_ROWS + config.header_skip_rows + config.footer_skip_rows + 1
        records = read_csv_records(text, delimiter=config.delimiter, max_records=max_records)
        return TabularMapper(profile).map(
            records, adapter=self.name, adapter_version=self.version, file_sha256=sha256
        )
