"""Runs the pipeline unattended: the watcher finds filings, the worker pool processes them.

Startup:
  1. the watchlist is saved (companies get ids);
  2. summaries not written by the configured primary model (e.g. made with a fallback, or while
     another model was the primary) are queued for an upgrade;
  3. the workers start and `sweep()` queues every unfinished filing: crash recovery;
  4. with BACKFILL_ON_EMPTY_DB and an empty database, the latest results season is backfilled.
Then, until asked to stop: poll -> sweep (retries whose backoff is over, due upgrades) -> wait
POLL_INTERVAL_SECONDS (+/- jitter). Stopping (SIGINT/SIGTERM in `watch`): no new polls or jobs;
steps in progress get SHUTDOWN_TIMEOUT_SECONDS to finish, else they are cancelled and simply run
again on the next start (the status is the checkpoint).
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import date, datetime

from concalliq.config import Settings
from concalliq.extract import ExtractService, open_extract_service
from concalliq.ingest import IngestService, open_ingest_service
from concalliq.logging import get_logger
from concalliq.models import Company, FilingStatus, LLMBudgetStatus, PipelineStatus, utcnow
from concalliq.pipeline.events import EventBus
from concalliq.pipeline.watcher import PollReport, Watcher
from concalliq.pipeline.worker import Worker
from concalliq.storage import Repository, create_engine, init_db, make_sessionmaker
from concalliq.summarize import SummarizeService, build_summarize_service
from concalliq.summarize.llm import LLMClient, NoKeyLLMClient
from concalliq.summarize.service import BUDGET_NOTE, POSTPONED_NOTE
from concalliq.timeutils import ist_today, results_season_start
from concalliq.watchlist import load_watchlist

log = get_logger(__name__)

# status_reason prefixes of EXTRACTED filings that wait for the LLM (budget or outage).
POSTPONED_PREFIXES = (BUDGET_NOTE, POSTPONED_NOTE)


class Pipeline:
    def __init__(
        self,
        repo: Repository,
        watcher: Watcher,
        worker: Worker,
        bus: EventBus,
        *,
        summarize: SummarizeService | None = None,
        primary_model: str,
        shutdown_timeout_seconds: float = 30.0,
        backfill_on_empty_db: bool = False,
        auto_upgrade_on_startup: bool = True,
        now: Callable[[], datetime] = utcnow,
        today: Callable[[], date] = ist_today,
    ) -> None:
        self.repo = repo
        self.watcher = watcher
        self.worker = worker
        self.bus = bus
        self._summarize = summarize
        self._primary_model = primary_model
        self._shutdown_timeout = shutdown_timeout_seconds
        self._backfill_on_empty = backfill_on_empty_db
        self._auto_upgrade_on_startup = auto_upgrade_on_startup
        self._now = now
        self._today = today
        self.started_at: datetime | None = None
        self.watcher_enabled = True

    async def start(self) -> None:
        self.started_at = utcnow()
        if self._auto_upgrade_on_startup:
            await self._queue_upgrades_to_primary()
        await self.worker.start()
        resumed = await self.worker.sweep()
        log.info("pipeline_started", resumed=resumed, primary_model=self._primary_model)

    async def stop(self) -> None:
        await self.worker.stop(timeout=self._shutdown_timeout)
        log.info("pipeline_stopped")

    async def status(self) -> PipelineStatus:
        """Everything GET /api/health shows, read from memory and the database."""
        return PipelineStatus(
            started_at=self.started_at,
            watcher_enabled=self.watcher_enabled,
            exchanges=list(self.watcher.exchange_status.values()),
            queued_companies=self.worker.queued,
            running_companies=self.worker.running,
            filings_by_status=await self.repo.count_filings_by_status(),
            postponed_summaries=await self.repo.count_filings_with_reason(
                FilingStatus.EXTRACTED, prefixes=POSTPONED_PREFIXES
            ),
            pending_upgrades=await self.repo.count_summary_upgrades(),
            llm_budget=await self.llm_budget(),
        )

    async def llm_budget(self) -> list[LLMBudgetStatus]:
        """Today's request budget per model: the hook for GET /api/health (Phase 5)."""
        return await self._summarize.budget_status() if self._summarize else []

    async def run_cycle(self) -> PollReport:
        """One poll, then queue whatever is due (new filings are queued by the watcher)."""
        poll = await self.watcher.poll_once()
        await self.worker.sweep()
        return poll

    async def run(self, stop: asyncio.Event, *, watch: bool = True) -> None:
        """Watch until `stop` is set (`watch` sets it on SIGINT / SIGTERM, the API server on
        shutdown). watch=False: no polling (tests, UI work), but the workers still process
        what's queued and every interval the sweep retries due filings and upgrades."""
        self.watcher_enabled = watch
        await self.start()
        try:
            if watch and self._backfill_on_empty and await self.repo.count_filings() == 0:
                start = results_season_start(self._today(), 1)
                log.info("backfill_on_empty_db", start=start.isoformat())
                await self.watcher.poll_once(start=start)
            while not stop.is_set():
                if watch:
                    await self.run_cycle()
                else:
                    await self.worker.sweep()
                # Sleep until the next poll, but wake up at once when asked to stop.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self.watcher.next_wait())
        finally:
            await self.stop()

    async def backfill(
        self, start: date, end: date | None = None, companies: Sequence[Company] | None = None
    ) -> PollReport:
        """Discover filings in a past window and process them through the same worker path,
        waiting until the queue is empty. The workers must be running (start())."""
        poll = await self.watcher.poll_once(start=start, end=end, companies=companies)
        await self.worker.sweep()
        await self.worker.drain()
        return poll

    async def _queue_upgrades_to_primary(self) -> None:
        """Summaries any other model wrote (part of) get redone with this one: a fallback's,
        or one written while another model was the primary (AUTO_UPGRADE_ON_STARTUP)."""
        for filing_id in await self.repo.list_summaries_not_written_by(self._primary_model):
            if await self.repo.get_summary_upgrade(filing_id) is None:
                await self.repo.schedule_summary_upgrade(
                    filing_id,
                    due_at=self._now(),
                    reason=f"written by another model than the primary ({self._primary_model})",
                )
                log.info("summary_upgrade_queued", filing_id=filing_id, reason="other model")


