"""Deterministic text + section extraction from SEC filing HTML (10-K / 10-Q primary documents).

Safety: the HTML is *parsed*, never rendered or executed. Scripts, styles, embedded objects,
forms, hidden inline-XBRL headers and comments are dropped; everything that remains is plain
text. Any instructions written in a filing (prompt-injection text) stay inert quoted data.

The output ``text`` is canonical: one logical line per block element, runs of whitespace
collapsed to one space, no empty lines, no control characters. Every offset in this package
(sections, chunks, excerpts) is a character offset into this canonical text, which is
reproducible from the stored source document and :data:`EXTRACTOR_VERSION`.

Sections are found from ``Item N`` headings (``Item 1``, ``1A``, ``7``, ``7A``, ``8`` ...). A
heading candidate followed by almost no text before the next candidate is a table-of-contents
line and is ignored. 10-Q items are qualified by their part (``Part II Item 1A``) because item
numbers repeat across parts; 10-K item numbers are unique.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, Comment, Declaration, Doctype, ProcessingInstruction, Tag
from bs4.element import CData, NavigableString, PageElement

#: Bump when the canonical text or section rules change (it is part of the index version).
EXTRACTOR_VERSION = "x1"

#: Elements whose content is never text (dropped with their whole subtree).
DROP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "head",
        "title",
        "meta",
        "link",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "applet",
        "svg",
        "math",
        "canvas",
        "audio",
        "video",
        "form",
        "button",
        "input",
        "select",
        "textarea",
        "ix:header",  # inline XBRL hidden header (contexts/units, not prose)
    }
)
BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "caption",
        "center",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "html",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "tfoot",
        "thead",
        "tr",
        "ul",
    }
)
CELL_TAGS = frozenset({"td", "th"})
_SKIPPED_STRINGS = (Comment, Declaration, Doctype, ProcessingInstruction, CData)

_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200d\u2060\ufeff]")
_SPACES = re.compile(r"[ \t\r\f\v\u00a0\u2000-\u200a\u202f\u205f\u3000]+")
_DASHES = r"\-\u2010-\u2015"

#: Longest line that can be a heading (longer lines are prose that happens to start "Item").
MAX_HEADING_CHARS = 160
#: Minimum body text after a heading for it to count (shorter = table-of-contents entry).
MIN_SECTION_BODY_CHARS = 120

_PART_RE = re.compile(rf"^part\s+(?P<part>iv|i{{1,3}})\b[\s.:,{_DASHES}]*(?P<rest>.*)$", re.I)
_ITEM_RE = re.compile(
    rf"^item\s*(?P<num>[0-9]{{1,2}}[a-c]?)(?=[\s.:,{_DASHES}]|$)[\s.:,{_DASHES}]*(?P<title>.*)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Section:
    """A span ``[start, end)`` of the canonical text; ``key`` None is front matter."""

    key: str | None
    title: str | None
    start: int
    end: int


@dataclass(frozen=True)
class ExtractedDocument:
    text: str
    sections: tuple[Section, ...]
    extractor_version: str = EXTRACTOR_VERSION


def _hidden(tag: Tag) -> bool:
    if tag.has_attr("hidden"):
        return True
    style = tag.get("style")
    return isinstance(style, str) and bool(_HIDDEN_STYLE.search(style))


def html_to_text(html: bytes | str) -> str:
    """Canonical plain text of an HTML document (see module docstring)."""
    soup = BeautifulSoup(html, "html.parser")
    pieces: list[str] = []
    # Iterative walk (deeply nested filings must not hit the recursion limit). A ``None``
    # entry marks the end of a block element.
    stack: list[PageElement | None] = [soup]
    while stack:
        node = stack.pop()
        if node is None:
            pieces.append("\n")
            continue
        if isinstance(node, NavigableString):
            if not isinstance(node, _SKIPPED_STRINGS):
                pieces.append(str(node))
            continue
        if not isinstance(node, Tag):
            continue
        name = (node.name or "").lower()
        if name in DROP_TAGS or _hidden(node):
            continue
        if name == "br":
            pieces.append("\n")
            continue
        if name in BLOCK_TAGS:
            pieces.append("\n")
            stack.append(None)
        elif name in CELL_TAGS:
            pieces.append(" ")
            stack.append(NavigableString(" "))
        stack.extend(reversed(list(node.children)))
    return normalize_text("".join(pieces))


def normalize_text(raw: str) -> str:
    raw = _CONTROL.sub("", raw.replace("\r\n", "\n").replace("\r", "\n"))
    lines = (_SPACES.sub(" ", line).strip() for line in raw.split("\n"))
    return "\n".join(line for line in lines if line)


def _roman(value: str) -> str:
    return value.upper()


@dataclass(frozen=True)
class _Candidate:
    start: int
    key: str
    title: str


def _candidates(text: str, form: str) -> list[_Candidate]:
    qualify_part = form.upper().startswith("10-Q")
    found: list[_Candidate] = []
    part: str | None = None
    offset = 0
    for line in text.split("\n"):
        start = offset
        offset += len(line) + 1
        if len(line) > MAX_HEADING_CHARS:
            continue
        item_line = line
        part_match = _PART_RE.match(line)
        if part_match:
            part = _roman(part_match.group("part"))
            item_line = part_match.group("rest")
        item = _ITEM_RE.match(item_line)
        if item is None:
            continue
        num = item.group("num").upper()
        key = f"Item {num}"
        if qualify_part and part is not None:
            key = f"Part {part} {key}"
        found.append(_Candidate(start, key, line))
    return found


def find_sections(text: str, form: str) -> tuple[Section, ...]:
    """Split canonical text into sections at real ``Item`` headings."""
    candidates = _candidates(text, form)
    # Drop table-of-contents lines: repeat until every kept heading has a real body, so a TOC
    # block (many headings in a row) collapses into the front matter.
    changed = True
    while changed:
        changed = False
        kept: list[_Candidate] = []
        for i, cand in enumerate(candidates):
            nxt = candidates[i + 1].start if i + 1 < len(candidates) else len(text)
            body = text[cand.start + len(cand.title) : nxt].strip()
            if len(body) < MIN_SECTION_BODY_CHARS:
                changed = True
                continue
            kept.append(cand)
        candidates = kept
    # A key seen twice (e.g. a cross-reference block repeating headings) keeps both spans but
    # they remain distinct sections in document order.
    sections: list[Section] = []
    first = candidates[0].start if candidates else len(text)
    if text[:first].strip():
        sections.append(Section(None, None, 0, _rstrip_end(text, 0, first)))
    for i, cand in enumerate(candidates):
        end = candidates[i + 1].start if i + 1 < len(candidates) else len(text)
        sections.append(Section(cand.key, cand.title, cand.start, _rstrip_end(text, 0, end)))
    return tuple(sections)


def _rstrip_end(text: str, floor: int, end: int) -> int:
    while end > floor and text[end - 1].isspace():
        end -= 1
    return end


def extract_document(html: bytes | str, form: str) -> ExtractedDocument:
    text = html_to_text(html)
    return ExtractedDocument(text=text, sections=find_sections(text, form))
