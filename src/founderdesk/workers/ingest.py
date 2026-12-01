"""One job = one document: get the file, parse it, extract its record, store everything.

A job can run twice (the worker died, or a retry). That is safe, because every step first
checks what is already in the database: a document is identified by its content hash.

After parse and store, the document is chunked (idempotent). Extraction follows: if it
fails, the document is still chunked and searchable, only then set aside. When extraction
succeeds on a later retry, chunk metadata is refreshed from the enriched record.
After chunking, the document is embedded: each new chunk text gets a vector, cached by
(text, model, size) so it is never embedded twice.
"""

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
from founderdesk.db.chunks import refresh_metadata
from founderdesk.db.chunks import replace as replace_chunks
from founderdesk.db.models import Document, IngestItem
from founderdesk.db.session import make_engine, make_sessionmaker
from founderdesk.ingest.chunk import chunk_pages
from founderdesk.ingest.embed import EmbeddingError, TokenPace, build_embedder, embed_chunks
from founderdesk.ingest.fetch import HostGate, Manifest, Robots, fetch_one
from founderdesk.ingest.parse import ParseError, parse_file
from founderdesk.ingest.store import document_id, save_document, save_failure

logger = logging.getLogger("founderdesk.workers.ingest")


class Permanent(Exception):
    """The error for things that will never work. Goes straight to the dead-letter list."""

    pass


# Rate limiter: at most ingest_rpm model calls a minute, shared by all jobs of the worker.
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


class Pace:
    """At most `per_minute` passes a minute, shared by all jobs of this worker (backpressure)."""

    def __init__(self, per_minute: float, clock=time.monotonic, sleep=asyncio.sleep) -> None:
        self._gap, self._clock, self._sleep = 60 / per_minute, clock, sleep
        self._next = 0.0

    async def wait(self) -> None:
        now = self._clock()
        delay = max(0.0, self._next - now)
        self._next = max(now, self._next) + self._gap
        if delay:
            await self._sleep(delay)


async def get_file(record: dict) -> Path:
    """The file from data/raw/ if it's there; otherwise download it politely."""
    path = Path(record["path"])
    if path.is_file():
        return path
    if record.get("via") == "manual":
        raise Permanent(
            f"download: {record['path']} downloaded by hand: "
            "this file exists only on the laptop that has it"
        )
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
    ctx: dict | None = None,
) -> str:
    """Get the file, hash it, parse unless the document exists, extract unless current.

    After chunking, embed the document's new chunk texts (idempotent). A 429 or timeout
    from the embedding model is temporary and retried; a 401 or 404 is permanent.

    Returns "done" when work was completed, "skipped" when nothing new to do.
    """
    settings = ctx.get("settings") if ctx else None
    if settings is None:
        settings = get_settings()

    did_work = False
    extraction_done = False

    # Get the file and hash it to identify the document by content.
    item_row = await session.get(IngestItem, item_id)
    via = item_row.via if item_row else "http"

    record = {
        "path": item_path,
        "url": "",
        "source": "",
        "licence": "",
        "title": "",
        "via": via,
        "sha256": "",
    }

    try:
        full_path = await get_file(record)
    except Permanent as exc:
        await save_failure(session, record, ParseError("download", str(exc)))
        raise
    sha = hashlib.sha256(full_path.read_bytes()).hexdigest()
    external_id = document_id(sha)
    record["sha256"] = sha
    document = await session.scalar(select(Document).where(Document.external_id == external_id))
    if document is None:
        did_work = True
        # Parse unless the document exists.
        try:
            parsed = parse_file(full_path)
        except ParseError as error:
            await save_failure(session, record, error)
            raise Permanent(f"parse: {error.reason}") from error

        # Store the document.
        record["title"] = parsed.title
        await save_document(session, record, parsed)

        # Re-fetch the document now that it is committed, to get its id.
        document = await session.scalar(select(Document).where(Document.external_id == external_id))
        if document is None:
            raise Permanent("chunk: document not found after save")

        # Chunk the document (always runs).
        pages = [(p.page_no, p.text, list(p.headings)) for p in parsed.pages]
        pieces = chunk_pages(
            pages,
            strategy=settings.chunk_strategy,
            size=settings.chunk_tokens,
            overlap=settings.chunk_overlap,
        )
        await replace_chunks(session, document.id, settings.chunk_strategy, pieces)

        # Extract unless its record is current.
        await pace()
        prompt_path = Path("prompts/extract_v1.md")
        if not prompt_path.is_file():
            raise Permanent("extract: no prompt file")
        prompt = prompt_path.read_text(encoding="utf-8")
        gateway = ctx.get("gateway") if ctx else None
        if gateway is None or gateway.settings is None:
            from founderdesk.llm.gateway import LLMGateway

            settings = ctx.get("settings") if ctx else None
            if settings is None:
                settings = get_settings()
            providers = gateway.providers if gateway and gateway.providers else None
            gateway = LLMGateway(settings, providers=providers)
        try:
            reply = await gateway.generate(
                [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": "\n".join(p.text for p in parsed.pages)},
                ],
                response_format={"type": "json_object"},
            )
        except Exception:
            # Extraction failed: document is still chunked and searchable, only then set aside.
            raise

        try:
            data = json.loads(reply.text)
        except json.JSONDecodeError:
            raise Permanent("extract: no JSON in reply") from None

        schema = ctx.get("extract", {}).get("schema") if ctx else None
        if schema is None:
            from founderdesk.llm.doc_meta import DocMeta

            schema = DocMeta
        try:
            schema(**data)
        except Exception as exc:
            raise Permanent(f"extract: validation failed: {exc}") from exc

        # Extraction succeeded: update the document and refresh chunk metadata.
        record["metadata"] = data
        await save_document(session, record, parsed)
        await refresh_metadata(session, document, settings.chunk_strategy)
        extraction_done = True

    # If document already existed, check if extraction needs to be redone.
    task = ctx.get("extract") if ctx else None
    if document is not None and task and not extraction_done:
        note = document.metadata_.get("extract") or {}
        if note.get("prompt") != task["version"] or "error" in note:
            did_work = True
            # Get pages from database for extraction
            from founderdesk.db.models import Page

            page_rows = await session.scalars(
                select(Page).where(Page.document_id == document.id).order_by(Page.page_no)
            )
            db_pages = list(page_rows)
            pages_text = "\n".join(p.text for p in db_pages)

            await pace()
            prompt_path = Path("prompts/extract_v1.md")
            if not prompt_path.is_file():
                raise Permanent("extract: no prompt file")
            prompt = prompt_path.read_text(encoding="utf-8")
            gateway = ctx.get("gateway") if ctx else None
            if gateway is None or gateway.settings is None:
                from founderdesk.llm.gateway import LLMGateway

                settings = ctx.get("settings") if ctx else None
                if settings is None:
                    settings = get_settings()
                providers = gateway.providers if gateway and gateway.providers else None
                gateway = LLMGateway(settings, providers=providers)
            try:
                reply = await gateway.generate(
                    [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": pages_text},
                    ],
                    response_format={"type": "json_object"},
                )
            except Exception:
                raise

            try:
                data = json.loads(reply.text)
            except json.JSONDecodeError:
                raise Permanent("extract: no JSON in reply") from None

            schema = task.get("schema")
            if schema is None:
                from founderdesk.llm.doc_meta import DocMeta

                schema = DocMeta
            try:
                schema(**data)
            except Exception as exc:
                raise Permanent(f"extract: validation failed: {exc}") from exc

            # Update document metadata
            document.metadata_ = dict(document.metadata_ or {})
            document.metadata_.update(data)
            document.metadata_["extract"] = {
                "prompt": task["version"],
                "schema": getattr(schema, "__name__", "DocMeta"),
                "chars": task.get("chars", 6000),
            }
            await session.flush()

            # Refresh chunk metadata
            await refresh_metadata(session, document, settings.chunk_strategy)

    # Embed the document's new chunk texts (idempotent).
    embedder = ctx.get("embedder") if ctx else None
    if embedder is None:
        embedder = build_embedder(settings)
    if embedder:
        try:
            made = await embed_chunks(
                session,
                embedder,
                settings.chunk_strategy,
                batch=settings.embed_batch,
                pace=TokenPace(settings.embed_tpm),
                document_id=document.id,
            )
        except EmbeddingError as error:
            if error.status in (400, 401, 403, 404):
                # A wrong key or model: retrying won't help, straight to dead letter.
                raise Permanent(f"embed: {error}") from error
            # 429, 5xx, network: the queue tries again in 30 s.
            raise
        if made["embedded"]:
            logger.info("embedded=%s document=%s path=%s", made["embedded"], document.id, item_path)
            did_work = True
    return "done" if did_work else "skipped"


