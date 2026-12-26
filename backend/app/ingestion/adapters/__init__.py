"""Source adapters (csv, xlsx, ibkr_xml). Adapters never post silently.

``CsvAdapter``, ``XlsxAdapter`` and ``IbkrFlexXmlAdapter`` implement
:class:`app.ingestion.contracts.ImportAdapter`.
"""

from __future__ import annotations

from app.ingestion.adapters.csv_adapter import CsvAdapter
from app.ingestion.adapters.ibkr_xml import IbkrFlexXmlAdapter
from app.ingestion.adapters.xlsx_adapter import XlsxAdapter
from app.ingestion.contracts import ImportAdapter
from app.ingestion.profiles import ProfileFormat


def adapter_for(fmt: ProfileFormat) -> ImportAdapter:
    if fmt == "csv":
        return CsvAdapter()
    if fmt == "xlsx":
        return XlsxAdapter()
    return IbkrFlexXmlAdapter()


__all__ = ["CsvAdapter", "IbkrFlexXmlAdapter", "XlsxAdapter", "adapter_for"]
