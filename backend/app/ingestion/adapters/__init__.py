"""Source adapters (csv, xlsx, ibkr_xml). Adapters never post silently.

``CsvAdapter`` and ``XlsxAdapter`` implement :class:`app.ingestion.contracts.ImportAdapter`.
TODO(WI-13): IBKR Flex XML adapter.
"""

from __future__ import annotations

from app.ingestion.adapters.csv_adapter import CsvAdapter
from app.ingestion.adapters.xlsx_adapter import XlsxAdapter
from app.ingestion.contracts import ImportAdapter
from app.ingestion.profiles import ImportFormat


def adapter_for(fmt: ImportFormat) -> ImportAdapter:
    return CsvAdapter() if fmt == "csv" else XlsxAdapter()


__all__ = ["CsvAdapter", "XlsxAdapter", "adapter_for"]
