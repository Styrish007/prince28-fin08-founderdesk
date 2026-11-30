"""Ingest job tests against a real Postgres: the four-test checklist, plus chunking."""

import pytest
from sqlalchemy import select

from founderdesk.config import Settings
from founderdesk.db.chunks import refresh_metadata, replace, stats
from founderdesk.db.ingest_jobs import IngestJobRepository
from founderdesk.db.models import Chunk, Document, IngestItem, IngestJob, Page
from founderdesk.db.session import make_engine, make_sessionmaker


@pytest.fixture
async def session(database_url):
    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    async with make_sessionmaker(engine)() as db:
        await db.execute(Chunk.__table__.delete())
        await db.execute(Page.__table__.delete())
        await db.execute(Document.__table__.delete())
        await db.execute(IngestItem.__table__.delete())
        await db.execute(IngestJob.__table__.delete())
        await db.commit()
        yield db
    await engine.dispose()


@pytest.fixture
async def document(session):
    """A parsed document with two pages, ready for chunking."""
    doc = Document(
        external_id="f-test123",
        title="Test Doc",
        doc_type="text",
        sha256="abc123",
        metadata_={"source": "test", "parser": "plain", "pages": 2, "tables": 0, "chars": 200},
    )
    session.add(doc)
    await session.flush()
    session.add_all(
        [
            Page(
                document_id=doc.id,
                page_no=1,
                text="# Heading\n\nPage one text.",
                headings=["Heading"],
            ),
            Page(
                document_id=doc.id,
                page_no=2,
                text="Page two text continues here.",
                headings=["Heading"],
            ),
        ]
    )
    await session.commit()
    return doc


async def test_create_and_get_job(session):
    """A job can be created and read back."""
    repo = IngestJobRepository(session)
    await repo.create_job("job-1", items_total=10)
    await session.commit()

    got = await repo.get_job("job-1")
    assert got is not None
    assert got.id == "job-1"
    assert got.status == "queued"
    assert got.items_total == 10


async def test_claim_one_marks_running(session):
    """claim_one() marks a queued item as running and bumps attempts."""
    repo = IngestJobRepository(session)
    await repo.create_job("job-1", items_total=2)
    await repo.save_item("job-1", "data/raw/a.html", status="queued")
    await repo.save_item("job-1", "data/raw/b.html", status="queued")
    await session.commit()

    item = await repo.claim_one()
    assert item is not None
    assert item.status == "running"
    assert item.attempts == 1


async def test_save_item_and_counts(session):
    """save_item() stores results; item_counts() tallies by status."""
    repo = IngestJobRepository(session)
    await repo.create_job("job-1", items_total=3)
    await repo.save_item("job-1", "data/raw/a.html", status="done")
    await repo.save_item("job-1", "data/raw/b.html", status="failed", error="parse: no_text_layer")
    await repo.save_item("job-1", "data/raw/c.html", status="skipped")
    await session.commit()

    counts = await repo.item_counts("job-1")
    assert counts["done"] == 1
    assert counts["failed"] == 1
    assert counts["skipped"] == 1


async def test_update_job_status(session):
    """update_job() changes status and counters."""
    repo = IngestJobRepository(session)
    await repo.create_job("job-1", items_total=5)
    await session.commit()

    await repo.update_job("job-1", status="running", items_done=2, items_failed=1)
    await session.commit()

    got = await repo.get_job("job-1")
    assert got.status == "running"
    assert got.items_done == 2
    assert got.items_failed == 1


async def test_chunks_stored_and_idempotent(session, document):
    """replace() stores chunks and running it twice does not duplicate them."""
    from founderdesk.ingest.chunk import chunk_pages

    pages = [
        (1, "# Heading\n\nPage one text.", ["Heading"]),
        (2, "Page two text continues here.", ["Heading"]),
    ]
    pieces = chunk_pages(pages, strategy="structure", size=400, overlap=40)

    await replace(session, document.id, "structure", pieces)
    await session.commit()

    chunks = list(await session.scalars(select(Chunk).where(Chunk.document_id == document.id)))
    assert len(chunks) >= 1

    # Run replace again: no duplicates
    await replace(session, document.id, "structure", pieces)
    await session.commit()

    chunks2 = list(await session.scalars(select(Chunk).where(Chunk.document_id == document.id)))
    assert len(chunks2) == len(chunks)


async def test_chunk_stats(session, document):
    """stats() returns per-strategy numbers."""
    from founderdesk.ingest.chunk import chunk_pages

    pages = [
        (1, "# Heading\n\nPage one text.", ["Heading"]),
        (2, "Page two text continues here.", ["Heading"]),
    ]
    pieces = chunk_pages(pages, strategy="structure", size=400, overlap=40)

    await replace(session, document.id, "structure", pieces)
    await session.commit()

    result = await stats(session, "structure")
    assert result["strategy"] == "structure"
    assert result["chunks"] >= 1
    assert result["median"] >= 1


async def test_refresh_metadata(session, document):
    """refresh_metadata() copies document metadata onto chunks."""
    from founderdesk.ingest.chunk import chunk_pages

    pages = [(1, "# Heading\n\nPage one text.", ["Heading"])]
    pieces = chunk_pages(pages, strategy="structure", size=400, overlap=40)

    await replace(session, document.id, "structure", pieces)
    await session.commit()

    # Change document metadata and refresh
    document.metadata_ = {"source": "updated", "year": 2025}
    await session.commit()
    await refresh_metadata(session, document, "structure")

    chunks = await session.scalars(select(Chunk).where(Chunk.document_id == document.id))
    for chunk in chunks:
        assert chunk.metadata_.get("source") == "updated"
        assert chunk.metadata_.get("year") == 2025
