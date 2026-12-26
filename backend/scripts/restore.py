"""Encrypted restore (see app/backup/cli.py and the README "Backup and restore" section).

Usage (from ``backend/``): ``python -m uv run python scripts/restore.py --help``
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.backup.cli import main

if __name__ == "__main__":
    raise SystemExit(main(["restore", *sys.argv[1:]]))
