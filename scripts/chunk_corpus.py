"""Cut every parsed document into chunks, for both strategies.

uv run python scripts/chunk_corpus.py --strategy structure
uv run python scripts/chunk_corpus.py --strategy fixed
uv run python scripts/chunk_corpus.py --strategy structure --rebuild   # redo even if chunks exist
uv run python scripts/chunk_corpus.py --strategy structure --tokens 250 --rebuild
"""

import argparse
import asyncio
import time
from collections import Counter

from sqlalchemy import select

from founderdesk.config import get_settings
from founderdesk.db.chunks import chunk_metadata, replace
from founderdesk.db.models import Chunk, Document, Page
from founderdesk.db.session import make_engine, make_sessionmaker
from founderdesk.ingest.chunk import chunk_pages


async def run(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings)
    started = time.perf_counter()
    counts = Counter[str]()

    async with make_sessionmaker(engine)() as session:
        # all parsed documents (have pages, doc_type != "record")
        docs = await session.scalars(
            select(Document).where(Document.doc_type != "record").order_by(Document.external_id)
        )
        documents = list(docs)

        for document in documents:
            # idempotency: skip if chunks of this strategy already exist, unless --rebuild
            existing = await session.scalar(
                select(Chunk)
                .where(Chunk.document_id == document.id, Chunk.strategy == args.strategy)
                .limit(1)
            )
            if existing is not None and not args.rebuild:
                counts["already_chunked"] += 1
                continue

            # get pages for this document
            pages_rows = await session.scalars(
                select(Page).where(Page.document_id == document.id).order_by(Page.page_no)
            )
            pages = [(p.page_no, p.text, list(p.headings or [])) for p in pages_rows]

            if not pages:
                counts["no_pages"] += 1
                continue

            # chunk the pages
            pieces = chunk_pages(
                pages, strategy=args.strategy, size=args.tokens, overlap=args.overlap
            )

            # attach metadata from document
            meta = chunk_metadata(document)
            for piece in pieces:
                piece.metadata = meta

            # store (replace any existing chunks of this strategy for this document)
            await replace(session, document.id, args.strategy, pieces)
            counts["chunked"] += 1
            counts["chunks"] += len(pieces)

        await session.commit()

    await engine.dispose()
    took = time.perf_counter() - started
    summary = " ".join(f"{name}={count}" for name, count in sorted(counts.items()))
    print(f"{args.strategy}: documents={len(documents)} {summary} seconds={took:.1f}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument(
        "--strategy",
        choices=["fixed", "structure"],
        default="structure",
        help="chunking strategy to use",
    )
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="redo chunks even if they already exist",
    )
    parser.add_argument(
        "--tokens",
        type=int,
        default=400,
        help="max tokens per chunk",
    )
    parser.add_argument(
        "--overlap",
        type=int,
        default=40,
        help="overlap tokens for fixed strategy",
    )
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
