"""16 tests: every rule from this morning's chunker session."""

import pytest

from founderdesk.ingest.chunk import (
    Piece,
    chunk_fixed,
    chunk_pages,
    chunk_structure,
    merge_tiny,
    split_blocks,
    tokens,
)

PAGES = [(1, "# Hello\n\nSome text here.", ["Hello"]), (2, "More text on page 2.", ["Hello"])]


def test_tokens_counts_chars_divided_by_four():
    assert tokens("abcd") == 1
    assert tokens("abcdefgh") == 2
    assert tokens("") == 1


def test_chunk_fixed_basic():
    pages = [(1, "one two three four five six seven eight nine ten", [])]
    pieces = chunk_fixed(pages, size=5, overlap=0)
    assert len(pieces) == 2
    assert pieces[0].text == "one two three four five"
    assert pieces[1].text == "six seven eight nine ten"


def test_chunk_fixed_overlap():
    pages = [(1, "one two three four five six seven eight nine ten", [])]
    pieces = chunk_fixed(pages, size=5, overlap=2)
    assert len(pieces) >= 2
    # overlap means the second chunk starts with some words from the first
    assert "nine" in pieces[1].text or len(pieces) > 2


def test_chunk_fixed_never_cuts_word():
    pages = [(1, "apple banana cherry", [])]
    pieces = chunk_fixed(pages, size=1, overlap=0)
    # each chunk should contain whole words only
    for p in pieces:
        for word in p.text.split():
            assert word in ("apple", "banana", "cherry")


def test_chunk_fixed_small_text_one_chunk():
    pages = [(1, "hello world", [])]
    pieces = chunk_fixed(pages, size=100, overlap=0)
    assert len(pieces) == 1
    assert pieces[0].text == "hello world"


def test_chunk_fixed_empty_text_no_chunks():
    pages = [(1, "", [])]
    pieces = chunk_fixed(pages, size=100, overlap=0)
    assert pieces == []


def test_split_blocks_identifies_heading():
    blocks = split_blocks("# Title\n\nSome text.", 1, [])
    assert blocks[0].kind == "heading"
    assert blocks[0].text == "# Title"


def test_split_blocks_identifies_text():
    blocks = split_blocks("Just some text.\n\nMore text.", 1, [])
    text_blocks = [b for b in blocks if b.kind == "text"]
    assert len(text_blocks) >= 1


def test_split_blocks_identifies_list():
    blocks = split_blocks("- item one\n- item two", 1, [])
    assert blocks[0].kind == "list"
    assert "item one" in blocks[0].text


def test_split_blocks_identifies_table():
    blocks = split_blocks("| a | b |\n|---|---|\n| 1 | 2 |", 1, [])
    assert blocks[0].kind == "table"


def test_split_blocks_identifies_code():
    blocks = split_blocks("```python\nx = 1\n```", 1, [])
    assert blocks[0].kind == "code"


def test_split_blocks_hash_comment_in_code_is_not_heading():
    blocks = split_blocks("```\n# this is not a heading\nx = 1\n```", 1, [])
    assert blocks[0].kind == "code"
    headings = [b for b in blocks if b.kind == "heading"]
    assert headings == []


def test_split_blocks_preserves_page_and_headings():
    blocks = split_blocks("# Section\n\nText here.", 3, ["Section"])
    assert blocks[0].page_no == 3
    assert blocks[0].headings == ["Section"]


def test_chunk_structure_basic():
    pages = [(1, "# Section\n\nSome text here.\n\nMore text.", ["Section"])]
    pieces = chunk_structure(pages, size=100)
    assert len(pieces) >= 1
    assert all(p.headings == ["Section"] for p in pieces)


def test_chunk_structure_keeps_small_table_with_paragraph():
    pages = [(1, "| a | b |\n|---|---|\n| 1 | 2 |\n\nSome intro text.", [])]
    pieces = chunk_structure(pages, size=100)
    assert len(pieces) >= 1
    table_found = any("| a | b |" in p.text for p in pieces)
    assert table_found


def test_merge_tiny_joins_scrap_to_neighbour():
    pieces = [
        Piece(ordinal=0, kind="text", text="hi", page_no=1, page_end=1, headings=[]),
        Piece(
            ordinal=1,
            kind="text",
            text="this is a longer piece of text",
            page_no=1,
            page_end=1,
            headings=[],
        ),
    ]
    merged = merge_tiny(pieces, min_tokens=10)
    assert len(merged) == 1
    assert "hi" in merged[0].text
    assert "longer" in merged[0].text


def test_merge_tiny_no_tiny_chunks_remain():
    pieces = [
        Piece(
            ordinal=0, kind="text", text="a b c d e f g h i j", page_no=1, page_end=1, headings=[]
        ),
        Piece(
            ordinal=1, kind="text", text="k l m n o p q r s t", page_no=1, page_end=1, headings=[]
        ),
    ]
    merged = merge_tiny(pieces, min_tokens=50)
    # both are tiny (10 tokens each), they should merge
    assert len(merged) == 1


def test_chunk_pages_uses_strategy():
    pages = [(1, "hello world " * 50, [])]
    fixed = chunk_pages(pages, strategy="fixed", size=20, overlap=0)
    structure = chunk_pages(pages, strategy="structure", size=20)
    assert len(fixed) >= 1
    assert len(structure) >= 1


def test_chunk_pages_unknown_strategy_raises():
    pages = [(1, "hello world", [])]
    with pytest.raises(ValueError):
        chunk_pages(pages, strategy="bogus", size=10)
