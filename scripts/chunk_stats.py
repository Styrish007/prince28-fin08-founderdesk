"""Measure chunk stats for both strategies, write to NOTES.md, and spot check chunks.

uv run python scripts/chunk_stats.py
uv run python scripts/chunk_stats.py --spot 5
uv run python scripts/chunk_stats.py --spot 5 --strategy fixed
"""

import argparse
import asyncio
from pathlib import Path

from sqlalchemy import select

from founderdesk.config import get_settings
from founderdesk.db.chunks import stats as chunks_stats
from founderdesk.db.models import Chunk, Document
from founderdesk.db.session import make_engine, make_sessionmaker

NOTES = Path("NOTES.md")
START = "<!-- chunks:start -->"
END = "<!-- chunks:end -->"


def build_notes_table(results: list[dict]) -> str:
    """Markdown table of stats results."""
    lines = [
        "| Strategy | Chunks | Median | p10 | p90 | Tiny | Over limit |",
        "| Duplicates | Top document | Top chunks |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(
            f"| {r['strategy']} | {r['chunks']} | {r['median']} | {r['p10']} | {r['p90']} | "
            f"{r['tiny']} | {r['over_limit']} | {r['duplicates']} | {r['top_document']} | "
            f"{r['top_document_chunks']} |"
        )
    return "\n".join(lines)


def write_notes(table: str) -> None:
    """Write (or replace) the table between the chunks markers in NOTES.md."""
    text = NOTES.read_text(encoding="utf-8") if NOTES.exists() else ""
    block = f"{START}\n{table}\n{END}"
    if START in text and END in text:
        before = text.split(START)[0]
        after = text.split(END)[1]
        text = before + block + after
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        text += f"\n{block}\n"
    NOTES.write_text(text, encoding="utf-8")


async def spot_check(session, strategy: str, n: int = 5) -> None:
    """Print n spot check chunks for manual review."""
    pieces = await session.scalars(
        select(Chunk).where(Chunk.strategy == strategy).order_by(Chunk.id).limit(n)
    )
    chunks = list(pieces)
    if not chunks:
        print(f"No chunks found for strategy '{strategy}'.")
        return
    print(f"\n=== Spot checks: {strategy} ({len(chunks)} shown) ===")
    for piece in chunks:
        doc = await session.get(Document, piece.document_id)
        ext = doc.external_id if doc else "?"
        print(
            f"  doc={ext} page={piece.page_no} tokens={piece.tokens} "
            f"headings={piece.headings} parent={piece.parent}"
        )
        print(f"    {piece.text[:120].replace(chr(10), ' | ')}")


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings)
    async with make_sessionmaker(engine)() as session:
        results = []
        for strategy in ("structure", "fixed"):
            result = await chunks_stats(session, strategy)
            results.append(result)

        table = build_notes_table(results)
        write_notes(table)
        print(f"Written to NOTES.md between {START} and {END}")

        if args.spot:
            for strategy in ("structure", "fixed"):
                await spot_check(session, strategy, args.spot)

    await engine.dispose()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        "--spot",
        type=int,
        default=0,
        help="show N spot check chunks per strategy",
    )
    parser.add_argument(
        "--strategy",
        choices=["fixed", "structure"],
        default=None,
        help="only compute stats for this strategy",
    )
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
