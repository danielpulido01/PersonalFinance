"""Offline replay of recorded, public-shaped SEC/FRED responses (demo, E2E and evaluation).

When ``WI_PUBLIC_REPLAY_DIR`` is set, the SEC and FRED clients use :class:`ReplayTransport`
instead of the network: every request is answered from ``<dir>/manifest.json`` and unknown
requests get HTTP 404. Nothing is ever sent over the network, so the synthetic demo, the
end-to-end smoke test and the research benchmark run offline and reproducibly.

Manifest format (all paths relative to the directory, never outside it)::

    {"responses": [{"url": "https://data.sec.gov/submissions/CIK0000990001.json",
                    "params": {}, "status": 200, "file": "sec/submissions.json",
                    "content_type": "application/json"}]}

An entry matches when the request's ``scheme://host/path`` equals ``url`` and every key in
``params`` is present in the query string with that exact value (other query parameters,
e.g. API keys, are ignored and never recorded). The first matching entry wins.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2

MANIFEST = "manifest.json"


class ReplayConfigError(ValueError):
    """The replay directory or its manifest is unusable."""


@dataclass(frozen=True, slots=True)
class ReplayEntry:
    url: str
    params: dict[str, str]
    status: int
    path: Path
    content_type: str

    def matches(self, base: str, query: dict[str, str]) -> bool:
        return base == self.url and all(query.get(k) == v for k, v in self.params.items())


def _entry(root: Path, raw: dict[str, Any]) -> ReplayEntry:
    try:
        url = str(raw["url"])
        rel = str(raw["file"])
    except KeyError as exc:
        raise ReplayConfigError(f"manifest entry without {exc.args[0]!r}") from None
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ReplayConfigError(f"manifest file outside the replay directory or missing: {rel}")
    params = {str(k): str(v) for k, v in dict(raw.get("params") or {}).items()}
    return ReplayEntry(
        url=url,
        params=params,
        status=int(raw.get("status", 200)),
        path=path,
        content_type=str(raw.get("content_type", "application/json")),
    )


def load_entries(directory: Path) -> list[ReplayEntry]:
    root = directory.resolve()
    manifest = root / MANIFEST
    if not manifest.is_file():
        raise ReplayConfigError(f"no {MANIFEST} in the replay directory")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    return [_entry(root, raw) for raw in data.get("responses", [])]


class ReplayTransport(httpx2.BaseTransport):
    """An httpx2 transport that serves recorded responses and never opens a socket."""

    def __init__(self, directory: Path) -> None:
        self._entries = load_entries(directory)
        self.requests: list[httpx2.Request] = []

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        url = request.url
        base = f"{url.scheme}://{url.host}{url.path}"
        query = dict(url.params)
        for entry in self._entries:
            if request.method == "GET" and entry.matches(base, query):
                return httpx2.Response(
                    entry.status,
                    content=entry.path.read_bytes(),
                    headers={"Content-Type": entry.content_type},
                    request=request,
                )
        return httpx2.Response(
            404,
            json={"error_code": 404, "error_message": "Not recorded for offline replay."},
            request=request,
        )


def replay_transport(directory: Path | None) -> ReplayTransport | None:
    """The replay transport for ``directory``, or ``None`` (live network) when unset."""
    return None if directory is None else ReplayTransport(directory)
