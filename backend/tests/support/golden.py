"""Compare a whole response body with a JSON file in ``tests/fixtures/responses``.

The bodies hold SYNTHETIC data only. Values that differ per run are replaced first: UUIDs by
``<id 1>``, ``<id 2>``... (numbered as they appear, so equal ids stay equal), timestamps by
``<time>`` and SHA-256 digests by ``<sha256>``.

Run with ``WI_UPDATE_RESPONSES=1`` to write the files after an intended change, and review the diff.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

RESPONSES = Path(__file__).resolve().parents[1] / "fixtures" / "responses"
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|\+00:00)")
_SHA256 = re.compile(r"\b[0-9a-f]{64}\b")


def _stable(body: Any, random: Sequence[str]) -> str:
    text = json.dumps(body, indent=2, ensure_ascii=False) + "\n"
    for value in random:
        text = text.replace(value, "<random>")
    ids: dict[str, str] = {}
    text = _UUID.sub(lambda m: ids.setdefault(m[0], f"<id {len(ids) + 1}>"), text)
    return _SHA256.sub("<sha256>", _TIME.sub("<time>", text))


def assert_body(name: str, body: Any, *, random: Sequence[str] = ()) -> None:
    """``random``: values of the body that the test data makes up on every run."""
    path = RESPONSES / f"{name}.json"
    actual = _stable(body, random)
    if os.environ.get("WI_UPDATE_RESPONSES") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8", newline="\n")
    expected = path.read_text(encoding="utf-8")
    diff = difflib.unified_diff(expected.splitlines(), actual.splitlines(), name, "actual")
    assert actual == expected, "\n".join(diff)
