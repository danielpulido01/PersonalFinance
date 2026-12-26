"""Background worker entrypoint: ``python -m app.jobs.worker``.

Shares the ``app`` package and Docker image with the API. For now it only idles and shuts down
cleanly on SIGINT/SIGTERM.

TODO(WI-05): claim jobs from the Postgres jobs table (SELECT ... FOR UPDATE SKIP LOCKED, lease
with heartbeat, idempotency key, retry limit with backoff); handlers must be idempotent.
"""

from __future__ import annotations

import argparse
import logging
import signal
import threading
from collections.abc import Sequence
from types import FrameType

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.redaction import settings_secrets

logger = logging.getLogger("app.worker")


def run_once(settings: Settings) -> int:
    """Process one batch of due jobs; returns the number processed."""
    # TODO(WI-05): poll and run jobs.
    return 0


def run(settings: Settings, stop: threading.Event, *, once: bool = False) -> None:
    logger.info("worker_started", extra={"poll_interval_s": settings.worker_poll_interval_seconds})
    while not stop.is_set():
        processed = run_once(settings)
        if processed:
            logger.info("worker_batch", extra={"processed": processed})
        if once:
            break
        stop.wait(settings.worker_poll_interval_seconds)
    logger.info("worker_stopped")


def main(argv: Sequence[str] | None = None) -> int:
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
    run(settings, stop, once=args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
