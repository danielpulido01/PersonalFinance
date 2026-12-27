"""Broker rows and counters stored before issue #53 are still written and read the same way.

``stored_broker_batch.json`` (SYNTHETIC) was written by the code before the change. The staged
rows and ``counters["broker"]`` live in databases as JSON, so they must keep loading, and a file
parsed today must give the same JSON and the same fingerprints.
"""

from __future__ import annotations

import io
import uuid

from app.ingestion.adapters import IbkrFlexXmlAdapter
from app.ingestion.broker_staging import (
    broker_fingerprint,
    broker_snapshot,
    event_from_row,
    staged_broker_rows,
)
from app.ingestion.examples import IBKR_FLEX, ibkr_flex_ref
from app.ingestion.models import ImportBatch, StagedRow
from tests.support import ibkr_fixtures as fx

STORED = fx.stored_batch()


def test_a_parsed_report_is_stored_as_before() -> None:
    result = IbkrFlexXmlAdapter().parse(io.BytesIO(fx.stored_report()), ibkr_flex_ref())
    batch = ImportBatch(id=uuid.uuid4(), workspace_id=uuid.uuid4())
    rows = staged_broker_rows(batch, result, "synthetic")
    assert [
        {
            "row_number": r.row_number,
            "external_id": r.external_id,
            "fingerprint": r.fingerprint,
            "normalized": r.normalized,
        }
        for r in rows
    ] == STORED["rows"]
    assert broker_snapshot(result, IBKR_FLEX.required_sections) == STORED["counters"]


def test_stored_rows_load_as_the_event_they_were_written_from() -> None:
    types = set()
    for stored in STORED["rows"]:
        row = StagedRow(row_number=stored["row_number"], normalized=stored["normalized"])
        event = event_from_row(row)
        types.add(event.event_type)
        assert event.model_dump(mode="json") == stored["normalized"]["broker"]
        assert broker_fingerprint(event) == stored["fingerprint"]
    assert types == {"broker_trade", "broker_cash", "corporate_action"}