async def ingest_document(ctx, item_id: int) -> str:
    """One arq job: process one document, deciding done / failed / retry.

    Counts the start in Postgres, runs process(), and on failure decides whether
    to retry (raise Retry) or set aside for good (Permanent).

    Returns "done", "skipped", "failed", or "ignored".
    """
    from founderdesk.db.ingest_jobs import IngestJobRepository

    settings = get_settings()
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)

    async with sessionmaker() as session:
        repo = IngestJobRepository(session)
        item = await repo.get_item(item_id)
        if item is None or item.status not in ("queued", "running"):
            return "ignored"

        item.status = "running"
        item.attempts = (item.attempts or 0) + 1
        item.updated_at = datetime.now(UTC)
        await session.flush()

        if item.attempts >= 3:
            item.status = "failed"
            item.error = f"gave up after {item.attempts} tries: never finished"
            await session.commit()
            return "failed"

        try:
            status = await process(item_id, item.path, session, ctx)
            item.status = status
            item.error = ""
            # Set pages from document metadata
            full_path = Path(item.path)
            if full_path.is_file():
                sha = hashlib.sha256(full_path.read_bytes()).hexdigest()
                ext_id = document_id(sha)
                doc = await session.scalar(select(Document).where(Document.external_id == ext_id))
                if doc:
                    item.pages = int(doc.metadata_.get("pages", 0) or 0)
            await session.commit()
            logger.info("done item=%s path=%s status=%s", item_id, item.path, status)
            return status
        except Permanent as exc:
            item.status = "failed"
            item.error = str(exc)
            await session.commit()
            logger.warning("permanent item=%s path=%s error=%s", item_id, item.path, exc)
            return "failed"
        except Exception as exc:
            item.status = "queued"
            item.error = str(exc)
            await session.commit()
            delay = 30.0 if item.attempts < 2 else 60.0
            logger.warning("retry item=%s path=%s error=%s in %ss", item_id, item.path, exc, delay)
            raise Retry(delay) from None
        finally:
            await engine.dispose()
