"""Source adapters (csv, xlsx, ibkr_xml). Adapters never post silently.

``CsvAdapter``, ``XlsxAdapter`` and ``IbkrFlexXmlAdapter`` implement
:class:`app.ingestion.contracts.ImportAdapter`.
"""

from __future__ import annotations

from app.ingestion.adapters.csv_adapter import CsvAdapter
from app.ingestion.adapters.ibkr_xml import IbkrFlexXmlAdapter
from app.ingestion.adapters.xlsx_adapter import XlsxAdapter
from app.ingestion.contracts import ImportAdapter
from app.ingestion.file_validation import DEFAULT_MAX_FILE_BYTES
from app.ingestion.profiles import ProfileFormat


def adapter_for(fmt: ProfileFormat, *, max_bytes: int = DEFAULT_MAX_FILE_BYTES) -> ImportAdapter:
    if fmt == "csv":
        return CsvAdapter(max_bytes=max_bytes)
    if fmt == "xlsx":
        return XlsxAdapter(max_bytes=max_bytes)
    return IbkrFlexXmlAdapter(max_bytes=max_bytes)


__all__ = ["CsvAdapter", "IbkrFlexXmlAdapter", "XlsxAdapter", "adapter_for"]
