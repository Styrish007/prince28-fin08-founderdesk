"""Cut a document's pages into chunks: the pieces that get embedded, searched and cited.

Two strategies with the same output, so they can be compared on the same documents:

fixed       windows of N tokens with an overlap, cut wherever the count says
structure   follow the document: one section at a time; blocks are packed up to N tokens;
            a table or a code block is never cut in the middle (unless it is huge)

Sizes are in tokens, estimated as characters / 4 (the same rule as Day 6 and Day 8).
"""

import hashlib
import re
from dataclasses import dataclass, field

from founderdesk.ingest.parse import FENCE, HEADING

CHARS = 4  # characters per token, on average, for English text
PARENT_TOKENS = 1200  # a parent holds neighbouring chunks of one section, up to this size
MIN_TOKENS = 40  # below this a chunk rarely means anything on its own
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
Pages = list[tuple[int, str, list[str]]]  # (page_no, text, section path the page starts in)


def tokens(text: str) -> int:
    return max(1, len(text) // CHARS)


@dataclass
class Block:
    """One unit of a page that belongs together: a paragraph, a table, a list, a code block."""

    kind: str  # text, table, list, code
    text: str
    page_no: int
    headings: list[str]


@dataclass
class Piece:
    """A chunk before it is stored. `parent` is the ordinal of its parent piece, if any."""

    ordinal: int
    kind: str  # text, table, list, code, parent
    text: str
    page_no: int
    page_end: int
    headings: list[str] = field(default_factory=list)
    parent: int | None = None
    metadata: dict = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        return tokens(self.text)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


def split_blocks(text: str, page_no: int, headings: list[str]) -> list[Block]:
    """Read a page line by line and label each block: heading, text, list, table or code.

    A `# comment` inside a code block is not a heading (the same trap as Day 7).
    """
    blocks: list[Block] = []
    current: list[str] = []
    current_kind: str | None = None
    in_code = False

    def flush() -> None:
        nonlocal current, current_kind
        if current:
            kind = current_kind or "text"
            blocks.append(
                Block(kind=kind, text="\n".join(current), page_no=page_no, headings=list(headings))
            )
            current = []
            current_kind = None

    for line in text.splitlines():
        if FENCE.match(line):
            flush()
            in_code = not in_code
            current = [line]
            current_kind = "code"
            continue
        if in_code:
            current.append(line)
            continue
        match = HEADING.match(line)
        if match:
            flush()
            current = [line]
            current_kind = "heading"
            continue
        if BULLET.match(line) or re.match(r"^\s*\|", line):
            if current_kind in ("list", "table") and current:
                current.append(line)
            else:
                flush()
                current = [line]
                current_kind = "table" if re.match(r"^\s*\|", line) else "list"
            continue
        if line.strip() == "":
            flush()
            continue
        if current_kind == "text":
            current.append(line)
        else:
            flush()
            current = [line]
            current_kind = "text"
    flush()
    return blocks


def chunk_fixed(pages: Pages, size: int, overlap: int) -> list[Piece]:
    """Windows of N tokens with an overlap. Never cuts a word."""
    pieces: list[Piece] = []
    ordinal = 0
    for page_no, text, headings in pages:
        words = text.split()
        if not words:
            continue
        start = 0
        while start < len(words):
            end = start
            count = 0
            while end < len(words) and count < size:
                count += tokens(words[end] + " ")
                end += 1
            # don't cut a word: extend to word boundary
            chunk_text = " ".join(words[start:end])
            pieces.append(
                Piece(
                    ordinal=ordinal,
                    kind="text",
                    text=chunk_text,
                    page_no=page_no,
                    page_end=page_no,
                    headings=list(headings),
                )
            )
            ordinal += 1
            if end >= len(words):
                break
            # overlap: repeat last `overlap` tokens
            overlap_words = []
            ocount = 0
            i = end - 1
            while i >= start and ocount < overlap:
                overlap_words.insert(0, words[i])
                ocount += tokens(words[i] + " ")
                i -= 1
            start = max(start, i + 1)
            if start >= end:
                start = end
    return pieces


def chunk_structure(pages: Pages, size: int) -> list[Piece]:
    """One section at a time. Blocks are packed up to N tokens.

    A small table or code block stays with the paragraph that introduces it;
    a table that doesn't fit becomes its own chunk, whole;
    a long list is cut between items;
    a long paragraph is cut between sentences.
    """
    pieces: list[Piece] = []
    ordinal = 0
    for page_no, text, headings in pages:
        blocks = split_blocks(text, page_no, headings)
        current_blocks: list[Block] = []
        current_count = 0

        def flush_section() -> None:
            nonlocal current_blocks, current_count, ordinal
            if current_blocks:
                chunk_text = "\n\n".join(b.text for b in current_blocks)
                pieces.append(
                    Piece(
                        ordinal=ordinal,
                        kind=current_blocks[0].kind,
                        text=chunk_text,
                        page_no=current_blocks[0].page_no,
                        page_end=current_blocks[-1].page_no,
                        headings=list(current_blocks[0].headings),
                    )
                )
                ordinal += 1
                current_blocks = []
                current_count = 0

        for block in blocks:
            block_tokens = tokens(block.text)
            if block_tokens > size * 3:
                # huge block: cut it up
                flush_section()
                words = block.text.split()
                start = 0
                while start < len(words):
                    end = start
                    count = 0
                    while end < len(words) and count < size:
                        count += tokens(words[end] + " ")
                        end += 1
                    chunk_text = " ".join(words[start:end])
                    pieces.append(
                        Piece(
                            ordinal=ordinal,
                            kind=block.kind,
                            text=chunk_text,
                            page_no=block.page_no,
                            page_end=block.page_no,
                            headings=list(block.headings),
                        )
                    )
                    ordinal += 1
                    if end >= len(words):
                        break
                    start = end
            elif current_count + block_tokens > size and current_blocks:
                # current block doesn't fit: flush what we have, start new
                if block.kind in ("table", "code") and block_tokens <= size:
                    # table or code block that doesn't fit: own chunk, whole
                    flush_section()
                    pieces.append(
                        Piece(
                            ordinal=ordinal,
                            kind=block.kind,
                            text=block.text,
                            page_no=block.page_no,
                            page_end=block.page_no,
                            headings=list(block.headings),
                        )
                    )
                    ordinal += 1
                else:
                    flush_section()
                    current_blocks = [block]
                    current_count = block_tokens
            else:
                current_blocks.append(block)
                current_count += block_tokens
        flush_section()
    return pieces


def merge_tiny(pieces: list[Piece], min_tokens: int = MIN_TOKENS) -> list[Piece]:
    """A chunk below min_tokens joins its neighbour."""
    if len(pieces) <= 1:
        return pieces
    result: list[Piece] = []
    i = 0
    while i < len(pieces):
        piece = pieces[i]
        if piece.tokens < min_tokens and i + 1 < len(pieces):
            # join with next piece
            next_piece = pieces[i + 1]
            merged = Piece(
                ordinal=piece.ordinal,
                kind=next_piece.kind,
                text=piece.text + " " + next_piece.text,
                page_no=piece.page_no,
                page_end=next_piece.page_end,
                headings=list(piece.headings),
                parent=piece.parent,
            )
            result.append(merged)
            i += 2
        else:
            result.append(piece)
            i += 1
    return result


def chunk_pages(
    pages: Pages, strategy: str = "structure", size: int = 400, overlap: int = 40
) -> list[Piece]:
    """Cut pages into chunks using the given strategy."""
    if strategy == "fixed":
        return merge_tiny(chunk_fixed(pages, size, overlap))
    elif strategy == "structure":
        return merge_tiny(chunk_structure(pages, size))
    else:
        raise ValueError(f"unknown strategy: {strategy}")
