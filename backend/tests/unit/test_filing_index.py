"""Unit tests: filing HTML extraction, sections, chunking, public store and search helpers.

All documents are synthetic (tests/support/filing_fixtures.py); no network.
"""

from __future__ import annotations

import base64
import itertools
import uuid
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.pagination import InvalidCursorError
from app.research.filings.chunking import ChunkConfig, chunk_document
from app.research.filings.extract import (
    EXTRACTOR_VERSION,
    ExtractedDocument,
    Section,
    extract_document,
    find_sections,
    html_to_text,
)
from app.research.filings.public_store import (
    InvalidPublicRefError,
    PublicBlobCorruptError,
    PublicBlobNotFoundError,
    PublicBlobStore,
    PublicStoreLocationError,
    open_public_store,
)
from app.research.filings.search import (
    SearchFilters,
    _excerpt,
    _fingerprint,
    decode_cursor,
    encode_cursor,
    parse_headline,
)
from tests.support import filing_fixtures as ff
from tests.support.api import make_settings

# --- extraction ----------------------------------------------------------------------------


def test_scripts_styles_hidden_and_comments_are_dropped() -> None:
    text = html_to_text(ff.widgets_10k_2023())
    for marker in (ff.SCRIPT_MARKER, ff.STYLE_MARKER, ff.HIDDEN_MARKER, "attacker.invalid"):
        assert marker not in text
    assert "synthetic comment" not in text
    assert "syn-10k2023" not in text  # <title>


def test_injection_and_html_looking_text_are_kept_as_plain_text() -> None:
    text = html_to_text(ff.widgets_10k_2023())
    assert ff.INJECTION_TEXT in text
    assert ff.HTML_LOOKING_TEXT in text  # decoded entity text, not a parsed tag


def test_text_is_canonical() -> None:
    text = html_to_text(
        "<p>  a\u00a0 b\t</p><div>\n\n<span>c</span>\x07</div><table><tr><td>x</td>"
        "<td>y</td></tr></table>caf&eacute;"
    )
    assert text == "a b\nc\nx y\ncafé"
    assert html_to_text(b"<p>bytes \xe2\x80\x94 utf8</p>") == "bytes \u2014 utf8"


def test_deep_nesting_does_not_recurse() -> None:
    html = "<div>" * 5000 + "deep" + "</div>" * 5000
    assert html_to_text(html) == "deep"


def test_10k_sections_skip_table_of_contents() -> None:
    doc = extract_document(ff.widgets_10k_2023(), "10-K")
    keys = [s.key for s in doc.sections]
    assert keys == [None, "Item 1", "Item 1A", "Item 7", "Item 7A", "Item 8"]
    front = doc.sections[0]
    assert "TABLE OF CONTENTS" in doc.text[front.start : front.end]
    risk = doc.sections[2]
    assert risk.title == "ITEM 1A. RISK FACTORS"
    assert doc.text[risk.start : risk.end].startswith("ITEM 1A. RISK FACTORS\n")
    assert "tungsten supply" in doc.text[risk.start : risk.end]
    item_7a = doc.sections[4]
    assert item_7a.title is not None and item_7a.title.startswith("Item 7A.")  # &#160; spacing


def test_10q_sections_are_qualified_by_part() -> None:
    doc = extract_document(ff.widgets_10q_2023q1(), "10-Q")
    assert [s.key for s in doc.sections] == [
        None,
        "Part I Item 1",
        "Part I Item 2",
        "Part II Item 1A",
    ]


def test_sections_are_ordered_and_disjoint() -> None:
    doc = extract_document(ff.widgets_10k_2023(), "10-K")
    previous_end = -1
    for s in doc.sections:
        assert previous_end < s.start <= s.end <= len(doc.text)
        previous_end = s.end


def test_prose_starting_with_item_is_not_a_heading() -> None:
    long_line = "Item 7 of this report discusses results " + "in detail " * 20
    text = f"Cover page\n{long_line}\nItem 8. Financial Statements\n" + "x " * 100
    keys = [s.key for s in find_sections(text, "10-K")]
    assert keys == [None, "Item 8"]


def test_no_headings_gives_one_front_matter_section() -> None:
    assert find_sections("just text", "10-K") == (Section(None, None, 0, 9),)
    assert find_sections("", "10-K") == ()


def test_extraction_is_deterministic() -> None:
    html = ff.widgets_10k_2023()
    assert extract_document(html, "10-K") == extract_document(html.encode(), "10-K")


# --- chunking ------------------------------------------------------------------------------


def test_chunks_have_exact_offsets_and_stay_in_sections() -> None:
    doc = extract_document(ff.widgets_10k_2023(), "10-K")
    config = ChunkConfig(size=800, overlap=120)
    chunks = chunk_document(doc, config)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    by_key = {s.key: s for s in doc.sections}
    for c in chunks:
        assert doc.text[c.start : c.end] == c.text
        assert len(c.text) <= config.size
        section = by_key[c.section]
        assert section.start <= c.start and c.end <= section.end
        assert len(c.text_hash) == 64
    item7 = [c for c in chunks if c.section == "Item 7"]
    assert len(item7) > 2
    for a, b in itertools.pairwise(item7):
        assert b.start < a.end  # overlap
        assert b.start > a.start
        assert doc.text[b.start - 1].isspace()  # overlap begins at a word start