def build_pipeline(
    settings: Settings,
    repo: Repository,
    companies: Sequence[Company],
    *,
    ingest: IngestService,
    extract: ExtractService,
    summarize: SummarizeService,
    bus: EventBus | None = None,
    now: Callable[[], datetime] = utcnow,
    today: Callable[[], date] = ist_today,
) -> Pipeline:
    """Wire a pipeline from stage services and settings (tests pass fakes for the stages)."""
    bus = bus or EventBus(queue_size=settings.event_queue_size)
    worker = Worker(
        repo,
        ingest=ingest,
        extract=extract,
        summarize=summarize,
        bus=bus,
        concurrency=settings.worker_concurrency,
        max_attempts=settings.max_attempts,
        backoff_base_seconds=settings.retry_backoff_base_seconds,
        backoff_max_seconds=settings.retry_backoff_max_seconds,
        llm_pause_seconds=settings.llm_outage_pause_seconds,
        audio_window_days=settings.audio_link_window_days,
        now=now,
    )
    watcher = Watcher(
        ingest,
        worker,
        bus,
        companies,
        interval_seconds=settings.poll_interval_seconds,
        jitter_fraction=settings.poll_jitter_fraction,
        lookback_days=settings.watch_lookback_days,
        today=today,
    )
    return Pipeline(
        repo,
        watcher,
        worker,
        bus,
        summarize=summarize,
        primary_model=settings.gemini_model,
        shutdown_timeout_seconds=settings.shutdown_timeout_seconds,
        backfill_on_empty_db=settings.backfill_on_empty_db,
        auto_upgrade_on_startup=settings.auto_upgrade_on_startup,
        now=now,
        today=today,
    )


@asynccontextmanager
async def open_pipeline(
    settings: Settings, *, llm: LLMClient | None = None
) -> AsyncIterator[Pipeline]:
    """The real pipeline: SQLite in DATA_DIR, live NSE/BSE clients, Gemini (or, without
    GEMINI_API_KEY, a stand-in that leaves summaries waiting as EXTRACTED)."""
    settings.ensure_dirs()
    engine = create_engine(settings.database_url)
    try:
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        companies = [await repo.upsert_company(c) for c in load_watchlist(settings.watchlist_path)]
        summarize = build_summarize_service(settings, repo, llm=llm, require_key=False)
        if isinstance(summarize.llm, NoKeyLLMClient):
            log.warning("gemini_api_key_missing", effect="filings wait as EXTRACTED")
        async with (
            open_ingest_service(settings, repo) as ingest,
            open_extract_service(settings, repo) as extract,
        ):
            yield build_pipeline(
                settings, repo, companies, ingest=ingest, extract=extract, summarize=summarize
            )
    finally:
        await engine.dispose()
