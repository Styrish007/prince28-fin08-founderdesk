"""All SQL for ingest jobs and items. Endpoints and workers never write SQL themselves."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from founderdesk.db.models import Document, IngestItem, IngestJob, ParseFailure


class IngestJobRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_job(self, job_id: str, items_total: int) -> IngestJob:
        job = IngestJob(id=job_id, status="queued", items_total=items_total)
        self.session.add(job)
        await self.session.flush()
        return job

    async def get_job(self, job_id: str) -> IngestJob | None:
        return await self.session.scalar(select(IngestJob).where(IngestJob.id == job_id))

    async def get_item(self, item_id: int) -> IngestItem | None:
        return await self.session.scalar(select(IngestItem).where(IngestItem.id == item_id))

    async def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        items_done: int | None = None,
        items_failed: int | None = None,
        items_skipped: int | None = None,
    ) -> None:
        job = await self.get_job(job_id)
        if job is None:
            return
        if status is not None:
            job.status = status
        if items_done is not None:
            job.items_done = items_done
        if items_failed is not None:
            job.items_failed = items_failed
        if items_skipped is not None:
            job.items_skipped = items_skipped
        job.updated_at = datetime.now(UTC)
        await self.session.flush()

    async def list_items(
        self, job_id: str, status: str | None = None
    ) -> tuple[int, list[IngestItem]]:
        stmt = select(IngestItem).where(IngestItem.job_id == job_id)
        if status is not None:
            stmt = stmt.where(IngestItem.status == status)
        total = await self.session.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = await self.session.scalars(stmt)
        return total or 0, list(rows)

    async def claim_one(self) -> IngestItem | None:
        """Mark one queued item as running and return it, so another worker won't take it.

        Items with a lock older than ingest_job_timeout seconds are also claimed
        (recovery after a worker crash).
        """
        from founderdesk.config import get_settings

        settings = get_settings()
        cutoff = datetime.now(UTC) - timedelta(seconds=settings.ingest_job_timeout)
        stmt = (
            select(IngestItem)
            .where(
                (IngestItem.status == "queued")
                | ((IngestItem.status == "running") & (IngestItem.updated_at < cutoff))
            )
            .limit(1)
        )
        item = await self.session.scalar(stmt)
        if item is None:
            return None
        item.status = "running"
        item.attempts = (item.attempts or 0) + 1
        item.updated_at = datetime.now(UTC)
        await self.session.flush()
        return item

    async def claim_all_queued(self) -> list[IngestItem]:
        """Put every queued or stale-running item back in the queue (recovery)."""
        from founderdesk.config import get_settings

        settings = get_settings()
        cutoff = datetime.now(UTC) - timedelta(seconds=settings.ingest_job_timeout)
        stmt = select(IngestItem).where(
            (IngestItem.status == "queued")
            | ((IngestItem.status == "running") & (IngestItem.updated_at < cutoff))
        )
        rows = await self.session.scalars(stmt)
        items = list(rows)
        for item in items:
            item.status = "queued"
            item.updated_at = datetime.now(UTC)
        await self.session.flush()
        return items

    async def save_item(
        self,
        job_id: str,
        path: str,
        *,
        status: str,
        error: str | None = None,
    ) -> IngestItem:
        item = IngestItem(
            job_id=job_id,
            path=path,
            status=status,
            error=error,
        )
        self.session.add(item)
        await self.session.flush()
        return item

    async def item_counts(self, job_id: str) -> dict[str, int]:
        stmt = (
            select(
                IngestItem.status,
                func.count(IngestItem.id),
            )
            .where(IngestItem.job_id == job_id)
            .group_by(IngestItem.status)
        )
        rows = await self.session.execute(stmt)
        counts = {"done": 0, "failed": 0, "skipped": 0, "queued": 0, "running": 0}
        for status, count in rows:
            counts[status] = count or 0
        return counts


class IngestRepository:
    """Repository wrapper around ingest jobs and items."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(self, records: list[dict]) -> tuple[str, list[int]]:
        """Create a job and items for each record. Returns (job_id, item_ids)."""
        job_id = f"job-{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}"
        job = IngestJob(id=job_id, status="queued", items_total=len(records))
        self.session.add(job)
        await self.session.flush()
        item_ids = []
        for record in records:
            item = IngestItem(
                job_id=job_id,
                path=record.get("path", ""),
                via=record.get("via", "http"),
                status="queued",
                error=record.get("error"),
            )
            self.session.add(item)
            await self.session.flush()
            item_ids.append(item.id)
        await self.session.commit()
        return job_id, item_ids

    async def progress(self, job_id: str) -> dict:
        """Return progress summary for a job."""
        job = await self.get_job(job_id)
        if job is None:
            return {"status": "not_found", "counts": {}, "pages": 0, "dead_letter": []}
        counts = await self.item_counts(job_id)
        total = counts.get("done", 0) + counts.get("failed", 0) + counts.get("skipped", 0)
        status = job.status
        if total == job.items_total:
            status = "finished"
        pages = 0
        # Count pages from documents
        items_rows = await self.session.scalars(
            select(IngestItem).where(IngestItem.job_id == job_id)
        )
        items_list = list(items_rows)
        for item in items_list:
            doc = await self.session.get(Document, item.id)
            if doc:
                pages += int(doc.metadata_.get("pages", 0) or 0)
        dead_letter = []
        for item in items_list:
            if item.status == "failed":
                dead_letter.append({"attempts": item.attempts or 0, "error": item.error or ""})
        return {
            "status": status,
            "counts": counts,
            "pages": pages,
            "dead_letter": dead_letter,
        }

    async def known_ids(self) -> list[str]:
        """Return all known document external IDs."""
        rows = await self.session.scalars(select(Document.external_id))
        return list(rows)

    async def failed_records(self) -> list[dict]:
        """Return all parse failure records."""
        rows = await self.session.scalars(select(ParseFailure))
        return [
            {
                "path": row.path,
                "reason": row.reason,
                "detail": row.detail or "",
                "attempts": row.attempts or 0,
            }
            for row in rows
        ]

    async def open_item_ids(self) -> list[int]:
        """Return IDs of items that are queued or running."""
        rows = await self.session.scalars(
            select(IngestItem.id).where(
                (IngestItem.status == "queued") | (IngestItem.status == "running")
            )
        )
        return list(rows)
