"""Ask, parse, validate, repair, store: metadata extraction pipeline."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from founderdesk.db.models import Document, Page
from founderdesk.llm.classify import latest_version
from founderdesk.llm.gateway import LLMGateway

logger = logging.getLogger("founderdesk.llm.extract")

PROMPT_DIR = Path("prompts")
MAX_ATTEMPTS = 3


def _load_prompt(version: str | None = None) -> str:
    """Load the extraction prompt for ``version`` (e.g. ``extract_v1``)."""
    if version is None:
        path = latest_version("extract")
        if path is None:
            raise FileNotFoundError("no prompt file prompts/extract_v1.md")
    else:
        path = PROMPT_DIR / f"{version}.md"
    return path.read_text(encoding="utf-8")


def _parse_json(text: str) -> dict | None:
    """Parse a JSON object from the model's reply, forgiving of Markdown fences."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:-1]) if len(lines) > 2 else text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


MAX_TEXT_CHARS = 12000  # truncate long documents to avoid provider payload limits


class ExtractResult:
    def __init__(self, record=None, errors=None):
        self.record = record
        self.errors = errors or []


async def document_text(session: AsyncSession, document: Document, chars: int) -> str:
    """Get concatenated page text for a document, truncated to ``chars`` characters."""
    pages = await session.scalars(
        select(Page).where(Page.document_id == document.id).order_by(Page.page_no)
    )
    text = "\n".join(p.text for p in pages)
    return text[:MAX_TEXT_CHARS] if len(text) > MAX_TEXT_CHARS else text


async def extract(
    gateway: LLMGateway,
    schema: type,
    prompt: str,
    version: str,
    title: str,
    text: str,
) -> ExtractResult:
    """Extract metadata from document text using the gateway."""
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": text},
    ]
    try:
        reply = await gateway.generate(messages, response_format={"type": "json_object"})
    except Exception as exc:
        return ExtractResult(record=None, errors=[str(exc)])

    try:
        data = json.loads(reply.text)
    except json.JSONDecodeError:
        return ExtractResult(record=None, errors=["no JSON in reply"])

    try:
        record = schema(**data)
    except Exception as exc:
        return ExtractResult(record=None, errors=[f"validation failed: {exc}"])

    return ExtractResult(record=record, errors=[])


async def pending(
    session: AsyncSession,
    prompt_version: str,
) -> list[tuple[int, str, str]]:
    """Return documents not yet processed by this prompt version.

    Each item is ``(document_id, title, concatenated_page_text)``.
    """
    subq = (
        select(Page.document_id, func.string_agg(Page.text, " ").label("full_text"))
        .group_by(Page.document_id)
        .subquery()
    )
    stmt = (
        select(Document.id, Document.title, subq.c.full_text)
        .join(subq, Document.id == subq.c.document_id)
        .where(Document.doc_type != "record")
        .where(~Document.metadata_.contains({"extract": {"prompt": prompt_version}}))
    )
    result = await session.execute(stmt)
    return [(row[0], row[1], row[2] or "") for row in result]


async def save(
    session: AsyncSession,
    document: Document,
    result: ExtractResult,
    version: str,
) -> None:
    """Save extraction result to document metadata."""
    meta = dict(document.metadata_ or {})
    meta["extract"] = {
        "prompt": version,
        "schema": getattr(result.record, "__class__", type(None)).__name__
        if result.record
        else None,
        "record": result.record.model_dump() if result.record else None,
        "errors": result.errors,
    }
    document.metadata_ = meta
    await session.flush()


async def run(
    gateway: LLMGateway,
    session: AsyncSession,
    prompt_version: str | None = None,
    rpm: int = 12,
) -> dict:
    """Process all pending documents.

    Paces calls at ``rpm`` per minute. Stops when no model can answer twice
    in a row. Returns a stats dict.
    """
    if prompt_version is None:
        path = latest_version("extract")
        if path is None:
            raise FileNotFoundError("no prompt file prompts/extract_v1.md")
        prompt_version = path.stem

    prompt = _load_prompt(prompt_version)
    docs = await pending(session, prompt_version)

    stats = {"ok": 0, "repaired": 0, "failed": 0, "total": len(docs)}
    consecutive_failures = 0
    min_interval = 60.0 / rpm

    for doc_id, title, text in docs:
        start = time.monotonic()
        try:
            record = await extract(gateway, text, prompt)
            if record is None:
                stats["failed"] += 1
                consecutive_failures += 1
                await save(session, doc_id, None, prompt_version, error="no model could answer")
                logger.info("failed %s %s", doc_id, title)
            else:
                stats["ok"] += 1
                consecutive_failures = 0
                await save(session, doc_id, record, prompt_version)
                logger.info("ok %s %s", doc_id, title)
        except Exception:
            stats["failed"] += 1
            consecutive_failures += 1
            await save(session, doc_id, None, prompt_version, error="no model could answer")
            logger.info("failed %s %s (unavailable)", doc_id, title)

        if consecutive_failures >= 2:
            logger.info("stopped: no model can answer twice in a row")
            break

        elapsed = time.monotonic() - start
        if elapsed < min_interval:
            await asyncio.sleep(min_interval - elapsed)

    await session.commit()
    return stats
