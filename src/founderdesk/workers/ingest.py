"""One job = one document: parse it, store it, chunk it, extract it, and embed it."""

import asyncio
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from arq import Retry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from founderdesk.config import get_settings
from founderdesk.db.chunks import chunk_metadata, refresh_metadata
from founderdesk.db.chunks import replace as replace_chunks
from founderdesk.db.models import Chunk, Document, Page
from founderdesk.db.session import make_engine, make_sessionmaker
from founderdesk.ingest.chunk import chunk_pages
from founderdesk.ingest.embed import Embedder, EmbeddingError, TokenPace, embed_chunks
from founderdesk.ingest.fetch import HostGate, Manifest, Robots, fetch_one
from founderdesk.ingest.parse import ParsedDoc, ParseError, parse_file
from founderdesk.ingest.store import document_id, save_document

logger = logging.getLogger("founderdesk.workers.ingest")


class Permanent(Exception):
    """The error for things that will never work. Goes straight to the dead-letter list."""


_call_times: list[float] = []


async def pace() -> None:
    """Wait until a model call slot is free (ingest_rpm per minute)."""
    settings = get_settings()
    now = time.monotonic()
    while _call_times and now - _call_times[0] > 60.0:
        _call_times.pop(0)
    if len(_call_times) >= settings.ingest_rpm:
        wait = 60.0 - (now - _call_times[0])
        if wait > 0:
            await asyncio.sleep(wait)
            now = time.monotonic()
            while _call_times and now - _call_times[0] > 60.0:
                _call_times.pop(0)
    _call_times.append(time.monotonic())


async def get_file(record: dict) -> Path:
    """The file from data/raw/ if it's there; otherwise download it politely."""
    path = Path(record["path"])
    if path.is_file():
        return path

    settings = get_settings()
    async with httpx.AsyncClient(timeout=settings.llm_request_timeout) as client:
        robots = Robots(client)
        gate = HostGate(0.5)
        semaphore = asyncio.Semaphore(1)
        manifest = Manifest()
        result = await fetch_one(
            url=record["url"],
            source=record["source"],
            licence=record.get("licence", ""),
            title=record.get("title", ""),
            client=client,
            robots=robots,
            gate=gate,
            semaphore=semaphore,
            manifest=manifest,
            delay=0.5,
            max_concurrency=1,
        )
        if result.path is None:
            raise Permanent(f"download: {result.error or 'failed'}")
        return result.path


async def process(
    item_id: int,
    item_path: str,
    session: AsyncSession,
    embedder: Embedder | None = None,
    embed_pace: TokenPace | None = None,
) -> str:
    """Process one item idempotently; return done or skipped."""
    full_path = await get_file(
        {"path": item_path, "url": "", "source": "", "licence": "", "title": ""}
    )
    sha = hashlib.sha256(await asyncio.to_thread(full_path.read_bytes)).hexdigest()
    external_id = document_id(sha)
    record = {
        "path": item_path,
        "url": "",
        "source": "",
        "licence": "",
        "sha256": sha,
    }

    document = await session.scalar(select(Document).where(Document.external_id == external_id))
    parsed: ParsedDoc | None = None
    status = "skipped"
    if document is None:
        try:
            parsed = await asyncio.to_thread(parse_file, full_path)
        except ParseError as error:
            raise Permanent(f"parse: {error.reason}") from error
        record["title"] = parsed.title
        await save_document(session, record, parsed)
        document = await session.scalar(select(Document).where(Document.external_id == external_id))
        if document is None:
            raise Permanent("chunk: document not found after save")
        status = "done"

    settings = get_settings()
    existing_chunk = await session.scalar(
        select(Chunk.id)
        .where(Chunk.document_id == document.id, Chunk.strategy == settings.chunk_strategy)
        .limit(1)
    )
    if existing_chunk is None:
        stored_pages = await session.scalars(
            select(Page).where(Page.document_id == document.id).order_by(Page.page_no)
        )
        page_rows = list(stored_pages)
        if not page_rows:
            raise Permanent("chunk: document has no pages")
        pieces = chunk_pages(
            [(page.page_no, page.text, list(page.headings)) for page in page_rows],
            strategy=settings.chunk_strategy,
            size=settings.chunk_tokens,
            overlap=settings.chunk_overlap,
        )
        metadata = chunk_metadata(document)
        for piece in pieces:
            piece.metadata = metadata
        await replace_chunks(session, document.id, settings.chunk_strategy, pieces)
        await session.commit()
        status = "done"

    if parsed is not None:
        await pace()
        prompt_path = Path("prompts/extract_v1.md")
        if not prompt_path.is_file():
            raise Permanent("extract: no prompt file")
        prompt = prompt_path.read_text(encoding="utf-8")
        from founderdesk.llm.gateway import LLMGateway

        gateway = LLMGateway(settings)
        try:
            reply = await gateway.generate(
                [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": "\n".join(page.text for page in parsed.pages)},
                ],
                response_format={"type": "json_object"},
            )
        except Exception as exc:
            raise Permanent(f"extract: {exc}") from exc

        try:
            data = json.loads(reply.text)
        except json.JSONDecodeError:
            raise Permanent("extract: no JSON in reply") from None

        from founderdesk.llm.doc_meta import DocMeta

        try:
            DocMeta(**data)
        except Exception as exc:
            raise Permanent(f"extract: validation failed: {exc}") from exc

        record["metadata"] = data
        await save_document(session, record, parsed)
        await refresh_metadata(session, document, settings.chunk_strategy)

    if embedder is not None:
        try:
            result = await embed_chunks(
                session,
                embedder,
                settings.chunk_strategy,
                batch=settings.embed_batch,
                pace=embed_pace,
                document_id=document.id,
            )
        except EmbeddingError as error:
            if error.status in (400, 401, 403, 404):
                raise Permanent(f"embed: {error}") from error
            raise
        if result["embedded"]:
            status = "done"

    return status


async def ingest_document(ctx: dict, item_id: int) -> str:
    """Run one queued item, retrying transient failures and recording permanent ones."""
    from founderdesk.db.ingest_jobs import IngestJobRepository

    settings = ctx.get("settings") or get_settings()
    engine = make_engine(settings)
    try:
        async with make_sessionmaker(engine)() as session:
            repo = IngestJobRepository(session)
            item = await repo.get_item(item_id)
            if item is None or item.status != "queued":
                return "ignored"

            item.status = "running"
            item.attempts = (item.attempts or 0) + 1
            item.updated_at = datetime.now(UTC)
            attempt = item.attempts
            item_path = item.path
            await session.commit()

            try:
                item.status = await process(
                    item_id,
                    item.path,
                    session,
                    embedder=ctx.get("embedder"),
                    embed_pace=ctx.get("embed_pace"),
                )
                item.error = None
            except Permanent as error:
                await session.rollback()
                item = await repo.get_item(item_id)
                if item is None:
                    return "ignored"
                item.status = "failed"
                item.error = str(error)
            except Exception as error:
                await session.rollback()
                item = await repo.get_item(item_id)
                if item is None:
                    return "ignored"
                item.status = "queued"
                item.error = str(error)
                await session.commit()
                delay = 30.0 if attempt < 2 else 60.0
                logger.warning(
                    "retry item=%s path=%s error=%s in %ss", item_id, item_path, error, delay
                )
                raise Retry(delay) from None

            await session.commit()
            logger.info("item=%s status=%s", item_id, item.status)
            return item.status
    finally:
        await engine.dispose()
