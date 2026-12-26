import threading

import pytest

from app.core.config import Settings
from app.jobs import worker


def _settings() -> Settings:
    return Settings(_env_file=None, worker_poll_interval_seconds=0.01)  # type: ignore[call-arg]


def test_worker_once_returns_cleanly() -> None:
    calls: list[int] = []
    worker.run(_settings(), threading.Event(), once=True, poll=lambda: calls.append(1) or 0)
    assert calls == [1]


def test_worker_stops_when_event_set() -> None:
    stop = threading.Event()
    thread = threading.Thread(
        target=worker.run, args=(_settings(), stop), kwargs={"poll": lambda: 0}
    )
    thread.start()
    stop.set()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_worker_survives_poll_errors(caplog: pytest.LogCaptureFixture) -> None:
    def broken() -> int:
        raise ConnectionError("synthetic: database unavailable")

    worker.run(_settings(), threading.Event(), once=True, poll=broken)
    assert any(r.getMessage() == "worker_poll_error" for r in caplog.records)
    assert "database unavailable" not in caplog.text


def test_main_once() -> None:
    assert worker.main(["--once"], poll=lambda: 0) == 0
