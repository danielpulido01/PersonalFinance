import json
import logging

import pytest
from fastapi.testclient import TestClient

from app.core.logging import JsonFormatter, request_id_var


def test_json_formatter_includes_request_id_and_extras() -> None:
    token = request_id_var.set("req-log-0001")
    try:
        record = logging.makeLogRecord({"msg": "hello", "levelname": "INFO", "name": "t"})
        from app.core.logging import _ContextFilter

        _ContextFilter().filter(record)
        record.count = 3
        payload = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert payload["message"] == "hello"
    assert payload["request_id"] == "req-log-0001"
    assert payload["count"] == 3


def test_access_log_omits_query_string(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="app.access"):
        client.get("/api/v1/health", params={"token": "s3cr3t-value"})
    records = [r for r in caplog.records if r.name == "app.access"]
    assert records
    assert records[-1].path == "/api/v1/health"  # type: ignore[attr-defined]
    assert records[-1].status == 200  # type: ignore[attr-defined]
    assert all("s3cr3t" not in str(r.__dict__) for r in records)
