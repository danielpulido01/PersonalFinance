"""Background worker entrypoint: ``python -m app.jobs.worker``.

Shares the ``app`` package and Docker image with the API. Polls ``ops.job`` (see
:mod:`app.jobs.queue`), runs due jobs through the handler registry and shuts down cleanly on
SIGINT/SIGTERM (the current job finishes first).

This module is the only one in ``app.jobs`` that knows the features: :func:`default_registry` lists
their handlers.
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
from collections.abc import Callable, Sequence
from types import FrameType

from app.backup.retention import RETENTION_JOB_TYPE, retention_job
from app.backup.service import BACKUP_JOB_TYPE, backup_job
from app.core.config import Settings, get_settings
from app.core.db import create_db_engine, make_session_factory
from app.core.logging import configure_logging
from app.core.redaction import settings_secrets
from app.ingestion.ibkr_sync import SYNC_JOB_TYPE, ibkr_sync_job
from app.ingestion.staging import PARSE_JOB_TYPE, parse_import_job
from app.jobs import runner
from app.jobs.registry import JobRegistry

logger = logging.getLogger("app.worker")

#: Processes one poll cycle and returns how many jobs ran.
PollFn = Callable[[], int]


def default_registry() -> JobRegistry:
    """Every handler the worker runs. Feature modules register here (one line each)."""
    registry = JobRegistry()
    registry.add(PARSE_JOB_TYPE, parse_import_job)
    registry.add(BACKUP_JOB_TYPE, backup_job)
    registry.add(RETENTION_JOB_TYPE, retention_job)
    registry.add(SYNC_JOB_TYPE, ibkr_sync_job)
    return registry


def make_poll(settings: Settings) -> tuple[PollFn, Callable[[], None]]:
    """Build the real poll function (engine + registry) and a cleanup callback."""
    engine = create_db_engine(settings)
    factory = make_session_factory(engine)
    registry = default_registry()

    def poll() -> int:
        return runner.run_once(factory, settings, registry)

    return poll, engine.dispose


def run(
    settings: Settings, stop: threading.Event, *, once: bool = False, poll: PollFn | None = None
) -> None:
    cleanup: Callable[[], None] | None = None
    if poll is None:
        poll, cleanup = make_poll(settings)
    logger.info("worker_started", extra={"poll_interval_s": settings.worker_poll_interval_seconds})
    try:
        while not stop.is_set():
            try:
                processed = poll()
            except Exception as exc:  # e.g. database briefly unavailable: log type, keep going
                logger.error("worker_poll_error", extra={"exc_type": type(exc).__name__})
                processed = 0
            if processed:
                logger.info("worker_batch", extra={"processed": processed})
            if once:
                break
            if not processed:
                stop.wait(settings.worker_poll_interval_seconds)
    finally:
        if cleanup is not None:
            cleanup()
    logger.info("worker_stopped")


def main(argv: Sequence[str] | None = None, *, poll: PollFn | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.worker")
    parser.add_argument("--once", action="store_true", help="run a single poll cycle and exit")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(
        settings.log_level, json_output=settings.log_json, secrets=settings_secrets(settings)
    )
    stop = threading.Event()

    def _handle_signal(signum: int, _frame: FrameType | None) -> None:
        logger.info("worker_signal", extra={"signal": signum})
        stop.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    run(settings, stop, once=args.once, poll=poll)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
