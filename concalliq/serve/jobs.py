"""Backfills started from the API (POST /api/backfill), run in the background.

They go through the same path as `python -m concalliq backfill`: Pipeline.backfill discovers
the window's filings and waits until the workers have processed them. Jobs live in memory;
GET /api/backfill/{job_id} shows how one went (a restart forgets them, the filings remain).
"""

import asyncio
import contextlib
import uuid
from datetime import date

from concalliq.logging import get_logger
from concalliq.models import Company, utcnow
from concalliq.pipeline import Pipeline
from concalliq.serve.schemas import BackfillJob

log = get_logger(__name__)


class BackfillJobs:
    def __init__(self, pipeline: Pipeline) -> None:
        self._pipeline = pipeline
        self._jobs: dict[str, BackfillJob] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def start(self, company: Company, start: date, end: date) -> BackfillJob:
        job = BackfillJob(
            job_id=uuid.uuid4().hex,
            company=company.nse_symbol or company.bse_scrip_code or company.name,
            start=start,
            end=end,
            status="running",
            created_at=utcnow(),
        )
        self._jobs[job.job_id] = job
        task = asyncio.create_task(self._run(job.job_id, company), name=f"backfill-{job.job_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        log.info("backfill_started", job_id=job.job_id, company=job.company, start=str(start))
        return job

    def get(self, job_id: str) -> BackfillJob | None:
        return self._jobs.get(job_id)

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for task in list(self._tasks):
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self, job_id: str, company: Company) -> None:
        job = self._jobs[job_id]
        try:
            poll = await self._pipeline.backfill(job.start, job.end, [company])
        except Exception as exc:
            log.exception("backfill_failed", job_id=job_id)
            update = {"status": "failed", "errors": [repr(exc)]}
        else:
            update = {"status": "done", "seen": poll.seen, "new": poll.new, "errors": poll.errors}
        self._jobs[job_id] = job.model_copy(update={**update, "finished_at": utcnow()})
