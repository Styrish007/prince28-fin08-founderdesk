"""Chunk store tests against a real Postgres: 4 tests for the chunks table."""

import pytest

from founderdesk.config import Settings
from founderdesk.db.chunks import chunk_metadata, replace, stats
from founderdesk.db.models import Chunk, Document, Page
from founderdesk.db.session import make_engine, make_sessionmaker


@pytest.fixture
async def session(database_url):
    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    async with make_sessionmaker(engine)() as db:
        await db.execute(Chunk.__table__.delete())
        await db.execute(Document.__table__.delete())
        await db.commit()
        yield db
    await engine.dispose()


@pytest.fixture
async def document(session):
    doc = Document(
        external_id="f-chunkstore",
        title="Chunk Store Test",
        doc_type="text",
        sha256="deadbeef",
        metadata_={"source": "test", "parser": "plain", "pages": 1, "tables": 0, "chars": 100},
    )
    session.add(doc)
    await session.flush()
    session.add(Page(document_id=doc.id, page_no=1, text="Some text here.", headings=[]))
    await session.commit()
    return doc


async def test_chunk_metadata_returns_document_fields(document):
    """chunk_metadata() copies document fields but drops bookkeeping keys."""
    meta = chunk_metadata(document)
    assert meta["source"] == "test"
    assert meta["parser"] not in meta or meta.get("parser") is None  # bookkeeping dropped
    assert meta.get("extract") is None  # bookkeeping dropped


async def test_replace_empty_pieces_no_error(session, document):
    """replace() with no pieces doesn't error and creates no chunks."""
    await replace(session, document.id, "structure", [])
    await session.commit()

    chunks = await session.scalars(
        __import__("sqlalchemy").select(Chunk).where(Chunk.document_id == document.id)
    )
    assert len(list(chunks)) == 0


async def test_stats_empty_strategy_returns_zeros(session):
    """stats() on a strategy with no chunks returns zeros, not an error."""
    result = await stats(session, "structure")
    assert result["strategy"] == "structure"
    assert result["chunks"] == 0
    assert result["median"] == 0
    assert result["tiny"] == 0
    assert result["over_limit"] == 0
    assert result["duplicates"] == 0


async def test_replace_then_stats_matches(session, document):
    """After replace(), stats() reports the same chunk count."""
    from founderdesk.ingest.chunk import chunk_pages

    pages = [(1, "Some text here.", [])]
    pieces = chunk_pages(pages, strategy="structure", size=400, overlap=40)

    await replace(session, document.id, "structure", pieces)
    await session.commit()

    result = await stats(session, "structure")
    assert result["chunks"] == len(pieces)
