"""The worker pool: moves filings DISCOVERED -> DOWNLOADED -> EXTRACTED -> SUMMARIZED.

How it stays simple and safe:
  - A job is a company. A worker takes it and advances each of the company's due filings,
    oldest first, through every step it can (download, extract, summarise), then redoes any
    summary upgrade that is due. Why per company: dedup compares a filing with the company's
    other filings, so they must be handled one at a time and oldest first (the earliest
    filing becomes canonical, its NSE/BSE copy a DUPLICATE without being downloaded).
    Different companies run in parallel, so one slow PDF or LLM call doesn't block the others.
  - The filing's status is the checkpoint ("last step that succeeded"), so every step is
    idempotent and resumable: after a crash or restart, `sweep()` queues every company with
    unfinished filings, which continue where they stopped (an EXTRACTED one is only summarised).
  - Failures are recorded by the stage itself (attempts + last_error, FAILED after
    MAX_ATTEMPTS). A failed filing is due again after base * 2^(attempts-1) seconds (capped);
    `sweep()` re-queues it then. No timers to lose on restart: it's all in the database.
  - After each step, the company's filings are compared before/after and every change is
    published as an event (including side effects, like a copy promoted to canonical).
  - When no LLM model can answer at all, summarising pauses for a while (downloads and
    extraction carry on); filings wait as EXTRACTED. A filing the daily request budget can't
    fit today waits until the budget resets (the summarize stage says when).
  - A summary a fallback model wrote is queued for an upgrade (see summarize/service.py);
    the worker redoes it with a better model when it's due, then publishes summary_updated.
    New summaries come first: upgrades only run while no new transcript waits to be
    summarised, so an upgrade never spends the budget a new transcript needs.
  - An outage is found once, not once per company. When an upgrade finds every model it may
    use unavailable (503s after the retries), every upgrade waits until the stage expects the
    primary back: they need the same models (at worst one waits longer than it had to). New
    summaries carry on, since they may fall back to any model. And LLM
    steps take turns across workers (`_llm_turn`), re-checking the pause once it's their
    turn: a worker that queued behind a failing call must not spend requests finding the
    same outage. (On 27 Nov 2026 six upgrades each spent 2 requests on the same 503.)
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta

from concalliq.dedup import find_audio_recordings
from concalliq.extract import ExtractReport, ExtractService
from concalliq.ingest import IngestReport, IngestService
from concalliq.logging import get_logger
from concalliq.models import (
    ACTIVE_STATUSES,
    NON_CANONICAL_STATUSES,
    Company,
    Filing,
    FilingStatus,
    utcnow,
)
from concalliq.pipeline.events import (
    EventBus,
    FilingStatusChanged,
    PipelineError,
    SummaryReady,
    SummaryUpdated,
)
from concalliq.storage import Repository
from concalliq.summarize import SummarizeReport, SummarizeService

log = get_logger(__name__)

# The step that moves a filing on from each status.
STEPS = {
    FilingStatus.DISCOVERED: "download",
    FilingStatus.DOWNLOADED: "extract",
    FilingStatus.EXTRACTED: "summarize",
}


class Worker:
    def __init__(
        self,
        repo: Repository,
        *,
        ingest: IngestService,
        extract: ExtractService,
        summarize: SummarizeService,
        bus: EventBus,
        concurrency: int = 2,
        max_attempts: int = 3,
        backoff_base_seconds: float = 60.0,
        backoff_max_seconds: float = 3600.0,
        llm_pause_seconds: float = 600.0,
        audio_window_days: int = 10,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._repo = repo
        self._ingest = ingest
        self._extract = extract
        self._summarize = summarize
        self._bus = bus
        self._concurrency = concurrency
        self._max_attempts = max_attempts
        self._backoff_base = backoff_base_seconds
        self._backoff_max = backoff_max_seconds
        self._llm_pause = timedelta(seconds=llm_pause_seconds)
        self._audio_window_days = audio_window_days
        self._now = now
        self._queue: asyncio.Queue[int] = asyncio.Queue()  # company ids
        self._queued: set[int] = set()  # queued or being processed: never queued twice
        self._running: set[int] = set()  # being processed right now
        self._again: set[int] = set()  # asked for again while running: run once more after
        self._tasks: list[asyncio.Task[None]] = []
        self._busy: set[asyncio.Task[None]] = set()
        self._stopping = False
        self._llm_paused_until: datetime | None = None  # no model answers: no LLM work
        self._upgrades_paused_until: datetime | None = None  # the primary is out: no upgrades
        # One LLM step at a time across workers (the summarize stage serialises them anyway);
        # holding it, a step re-checks the pauses before it spends a request.
        self._llm_turn = asyncio.Lock()
        # filing id -> when the daily budget lets it be summarised (in memory: after a
        # restart the filing is simply planned again, which costs no request)
        self._budget_wait: dict[int, datetime] = {}

    # ------------------------------------------------------------------ the pool

    async def start(self) -> None:
        self._stopping = False
        self._tasks = [
            asyncio.create_task(self._work(), name=f"worker-{n}") for n in range(self._concurrency)
        ]

    async def stop(self, timeout: float = 30.0) -> None:
        """Stop taking jobs; let steps in progress finish for up to `timeout` seconds, then
        cancel them. Nothing is lost either way: a cancelled step left the status unchanged,
        so it simply runs again on the next start."""
        self._stopping = True
        for task in self._tasks:
            if task not in self._busy:
                task.cancel()  # idle: waiting for a job
        if self._tasks:
            _, still_running = await asyncio.wait(self._tasks, timeout=timeout)
            for task in still_running:
                log.warning("worker_cancelled_mid_step", task=task.get_name())
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    def enqueue(self, company_id: int) -> bool:
        """Queue a company's filings. If it is being processed right now, it runs once more
        afterwards (so a filing found meanwhile is not left for the next sweep)."""
        if self._stopping:
            return False
        if company_id in self._queued:
            if company_id in self._running:
                self._again.add(company_id)
            return False  # (still waiting in the queue: it will see the new filing anyway)
        self._queued.add(company_id)
        self._queue.put_nowait(company_id)
        return True

    @property
    def queued(self) -> int:
        """Company jobs waiting for a worker."""
        return self._queue.qsize()

    @property
    def running(self) -> int:
        """Company jobs being worked on right now."""
        return len(self._running)

    async def drain(self) -> None:
        """Wait until every queued company has been processed (used by backfill and tests)."""
        await self._queue.join()

    async def _work(self) -> None:
        task = asyncio.current_task()
        assert task is not None
        while not self._stopping:
            company_id = await self._queue.get()
            self._busy.add(task)
            self._running.add(company_id)
            try:
                await self.process(company_id)
            except Exception as exc:  # a bug must not kill the worker; report it and go on
                log.exception("worker_crashed", company_id=company_id)
                self._bus.publish(PipelineError(stage="worker", error=repr(exc)))
            finally:
                self._busy.discard(task)
                self._running.discard(company_id)
                self._queued.discard(company_id)
                if company_id in self._again:
                    self._again.discard(company_id)
                    self.enqueue(company_id)
                self._queue.task_done()

    # ------------------------------------------------------------------ scheduling

    def is_due(self, filing: Filing) -> bool:
        """A filing with failed attempts waits base * 2^(attempts-1) seconds (capped)."""
        if filing.attempts == 0:
            return True
        delay = min(self._backoff_base * 2 ** (filing.attempts - 1), self._backoff_max)
        return self._now() >= filing.updated_at + timedelta(seconds=delay)

    def llm_paused(self) -> bool:
        return self._llm_paused_until is not None and self._now() < self._llm_paused_until

    def upgrades_paused(self) -> bool:
        """Upgrades wait: no model answers at all, or an upgrade just found the models it may
        use unavailable and the primary isn't expected back yet."""
        if self.llm_paused():
            return True
        until = self._upgrades_paused_until
        return until is not None and self._now() < until

    def is_ready(self, filing: Filing) -> bool:
        """Due for its next step: past any backoff, and not waiting for the LLM (paused after
        an outage, or until the daily budget resets)."""
        if filing.status is FilingStatus.EXTRACTED:
            if self.llm_paused():
                return False
            resumes_at = self._budget_wait.get(filing.id)
            if resumes_at is not None and self._now() < resumes_at:
                return False
        return filing.status in STEPS and self.is_due(filing)

    async def sweep(self) -> int:
        """Queue every company with an unfinished filing that is ready, or a summary upgrade
        whose time has come. Run at startup (crash recovery) and after every poll."""
        companies: set[int] = set()
        active = await self._repo.list_filings(statuses=ACTIVE_STATUSES, limit=100_000)
        companies.update(f.company_id for f in active if self.is_ready(f))
        if not self.upgrades_paused() and not await self._summaries_waiting():
            for upgrade in await self._repo.list_due_summary_upgrades(self._now()):
                filing = await self._repo.get_filing(upgrade.filing_id)
                if filing is not None:
                    companies.add(filing.company_id)
        queued = sum(self.enqueue(company_id) for company_id in sorted(companies))
        if queued:
            log.info("sweep_queued", companies=queued)
        return queued

    # ------------------------------------------------------------------ one company

    async def process(self, company_id: int) -> None:
        """Advance the company's ready filings oldest first, then its due summary upgrades.

        The list is read again after each filing: a step can change its siblings (an NSE copy
        becomes a DUPLICATE, a copy is promoted to canonical), and a promoted one is handled
        in the same job. Each filing is tried once per job, so a failing one can't loop."""
        company = await self._repo.get_company(company_id)
        if company is None:
            return
        tried: set[int] = set()
        while not self._stopping:
            active = await self._repo.list_filings(
                statuses=ACTIVE_STATUSES, company_id=company_id, oldest_first=True, limit=10_000
            )
            ready = [f for f in active if f.id not in tried and self.is_ready(f)]
            if not ready:
                break
            tried.add(ready[0].id)
            await self._advance(ready[0].id, company)
        if not self._stopping:
            await self._run_due_upgrades(company)

    async def _advance(self, filing_id: int, company: Company) -> None:
        """Run every step this filing is due for, until it is done, fails or has to wait."""
        while not self._stopping:
            filing = await self._repo.get_filing(filing_id)
            assert filing is not None
            if not self.is_ready(filing):
                return  # finished (or parked), waiting out a backoff, or LLM paused
            step = STEPS[filing.status]
            try:
                moved = await self._run_step(step, filing, company)
            except Exception as exc:  # a bug in a stage: count it, so it can't loop forever
                log.exception("step_crashed", filing_id=filing_id, step=step)
                await self._record_crash(filing, step, company, exc)
                return
            if not moved:
                return  # failed (recorded, retried later) or postponed

    async def _run_step(self, step: str, filing: Filing, company: Company) -> bool:
        """One step, with events for everything it changed. True if the filing moved on."""
        before = await self._snapshot(company)
        failures: list[str] = []
        if step == "download":
            ingest_report = IngestReport()
            await self._ingest.process(filing, ingest_report)
            failures = ingest_report.failures
        elif step == "extract":
            extract_report = ExtractReport()
            await self._extract.process(filing, extract_report)
            failures = extract_report.failures
            await self._link_audio_recordings(filing.id)
        else:
            summarize_report = SummarizeReport()
            async with self._llm_turn:
                if self.llm_paused():  # the call before this one just found an outage
                    return False
                await self._summarize.summarize(filing, summarize_report)
                if summarize_report.api_unavailable:
                    self._pause_llm()
            failures = summarize_report.failures
            self._budget_wait.update(summarize_report.postponed)
        after = await self._snapshot(company)
        await self._publish_changes(company, before, after)
        for failure in failures:
            self._bus.publish(
                PipelineError(
                    stage=step,
                    error=failure,
                    filing_id=filing.id,
                    company_id=company.id,
                    company=company.name,
                )
            )
        return after[filing.id].status != filing.status

    async def _summaries_waiting(self) -> bool:
        """Is any new transcript ready to be summarised? Then it goes before upgrades."""
        extracted = await self._repo.list_filings(status=FilingStatus.EXTRACTED, limit=100_000)
        return any(self.is_ready(filing) for filing in extracted)

    async def _run_due_upgrades(self, company: Company) -> None:
        if self.upgrades_paused() or await self._summaries_waiting():
            return
        for upgrade in await self._repo.list_due_summary_upgrades(self._now()):
            filing = await self._repo.get_filing(upgrade.filing_id)
            if filing is None or filing.company_id != company.id:
                continue
            if filing.status is not FilingStatus.SUMMARIZED:  # superseded meanwhile, say
                await self._repo.clear_summary_upgrade(filing.id)
                continue
            if not await self._upgrade(filing, company, upgrade.reason):
                return  # its models are out (or no budget): the others would fail the same way

    async def _upgrade(self, filing: Filing, company: Company, why: str) -> bool:
        """Redo one summary with a better model. True if it was replaced."""
        report = SummarizeReport()
        async with self._llm_turn:
            if self.upgrades_paused():  # the upgrade before this one just found an outage
                return False
            await self._summarize.upgrade(filing, report)
            if report.api_unavailable:
                await self._pause_upgrades(filing.id)
        if report.summarized:
            [summary] = report.summarized
            self._bus.publish(
                SummaryUpdated(
                    filing_id=filing.id,
                    company_id=company.id,
                    company=company.name,
                    quarter=summary.quarter,
                    models_used=summary.meta.models_used,
                    reason=f"redone with {summary.meta.model} ({why})",
                )
            )
            log.info("summary_upgraded", filing_id=filing.id, model=summary.meta.model)
            return True
        for failure in report.failures:  # still unavailable: re-queued for later by the stage
            self._bus.publish(
                PipelineError(
                    stage="upgrade",
                    error=failure,
                    filing_id=filing.id,
                    company_id=company.id,
                    company=company.name,
                )
            )
        return False

    async def _link_audio_recordings(self, filing_id: int) -> None:
        """Once a transcript is extracted, its call's audio-only announcements point at it."""
        filing = await self._repo.get_filing(filing_id)
        if filing is None or filing.status is not FilingStatus.EXTRACTED:
            return
        transcript = await self._repo.get_transcript(filing.id)
        call_date = transcript.metadata.call_date if transcript else None
        audio_only = await self._repo.list_filings(
            status=FilingStatus.AUDIO_ONLY, company_id=filing.company_id, limit=1000
        )
        for recording, reason in find_audio_recordings(
            filing, call_date, audio_only, self._audio_window_days
        ):
            await self._repo.mark_superseded(recording.id, newer_id=filing.id, reason=reason)
            log.info("audio_recording_linked", audio_filing_id=recording.id, filing_id=filing.id)

    def _pause_llm(self) -> None:
        self._llm_paused_until = self._now() + self._llm_pause
        log.warning("summarize_paused", until=self._llm_paused_until.isoformat())

    async def _pause_upgrades(self, filing_id: int) -> None:
        """The models this upgrade may use are out: the others would fail the same way, so
        they all wait until the stage expects the primary back (the time it re-queued this
        upgrade for)."""
        upgrade = await self._repo.get_summary_upgrade(filing_id)
        self._upgrades_paused_until = (
            upgrade.due_at if upgrade is not None else self._now() + self._llm_pause
        )
        log.warning("upgrades_paused", until=self._upgrades_paused_until.isoformat())

    # ------------------------------------------------------------------ events

    async def _snapshot(self, company: Company) -> dict[int, Filing]:
        filings = await self._repo.list_filings(company_id=company.id, limit=100_000)
        return {filing.id: filing for filing in filings}

    async def _publish_changes(
        self, company: Company, before: dict[int, Filing], after: dict[int, Filing]
    ) -> None:
        for filing_id, now in after.items():
            old = before.get(filing_id)
            if old is not None and old.status == now.status:
                continue
            self._bus.publish(
                FilingStatusChanged(
                    filing_id=filing_id,
                    company_id=company.id,
                    company=company.name,
                    old_status=old.status if old else None,
                    new_status=now.status,
                    reason=now.status_reason or now.last_error,
                )
            )
            if now.status is FilingStatus.SUMMARIZED:
                summary = await self._repo.get_summary(filing_id)
                self._bus.publish(
                    SummaryReady(
                        filing_id=filing_id,
                        company_id=company.id,
                        company=company.name,
                        quarter=summary.quarter if summary else None,
                        models_used=summary.meta.models_used if summary else [],
                    )
                )
            elif now.status in NON_CANONICAL_STATUSES and now.canonical_id is not None:
                await self._add_source(now, after.get(now.canonical_id), company)

    async def _add_source(self, copy: Filing, canonical: Filing | None, company: Company) -> None:
        """A late copy of an already summarised transcript: list it in the summary's sources."""
        if canonical is None or canonical.status is not FilingStatus.SUMMARIZED:
            return  # not summarised yet: its summary will list the copy when it is written
        summary = await self._summarize.refresh_sources(canonical)
        if summary is not None:
            self._bus.publish(
                SummaryUpdated(
                    filing_id=canonical.id,
                    company_id=company.id,
                    company=company.name,
                    quarter=summary.quarter,
                    models_used=summary.meta.models_used,
                    reason=f"new source: {copy.exchange} filing {copy.id} ({copy.status.lower()})",
                )
            )

    async def _record_crash(
        self, filing: Filing, step: str, company: Company, exc: Exception
    ) -> None:
        """An unexpected error counts as a failed attempt, so it is retried with backoff and
        ends FAILED rather than being retried forever."""
        await self._repo.record_failure(
            filing.id, f"unexpected error in {step}: {exc!r}", max_attempts=self._max_attempts
        )
        self._bus.publish(
            PipelineError(
                stage=step,
                error=repr(exc),
                filing_id=filing.id,
                company_id=company.id,
                company=company.name,
            )
        )
