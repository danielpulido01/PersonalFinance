"""Create a new blob encryption key file with owner-only permissions.

Usage: ``python -m uv run python scripts/generate_blob_key.py <path>`` (refuses to overwrite).
Keep the file outside the blob directory, the database volume and backups.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.storage import write_key_file


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    try:
        write_key_file(args.path)
    except FileExistsError:
        print(f"refusing to overwrite existing key file: {args.path}", file=sys.stderr)
        return 1
    print(f"wrote new blob key to {args.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
