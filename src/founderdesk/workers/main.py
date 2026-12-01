"""The worker process: takes jobs from Redis one by one."""

import logging

from arq.connections import RedisSettings

from founderdesk.config import get_settings
from founderdesk.db.ingest_jobs import IngestJobRepository
from founderdesk.db.session import make_engine, make_sessionmaker
from founderdesk.ingest.embed import TokenPace, build_embedder
from founderdesk.workers.ingest import ingest_document
from founderdesk.workers.queue import Queue

logger = logging.getLogger("founderdesk.workers.main")


async def startup(ctx: dict) -> None:
    settings = get_settings()
    ctx["settings"] = settings

    engine = make_engine(settings)
    try:
        async with make_sessionmaker(engine)() as session:
            repo = IngestJobRepository(session)
            items = await repo.claim_all_queued()
            await session.commit()
    finally:
        await engine.dispose()

    queued = await Queue(ctx["redis"]).put([item.id for item in items])
    logger.info("worker ready, %d unfinished item(s) re-queued", queued)
    ctx["embedder"] = build_embedder(settings)
    ctx["embed_pace"] = TokenPace(settings.embed_tpm)


async def shutdown(ctx: dict) -> None:
    embedder = ctx.get("embedder")
    if hasattr(embedder, "aclose"):
        await embedder.aclose()


class WorkerSettings:
    functions = [ingest_document]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    on_startup = startup
    on_shutdown = shutdown
