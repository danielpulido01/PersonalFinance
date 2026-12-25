import json
import logging
import logging.config
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from uvicorn.config import LOGGING_CONFIG

from app.core.logging import JsonFormatter, configure_logging, request_id_var
from app.core.middleware import UNMATCHED_ROUTE
from app.main import create_app

SECRET = "SECRET-ACCT-998877"
_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """Snapshot and restore the root and uvicorn loggers touched by configure_logging."""
    names = ("", *_UVICORN_LOGGERS)
    saved = {
        name: (
            list(lg.handlers),
            lg.level,
            lg.propagate,
            lg.disabled,
        )
        for name in names
        for lg in [logging.getLogger(name)]
    }
    yield
    for name, (handlers, level, propagate, disabled) in saved.items():
        lg = logging.getLogger(name)
        lg.handlers[:] = handlers
        lg.setLevel(level)
        lg.propagate = propagate
        lg.disabled = disabled


def _raise_and_log_like_uvicorn() -> None:
    # uvicorn's protocol handlers do exactly this for exceptions re-raised by Starlette's
    # ServerErrorMiddleware after the sanitized 500 handler has responded.
    try:
        raise RuntimeError(f"bound parameters: account={SECRET} amount=4242.00")
    except RuntimeError as exc:
        logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=exc)


@pytest.mark.parametrize("json_output", [True, False])
def test_uvicorn_error_logs_exception_type_only(
    restore_logging: None, capsys: pytest.CaptureFixture[str], json_output: bool
) -> None:
    # Reproduce the server: uvicorn applies its default dictConfig, then calls the factory.
    logging.config.dictConfig(LOGGING_CONFIG)
    configure_logging("INFO", json_output=json_output)

    _raise_and_log_like_uvicorn()

    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "Exception in ASGI application" in output
    assert "RuntimeError" in output
    assert SECRET not in output
    assert "4242.00" not in output
    assert "Traceback" not in output
    for name in ("uvicorn", "uvicorn.error"):
        assert logging.getLogger(name).handlers == []
        assert logging.getLogger(name).propagate is True
    if json_output:
        lines = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
        record = next(r for r in lines if r["logger"] == "uvicorn.error")
        assert record["exc_type"] == "RuntimeError"


def test_create_app_takes_over_uvicorn_loggers(
    restore_logging: None, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.core.config import Settings

    logging.config.dictConfig(LOGGING_CONFIG)
    create_app(Settings(_env_file=None, log_level="INFO"))  # type: ignore[call-arg]

    _raise_and_log_like_uvicorn()

    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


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


def test_access_log_uses_route_template_not_raw_path(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    @client.app.get("/api/v1/_test/items/{item_id}")  # type: ignore[attr-defined]
    def item(item_id: str) -> dict[str, str]:
        return {"ok": "yes"}

    with caplog.at_level(logging.INFO, logger="app.access"):
        assert client.get(f"/api/v1/_test/items/{SECRET}").status_code == 200
        assert client.get(f"/api/v1/no-such-route/{SECRET}").status_code == 404
    records = [r for r in caplog.records if r.name == "app.access"]
    assert [r.path for r in records[-2:]] == [  # type: ignore[attr-defined]
        "/api/v1/_test/items/{item_id}",
        UNMATCHED_ROUTE,
    ]
    assert all(SECRET not in str(r.__dict__) for r in records)


def test_access_log_route_template_keeps_included_router_prefix(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from fastapi import APIRouter, FastAPI

    from app.core.middleware import RequestContextMiddleware

    feature = APIRouter(prefix="/accounts")

    @feature.get("/{account_id}/transactions/{txn_id}")
    def txn(account_id: str, txn_id: int) -> dict[str, str]:
        return {"ok": "yes"}

    versioned = APIRouter(prefix="/api/v1")
    versioned.include_router(feature)
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.include_router(versioned)

    with caplog.at_level(logging.INFO, logger="app.access"), TestClient(app) as client:
        assert client.get(f"/api/v1/accounts/{SECRET}/transactions/42").status_code == 200
    record = [r for r in caplog.records if r.name == "app.access"][-1]
    assert record.path == "/api/v1/accounts/{account_id}/transactions/{txn_id}"  # type: ignore[attr-defined]
    assert SECRET not in str(record.__dict__)
