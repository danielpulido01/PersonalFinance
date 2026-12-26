"""Run ``pg_dump`` / ``pg_restore`` locally or through a command prefix (e.g. a container).

* Local mode (empty prefix): the client binaries on PATH connect with the host/port/user of the
  database URL; the password goes through ``PGPASSWORD`` in the child environment, never argv.
* Prefix mode (e.g. ``docker compose exec -T postgres`` or ``docker exec -i <container>``): the
  tools run inside the database container and connect over its local socket with the URL's
  user and database name, so no password is needed and the DB never needs a host port.

Tool output (which may name tables or data) is never echoed into errors or logs; only the exit
status is reported.
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.engine import make_url

from app.backup.errors import PgToolError

logger = logging.getLogger("app.backup")

DEFAULT_TIMEOUT_SECONDS = 3600


@dataclass(frozen=True)
class PgConnection:
    database: str
    user: str | None = None
    password: str | None = None
    host: str | None = None
    port: int | None = None

    @classmethod
    def from_url(cls, url: str) -> PgConnection:
        parsed = make_url(url)
        if not parsed.database:
            raise PgToolError("database_url_invalid")
        return cls(
            database=parsed.database,
            user=parsed.username,
            password=str(parsed.password) if parsed.password is not None else None,
            host=parsed.host,
            port=parsed.port,
        )


def _command(
    tool: str, conn: PgConnection, prefix: Sequence[str], extra: Sequence[str]
) -> tuple[list[str], dict[str, str]]:
    env = dict(os.environ)
    args = [*prefix, tool, *extra]
    if conn.user:
        args += ["--username", conn.user]
    if not prefix:
        if conn.host:
            args += ["--host", conn.host]
        if conn.port:
            args += ["--port", str(conn.port)]
        if conn.password:
            env["PGPASSWORD"] = conn.password
    args += ["--dbname", conn.database]
    return args, env


def _run(
    tool: str,
    args: list[str],
    env: dict[str, str],
    *,
    stdin: Path | None = None,
    stdout: Path | None = None,
    timeout: float,
) -> None:
    try:
        with (
            stdin.open("rb") if stdin else open(os.devnull, "rb") as in_fh,
            stdout.open("wb") if stdout else open(os.devnull, "wb") as out_fh,
        ):
            completed = subprocess.run(  # noqa: S603 - fixed tool, list argv, no shell
                args,
                stdin=in_fh,
                stdout=out_fh,
                stderr=subprocess.PIPE,
                env=env,
                timeout=timeout,
                check=False,
            )
    except FileNotFoundError as exc:
        raise PgToolError("pg_tool_unavailable") from exc
    except subprocess.TimeoutExpired as exc:
        raise PgToolError("pg_tool_timeout") from exc
    if completed.returncode != 0:
        logger.warning("pg tool failed", extra={"tool": tool, "returncode": completed.returncode})
        raise PgToolError(f"{tool}_failed")


def pg_dump(
    conn: PgConnection,
    out: Path,
    *,
    prefix: Sequence[str] = (),
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Dump the whole database (custom format, no owners/ACLs) into ``out``."""
    args, env = _command(
        "pg_dump", conn, prefix, ["--format=custom", "--no-owner", "--no-privileges"]
    )
    _run("pg_dump", args, env, stdout=out, timeout=timeout)


def pg_restore(
    conn: PgConnection,
    dump: Path,
    *,
    prefix: Sequence[str] = (),
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> None:
    """Restore ``dump`` (read from stdin) in ONE transaction: any error leaves nothing behind."""
    args, env = _command(
        "pg_restore",
        conn,
        prefix,
        ["--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges"],
    )
    _run("pg_restore", args, env, stdin=dump, timeout=timeout)


def psql_scalar(
    conn: PgConnection,
    sql: str,
    *,
    prefix: Sequence[str] = (),
    timeout: float = 120,
) -> str | None:
    """Run one fixed, parameter-free query with ``psql`` and return the first value (or None).

    Used in prefix mode (e.g. the Compose database, which has no host port) for the small
    metadata queries a backup/restore needs, so the host never connects to PostgreSQL directly.
    ``sql`` must be a constant from this package, never user input.
    """
    args, env = _command(
        "psql",
        conn,
        prefix,
        ["--no-psqlrc", "--tuples-only", "--no-align", "--quiet", "--set=ON_ERROR_STOP=1"],
    )
    args += ["--command", sql]
    try:
        completed = subprocess.run(  # noqa: S603 - fixed tool, list argv, no shell
            args,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise PgToolError("pg_tool_unavailable") from exc
    except subprocess.TimeoutExpired as exc:
        raise PgToolError("pg_tool_timeout") from exc
    if completed.returncode != 0:
        logger.warning("pg tool failed", extra={"tool": "psql", "returncode": completed.returncode})
        raise PgToolError("psql_failed")
    lines = completed.stdout.decode("utf-8", errors="replace").strip().splitlines()
    value = lines[0].strip() if lines else ""
    return value or None
