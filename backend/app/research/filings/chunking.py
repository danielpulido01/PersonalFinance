"""Versioned, deterministic chunking of extracted filing text.

Chunks never cross a section boundary, overlap by ``overlap`` characters (snapped forward to
a word start), break at a line or word boundary when possible and carry exact offsets:
``document.text[chunk.start:chunk.end] == chunk.text`` always holds.

The index version (stored on every chunk) combines the extractor version with the chunk
size/overlap, so changing either produces new rows instead of silently rewriting old ones.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from app.research.filings.extract import EXTRACTOR_VERSION, ExtractedDocument


@dataclass(frozen=True)
class ChunkConfig:
    size: int = 1500
    overlap: int = 200

    def __post_init__(self) -> None:
        if self.size < 50 or not 0 <= self.overlap < self.size // 2:
            raise ValueError("invalid chunk config")

    @property
    def index_version(self) -> str:
        return f"{EXTRACTOR_VERSION}-c{self.size}-o{self.overlap}"


DEFAULT_CHUNK_CONFIG = ChunkConfig()


@dataclass(frozen=True)
class TextChunk:
    ordinal: int
    section: str | None
    section_title: str | None
    start: int
    end: int
    text: str

    @property
    def text_hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def _break_point(text: str, start: int, limit: int) -> int:
    """Best end in ``(start, limit]``: last newline, else last space, in the second half."""
    floor = start + (limit - start) // 2
    for sep in ("\n", " "):
        cut = text.rfind(sep, floor, limit + 1)
        if cut > start:
            return cut
    return limit


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def chunk_document(
    doc: ExtractedDocument, config: ChunkConfig = DEFAULT_CHUNK_CONFIG
) -> list[TextChunk]:
    text = doc.text
    chunks: list[TextChunk] = []
    for section in doc.sections:
        pos, sec_end = _trim(text, section.start, section.end)
        while pos < sec_end:
            limit = min(pos + config.size, sec_end)
            end = limit if limit == sec_end else _break_point(text, pos, limit)
            start, stop = _trim(text, pos, end)
            if stop > start:
                chunks.append(
                    TextChunk(
                        ordinal=len(chunks),
                        section=section.key,
                        section_title=section.title,
                        start=start,
                        end=stop,
                        text=text[start:stop],
                    )
                )
            if end >= sec_end:
                break
            nxt = max(end - config.overlap, pos + 1)
            # Snap forward to the start of a word so overlaps don't begin mid-word.
            if 0 < nxt < end and not text[nxt - 1].isspace():
                space = next((i for i in range(nxt, end) if text[i].isspace()), end)
                nxt = space if space < end else end
            pos = nxt
    return chunks
