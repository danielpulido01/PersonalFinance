"""One HTTP library: ``httpx2``. Its loggers never print the IBKR token. Synthetic, no network.

The tests alias ``httpx`` to ``httpx2`` for respx, so a leftover ``import httpx`` would work here
and fail in production, where ``httpx`` is not installed: hence the static check.
"""

from __future__ import annotations

import ast
import logging
import re
from collections.abc import Iterator
from pathlib import Path

import httpcore2
import httpx2
import pytest

from app.core.redaction import RedactionFilter
from app.ingestion.ibkr_flex_client import HTTP_LOGGERS, FlexPermanentError, IbkrFlexClient
from tests.support.ibkr_flex_ws_fixtures import BASE_URL, CREDENTIALS, FAKE_TOKEN, HOSTS

BACKEND = Path(__file__).resolve().parents[2]


def test_app_and_scripts_do_not_import_httpx() -> None:
    sources = [p for d in ("app", "scripts") for p in sorted((BACKEND / d).rglob("*.py"))]
    assert len(sources) > 50
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            assert not {n.split(".")[0] for n in names} & {"httpx", "httpcore"}, path.name


def test_every_logger_of_the_http_library_is_filtered() -> None:
    """Read from the installed packages, so a renamed or new logger fails here."""
    found: set[str] = set()
    for package in (httpx2, httpcore2):
        for path in Path(str(package.__file__)).parent.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            calls = text.count("getLogger(")
            names = re.findall(r"""getLogger\(["']([\w.]+)["']\)""", text)
            assert len(names) == calls, path.name  # no computed names this scan would miss
            found |= set(names)
    assert {"httpx2", "httpcore2.connection", "httpcore2.http11"} <= found
    assert found <= set(HTTP_LOGGERS)


class _Capture(logging.Handler):
    """Collects raw records: it has no redaction of its own, unlike the app's handler."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append((record.name, record.getMessage()))


@pytest.fixture
def http_logs() -> Iterator[_Capture]:
    """Everything the HTTP library logs; starts without filters and restores the loggers.

    Captured on each logger, without propagation: the app's root handler masks secrets too (and
    changes the record), which would hide a missing filter here.
    """
    capture = _Capture()
    loggers = [logging.getLogger(name) for name in HTTP_LOGGERS]
    saved = [(lg, lg.level, lg.propagate, list(lg.filters)) for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.DEBUG)
        lg.propagate = False
        lg.filters.clear()
        lg.addHandler(capture)
    yield capture
    for lg, level, propagate, filters in saved:
        lg.removeHandler(capture)
        lg.setLevel(level)
        lg.propagate = propagate
        lg.filters[:] = filters


def _flex_client() -> IbkrFlexClient:
    """The real client on the real httpx2/httpcore2 stack; only the socket is fake. The server
    redirects to a URL that repeats the token, so httpcore2 logs it as well (response headers)."""
    reply = (
        "HTTP/1.1 302 Found\r\n"
        f"Location: https://evil.example/{FAKE_TOKEN}?t={FAKE_TOKEN}\r\n"
        "Content-Length: 0\r\n\r\n"
    )
    transport = httpx2.HTTPTransport()
    transport._pool = httpcore2.ConnectionPool(
        network_backend=httpcore2.MockBackend([reply.encode()])
    )
    return IbkrFlexClient(CREDENTIALS, base_url=BASE_URL, allowed_hosts=HOSTS, transport=transport)


def _loggers_showing_the_token(capture: _Capture) -> set[str]:
    return {name for name, line in capture.lines if FAKE_TOKEN in line}


def test_token_is_removed_from_the_http_library_logs(http_logs: _Capture) -> None:
    with _flex_client() as client, pytest.raises(FlexPermanentError):
        client.send_request()
    names = {name for name, _ in http_logs.lines}
    assert {"httpx2", "httpcore2.connection", "httpcore2.http11"} <= names
    assert _loggers_showing_the_token(http_logs) == set()
    assert any(n == "httpx2" and "t=[REDACTED]" in line for n, line in http_logs.lines)


def test_without_the_filter_those_logs_do_show_the_token(http_logs: _Capture) -> None:
    """Control for the test above: the filter is what hides the token."""
    with _flex_client() as client:
        for name in HTTP_LOGGERS:
            lg = logging.getLogger(name)
            lg.filters[:] = [f for f in lg.filters if not isinstance(f, RedactionFilter)]
        with pytest.raises(FlexPermanentError):
            client.send_request()
    assert _loggers_showing_the_token(http_logs) == {"httpx2", "httpcore2.http11"}


@pytest.mark.parametrize("name", HTTP_LOGGERS)
def test_token_is_removed_from_each_logger(http_logs: _Capture, name: str) -> None:
    with _flex_client():
        logging.getLogger(name).debug("GET %s?t=%s then %r", BASE_URL, FAKE_TOKEN, FAKE_TOKEN)
    assert [n for n, _ in http_logs.lines] == [name]
    assert _loggers_showing_the_token(http_logs) == set()
