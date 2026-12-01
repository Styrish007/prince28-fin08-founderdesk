"""The worker process:  uv run arq founderdesk.workers.main.WorkerSettings

It runs the same code as the API, with the same settings and the same database. The only
difference is where its work comes from: Redis instead of HTTP.
"""

import asyncio
import logging

from arq.worker import Worker

from founderdesk.config import Settings, get_settings
from founderdesk.db.session import make_engine, make_sessionmaker
from founderdesk.ingest.embed import TokenPace, build_embedder
from founderdesk.llm.gateway import LLMGateway
from founderdesk.workers.ingest import Pace, ingest_document

logger = logging.getLogger("founderdesk.worker")


async def startup(ctx: dict) -> None:
    settings: Settings = ctx["settings"]
    engine = make_engine(settings)
    ctx["engine"], ctx["sessionmaker"] = engine, make_sessionmaker(engine)
    ctx["gateway"] = LLMGateway(settings)
    ctx["pace"] = Pace(settings.ingest_rpm)
    ctx["embedder"] = build_embedder(settings)  # None without a key
    ctx["embed_pace"] = TokenPace(settings.embed_tpm)
    if ctx["embedder"] is None:
        logger.warning("no embedding key: documents are chunked, not embedded")
    ctx["extract"] = None


async def shutdown(ctx: dict) -> None:
    if hasattr(ctx.get("embedder"), "aclose"):
        await ctx["embedder"].aclose()
    await ctx["engine"].dispose()


def worker_options(settings: Settings, *, embedded: bool = False) -> dict:
    return {
        "functions": [ingest_document],
        "on_startup": startup,
        "on_shutdown": shutdown,
        "redis_settings": None,  # set by the arq worker runner
        "ctx": {"settings": settings, "embedded": embedded},
        "max_jobs": settings.ingest_concurrency,
        "job_timeout": settings.ingest_job_timeout,
        "max_tries": settings.ingest_max_tries,
        "keep_result": 0,
        "poll_delay": 1.0,
    }


async def run_embedded(settings: Settings) -> None:
    """A worker inside the API process, for hosts that offer no free worker service."""
    worker = Worker(**worker_options(settings, embedded=True), handle_signals=False)
    try:
        await worker.async_run()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("the embedded worker stopped")
    finally:
        await worker.close()


# What the `arq` command reads. Built from .env like everything else.
WorkerSettings = worker_options(get_settings())
