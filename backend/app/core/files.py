"""Safe writes for private files: owner-only, synced to disk and complete or absent.

Used by the encrypted blob store and the backup code. The public document store
(:mod:`app.research.filings.public_store`) deliberately does not use it: its files are public, and
research code does not share code with private storage.

Files are ``0600`` and directories ``0700`` where the OS supports POSIX modes (on Windows, rely on
the user profile ACLs / full-disk encryption).
"""

from __future__ import annotations

import contextlib
import os
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

DIR_MODE = 0o700
FILE_MODE = 0o600


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` (and its parents) if needed and make it owner-only."""
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    restrict_mode(path, DIR_MODE)


def restrict_mode(path: Path, mode: int) -> None:
    """Best-effort permission hardening (no-op where POSIX modes are unsupported)."""
    with contextlib.suppress(OSError, NotImplementedError):
        current = stat.S_IMODE(path.stat().st_mode)
        if current != mode:
            path.chmod(mode)


@contextlib.contextmanager
def atomic_private_write(path: Path) -> Iterator[BinaryIO]:
    """Open a temporary file that replaces ``path`` when the block ends without an error.

    The temporary file is hidden, sits next to ``path``, is created exclusively and is synced to
    disk before the rename, so ``path`` never holds partial content. If anything fails, the
    temporary file is removed and ``path`` is untouched. The directory must exist
    (:func:`ensure_private_dir`).
    """
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as fh:
            yield fh
            fh.flush()
            os.fsync(fh.fileno())
        restrict_mode(tmp, FILE_MODE)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
        raise
