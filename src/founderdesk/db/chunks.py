"""All SQL for the chunks table. Endpoints and workers never write SQL themselves."""

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from founderdesk.db.models import Chunk, Document


def chunk_metadata(document: Document) -> dict:
    """What every chunk copies from its document: a filtered copy of document metadata.

    Bookkeeping keys (extract, parser, chars) stay behind — they belong to the document,
    not to each chunk.
    """
    meta = dict(document.metadata_ or {})
    for key in ("extract", "parser", "chars"):
        meta.pop(key, None)
    return meta


async def replace(session: AsyncSession, document_id: int, strategy: str, pieces: list) -> None:
    """Delete this document's chunks of one strategy and write the new ones, in one transaction.

    Idempotent: run it twice, same rows, never doubled.
    """
    await session.execute(
        delete(Chunk).where(Chunk.document_id == document_id, Chunk.strategy == strategy)
    )
    for ordinal, piece in enumerate(pieces):
        session.add(
            Chunk(
                document_id=document_id,
                strategy=strategy,
                kind=piece.kind,
                ordinal=ordinal,
                tokens=piece.tokens,
                sha256=piece.sha256,
                text=piece.text,
                page_no=piece.page_no,
                page_end=piece.page_end,
                headings=piece.headings,
                metadata_=dict(getattr(piece, "metadata", {}) or {}),
                parent_id=piece.parent,
            )
        )
    await session.flush()


async def stats(session: AsyncSession, strategy: str) -> dict:
    """Chunk statistics for one strategy: median, p10, p90, tiny,
    over-limit, duplicates, top doc."""
    rows = await session.scalars(
        select(Chunk.tokens).where(Chunk.strategy == strategy).order_by(Chunk.tokens)
    )
    tokens = list(rows)
    count = len(tokens)
    if count == 0:
        return {
            "strategy": strategy,
            "chunks": 0,
            "median": 0,
            "p10": 0,
            "p90": 0,
            "tiny": 0,
            "over_limit": 0,
            "duplicates": 0,
            "top_document": "",
            "top_document_chunks": 0,
        }

    def percentile(sorted_vals, p):
        k = (len(sorted_vals) - 1) * p / 100
        f = int(k)
        c = min(f + 1, len(sorted_vals) - 1)
        if f == c:
            return sorted_vals[f]
        return sorted_vals[f] + (k - f) * (sorted_vals[c] - sorted_vals[f])

    from founderdesk.ingest.chunk import MIN_TOKENS

    tiny = sum(1 for t in tokens if t < MIN_TOKENS)

    # chunks over the limit: use chunk_tokens from settings
    from founderdesk.config import get_settings

    settings = get_settings()
    over_limit = sum(1 for t in tokens if t > settings.chunk_tokens)

    # exact duplicates: same sha256 appearing more than once
    dup_rows = await session.execute(
        select(Chunk.sha256, func.count(Chunk.id))
        .where(Chunk.strategy == strategy)
        .group_by(Chunk.sha256)
        .having(func.count(Chunk.id) > 1)
    )
    duplicates = sum(count for _, count in dup_rows)

    # document with the most chunks
    top_rows = await session.execute(
        select(Chunk.document_id, func.count(Chunk.id))
        .where(Chunk.strategy == strategy)
        .group_by(Chunk.document_id)
        .order_by(func.count(Chunk.id).desc())
        .limit(1)
    )
    top_doc_id, top_count = next(iter(top_rows), (None, 0))
    top_document = ""
    if top_doc_id is not None:
        doc = await session.get(Document, top_doc_id)
        top_document = doc.external_id if doc else str(top_doc_id)

    return {
        "strategy": strategy,
        "chunks": count,
        "median": int(percentile(tokens, 50)),
        "p10": int(percentile(tokens, 10)),
        "p90": int(percentile(tokens, 90)),
        "tiny": tiny,
        "over_limit": over_limit,
        "duplicates": duplicates,
        "top_document": top_document,
        "top_document_chunks": top_count,
    }


async def refresh_metadata(session: AsyncSession, document: Document, strategy: str) -> None:
    """Copy the document's current metadata onto all its chunks of one strategy.

    Used when extraction succeeds after a previous failure (--retry-failed),
    so chunks carry the enriched record fields.
    """
    meta = chunk_metadata(document)
    await session.execute(
        Chunk.__table__.update()
        .where(Chunk.document_id == document.id, Chunk.strategy == strategy)
        .values(metadata=meta)
    )
    await session.flush()


class ChunkRepository:
    """Repository-style wrapper around the chunks SQL functions."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def replace(self, document: Document, strategy: str, pieces: list) -> None:
        from founderdesk.db.chunks import replace as _replace

        await _replace(self.session, document.id, strategy, pieces)

    async def exists(self, document_id: int, strategy: str) -> bool:
        result = await self.session.scalar(
            select(Chunk)
            .where(Chunk.document_id == document_id, Chunk.strategy == strategy)
            .limit(1)
        )
        return result is not None

    async def pages(self, document_id: int) -> list[tuple[int, str, list[str]]]:
        from founderdesk.db.models import Page

        rows = await self.session.scalars(
            select(Page).where(Page.document_id == document_id).order_by(Page.page_no)
        )
        return [(p.page_no, p.text, list(p.headings or [])) for p in rows]

    async def refresh_metadata(self, document: Document, strategy: str) -> None:
        await refresh_metadata(self.session, document, strategy)
