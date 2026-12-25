import threading

from app.core.config import Settings
from app.jobs import worker


def test_worker_once_returns_cleanly() -> None:
    settings = Settings(_env_file=None, worker_poll_interval_seconds=0.01)  # type: ignore[call-arg]
    worker.run(settings, threading.Event(), once=True)


def test_worker_stops_when_event_set() -> None:
    settings = Settings(_env_file=None, worker_poll_interval_seconds=0.01)  # type: ignore[call-arg]
    stop = threading.Event()
    thread = threading.Thread(target=worker.run, args=(settings, stop))
    thread.start()
    stop.set()
    thread.join(timeout=5)
    assert not thread.is_alive()


def test_main_once() -> None:
    assert worker.main(["--once"]) == 0
