"""Response cache with provenance for public SEC sources."""

from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.research.models import SourceCache


@dataclass(frozen=True)
class CachedResponse:
    url: str
    body: bytes
    content_sha256: str
    fetched_at: datetime
    validated_at: datetime
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None


class ResponseCache(Protocol):
    def get(self, url: str) -> CachedResponse | None: ...

    def put(self, entry: CachedResponse) -> None: ...

    def touch(self, url: str, validated_at: datetime) -> None: ...


class MemoryResponseCache:
    """In-process cache (tests, scripts)."""

    def __init__(self) -> None:
        self._items: dict[str, CachedResponse] = {}
        self._lock = threading.Lock()

    def get(self, url: str) -> CachedResponse | None:
        with self._lock:
            return self._items.get(url)

    def put(self, entry: CachedResponse) -> None:
        with self._lock:
            self._items[entry.url] = entry

    def touch(self, url: str, validated_at: datetime) -> None:
        with self._lock:
            item = self._items.get(url)
            if item is not None:
                self._items[url] = replace(item, validated_at=validated_at)


class SqlResponseCache:
    """``research.source_cache``; every call runs in its own short transaction."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._factory = session_factory

    def get(self, url: str) -> CachedResponse | None:
        with self._factory() as session, session.begin():
            row = session.scalars(select(SourceCache).where(SourceCache.url == url)).one_or_none()
            if row is None:
                return None
            return CachedResponse(
                url=row.url,
                body=row.body,
                content_sha256=row.content_sha256,
                fetched_at=row.fetched_at,
                validated_at=row.validated_at,
                etag=row.etag,
                last_modified=row.last_modified,
                content_type=row.content_type,
            )

    def put(self, entry: CachedResponse) -> None:
        values = {
            "url": entry.url,
            "body": entry.body,
            "content_sha256": entry.content_sha256,
            "fetched_at": entry.fetched_at,
            "validated_at": entry.validated_at,
            "etag": entry.etag,
            "last_modified": entry.last_modified,
            "content_type": entry.content_type,
        }
        stmt = insert(SourceCache).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=[SourceCache.url],
            set_={k: stmt.excluded[k] for k in values if k != "url"},
        )
        with self._factory() as session, session.begin():
            session.execute(stmt)

    def touch(self, url: str, validated_at: datetime) -> None:
        with self._factory() as session, session.begin():
            session.execute(
                update(SourceCache).where(SourceCache.url == url).values(validated_at=validated_at)
            )