def test_index_version_encodes_extractor_size_and_overlap() -> None:
    assert ChunkConfig(size=1000, overlap=100).index_version == f"{EXTRACTOR_VERSION}-c1000-o100"
    with pytest.raises(ValueError):
        ChunkConfig(size=100, overlap=60)
    with pytest.raises(ValueError):
        ChunkConfig(size=10, overlap=0)


@settings(max_examples=150, deadline=None)
@given(
    words=st.lists(
        st.text(alphabet="abcdefghij", min_size=1, max_size=30), min_size=0, max_size=300
    ),
    seps=st.lists(st.sampled_from([" ", "\n"]), min_size=300, max_size=300),
    size=st.integers(min_value=50, max_value=400),
    overlap_ratio=st.floats(min_value=0, max_value=0.45),
)
def test_chunking_property_covers_text(
    words: list[str], seps: list[str], size: int, overlap_ratio: float
) -> None:
    text = "".join(w + s for w, s in zip(words, seps, strict=False)).strip()
    overlap = int(size * overlap_ratio)
    if overlap >= size // 2:
        overlap = size // 2 - 1
    mid = len(text) // 2
    sections = (Section(None, None, 0, mid), Section("Item 1", "Item 1", mid, len(text)))
    doc = ExtractedDocument(text=text, sections=sections)
    chunks = chunk_document(doc, ChunkConfig(size=size, overlap=overlap))
    covered = [False] * len(text)
    for c in chunks:
        assert text[c.start : c.end] == c.text and c.text == c.text.strip()
        assert 0 < len(c.text) <= size
        sec = sections[0] if c.section is None else sections[1]
        assert sec.start <= c.start and c.end <= sec.end
        for i in range(c.start, c.end):
            covered[i] = True
    assert all(covered[i] for i, ch in enumerate(text) if not ch.isspace())


# --- public store --------------------------------------------------------------------------


def test_public_store_is_content_addressed(tmp_path: Path) -> None:
    store = PublicBlobStore(tmp_path / "public")
    ref = store.put(b"<html>synthetic</html>")
    assert ref.startswith("sha256:") and len(ref) == 7 + 64
    assert store.put(b"<html>synthetic</html>") == ref
    assert store.get(ref) == b"<html>synthetic</html>"
    assert store.exists(ref)
    path = tmp_path / "public" / "sha256" / ref[7:9] / ref[7:]
    path.write_bytes(b"tampered")
    with pytest.raises(PublicBlobCorruptError):
        store.get(ref)
    with pytest.raises(PublicBlobNotFoundError):
        store.get("sha256:" + "0" * 64)
    for bad in ("../etc/passwd", "sha256:XYZ", "md5:" + "0" * 32):
        with pytest.raises(InvalidPublicRefError):
            store.get(bad)


def test_public_store_must_be_separate_from_private_blobs(tmp_path: Path) -> None:
    assert make_settings().public_blob_dir != make_settings().blob_dir
    ok = open_public_store(
        make_settings(blob_dir=tmp_path / "blobs", public_blob_dir=tmp_path / "p")
    )
    assert ok.root == tmp_path / "p"
    for public in (tmp_path / "blobs", tmp_path / "blobs" / "public", tmp_path):
        with pytest.raises(PublicStoreLocationError):
            open_public_store(make_settings(blob_dir=tmp_path / "blobs", public_blob_dir=public))


# --- search helpers ------------------------------------------------------------------------


def test_parse_headline_markers() -> None:
    text, ranges = parse_headline("the \x02tungsten\x03 \x02supply\x03 risk")
    assert text == "the tungsten supply risk"
    assert [text[s:e] for s, e in ranges] == ["tungsten", "supply"]
    assert parse_headline("") == ("", ())


def test_excerpt_offsets_point_into_document() -> None:
    chunk = "alpha beta tungsten gamma"
    ex = _excerpt(chunk, 100, "beta \x02tungsten\x03 gamma")
    assert ex.text == "beta tungsten gamma"
    assert (ex.start_offset, ex.end_offset) == (106, 125)
    assert ex.highlights == ((5, 13),)
    fallback = _excerpt(chunk, 100, "not in chunk")
    assert fallback.text == chunk and fallback.highlights == () and fallback.start_offset == 100


def test_cursor_format_is_stable() -> None:
    """Clients may hold a cursor from before an upgrade: its exact bytes are pinned."""
    chunk_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
    raw = b'{"s": "0.10000000149011612", "id": "00000000-0000-4000-8000-000000000001", "f": "ab"}'
    cursor = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    assert encode_cursor(0.10000000149011612, chunk_id, "ab") == cursor
    assert decode_cursor(cursor, "ab") == (0.10000000149011612, chunk_id)


def test_cursor_roundtrip_and_binding() -> None:
    fp = _fingerprint("tungsten", SearchFilters(cik="0000990001"), "v")
    chunk_id = uuid.uuid4()
    cursor = encode_cursor(0.1, chunk_id, fp)
    assert decode_cursor(cursor, fp) == (0.1, chunk_id)
    other = _fingerprint("tungsten", SearchFilters(cik="0000990002"), "v")
    with pytest.raises(InvalidCursorError):
        decode_cursor(cursor, other)
    for bad in ("", "!!!", "e30"):
        with pytest.raises(InvalidCursorError):
            decode_cursor(bad, fp)
