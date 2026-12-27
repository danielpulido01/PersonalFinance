"""What the FX and price CSV files have in common (blueprint 5.2). Pure: bytes -> rows to parse.

UTF-8 with an optional byte-order mark. Blank lines and lines starting with ``#`` before the
header are skipped. Cells are trimmed, and an empty cell reads as ``None``.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Final

from app.tabular.errors import FileErrorCode, ImportFileError
from app.tabular.parsing import clean_text
from app.tabular.reader import MAX_DATA_ROWS, RowReader, decode_text, header_index, read_csv_records

MAX_SOURCE_LENGTH: Final = 64


def _trim(row: Sequence[str]) -> list[str | None]:
    return [cell.strip() or None for cell in row]


def read_feed(
    data: bytes,
    *,
    delimiter: str,
    header_name: Callable[[str], str],
    required: Sequence[str],
    optional: Sequence[str],
) -> list[RowReader[str]]:
    """One reader per non-blank data row. Raises ``ImportFileError`` for an unusable file."""
    records = read_csv_records(
        decode_text(data, "utf-8-sig"), delimiter=delimiter, max_records=MAX_DATA_ROWS
    )
    start = 0
    while start < len(records) and (
        not any(_trim(records[start][1])) or records[start][1][0].lstrip().startswith("#")
    ):
        start += 1
    if start >= len(records):
        raise ImportFileError(FileErrorCode.MISSING_HEADER)
    header = records[start][1]
    index = header_index([header_name(raw) for raw in header], required=required, optional=optional)
    readers = []
    for number, row in records[start + 1 :]:
        cells = _trim(row)
        if not any(cells):
            continue
        reader = RowReader(number, cells, index)
        if any(cells[len(header) :]):  # a trailing separator adds only blank cells
            reader.fail(None, "extra_cells")
        readers.append(reader)
    return readers


def text_parser(max_length: int) -> Callable[[str], str]:
    def parse(raw: str) -> str:
        return clean_text(raw, max_length=max_length)

    return parse
