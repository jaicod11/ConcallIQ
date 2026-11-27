"""Worker behaviour in isolation: fake exchange clients, an injected clock."""

from datetime import date, timedelta
from pathlib import Path

import pytest

from concalliq.config import Settings
from concalliq.extract import ExtractService
from concalliq.ingest import IngestReport
from concalliq.ingest.service import IngestService
from concalliq.models import Company, Exchange, FilingStatus, utcnow
from concalliq.net.download import Downloader
from concalliq.net.errors import FetchError
from concalliq.pipeline import EventBus, Worker
from concalliq.pipeline.events import EventType
from concalliq.storage import Repository
from concalliq.summarize.llm import FakeLLMClient, NoKeyLLMClient, ResponseCache
from concalliq.summarize.service import SummarizeService
from tests.factories import FakeExchangeClient, make_filing, make_raw_announcement
from tests.pipeline.helpers import grounded_answer, of_type, transcript_bytes
from tests.summarize.gemini_stub import Clock

URL = "https://nsearchives.nseindia.in/corporate/INFY_transcript.pdf"


def make_worker(
    settings: Settings,
    repo: Repository,
    nse: FakeExchangeClient,
    clock: Clock,
    *,
    llm: object | None = None,
    bus: EventBus | None = None,
) -> Worker:
    ingest = IngestService(
        repo,
        [nse],
        Downloader(settings.raw_dir),
        data_dir=settings.data_dir,
        max_attempts=3,
        dedup_window_days=2,
    )
    extract = ExtractService(
        repo, data_dir=settings.data_dir, text_dir=settings.text_dir, max_attempts=3
    )
    summarize = SummarizeService(
        repo,
        llm or FakeLLMClient(grounded_answer),  # type: ignore[arg-type]
        ResponseCache(settings.llm_cache_dir, prompt_version="test"),
        data_dir=settings.data_dir,
        summaries_dir=settings.summaries_dir,
        max_attempts=3,
    )
    return Worker(
        repo,
        ingest=ingest,
        extract=extract,
        summarize=summarize,
        bus=bus or EventBus(),
        max_attempts=3,
        backoff_base_seconds=60,
        backoff_max_seconds=3600,
        llm_pause_seconds=600,
        now=clock,
    )


async def discovered(
    settings: Settings, repo: Repository, company: Company, nse: FakeExchangeClient
) -> int:
    """Store the fake exchange's announcement as a DISCOVERED filing (what the watcher does)."""
    ingest = IngestService(
        repo,
        [nse],
        Downloader(settings.raw_dir),
        data_dir=settings.data_dir,
        max_attempts=3,
        dedup_window_days=2,
    )
    report = IngestReport()
    await ingest.discover(company, date(2026, 10, 1), date(2026, 10, 31), report)
    [filing] = report.new_filings
    return filing.id


async def test_failed_download_backs_off_then_fails_for_good(
    settings: Settings, repo: Repository, company: Company
) -> None:
    assert company.id is not None
    nse = FakeExchangeClient(
        Exchange.NSE,
        [make_raw_announcement(company.id, attachment_url=URL)],
        {URL: FetchError("HTTP 503 from nsearchives")},
    )
    clock = Clock(utcnow())
    bus = EventBus()
    events = bus.subscribe("test")
    worker = make_worker(settings, repo, nse, clock, bus=bus)
    filing_id = await discovered(settings, repo, company, nse)

    await worker.process(company.id)  # attempt 1
    filing = await repo.get_filing(filing_id)
    assert filing is not None and (filing.status, filing.attempts) == (FilingStatus.DISCOVERED, 1)
    assert not worker.is_ready(filing)  # waits 60 s before the next try
    await worker.process(company.id)
    assert len(nse.fetched_urls) == 1  # not retried during the backoff

    clock.advance(seconds=61)
    await worker.process(company.id)  # attempt 2, then 120 s backoff
    clock.advance(seconds=121)
    await worker.process(company.id)  # attempt 3 -> FAILED

    filing = await repo.get_filing(filing_id)
    assert filing is not None and filing.status is FilingStatus.FAILED
    assert "HTTP 503" in (filing.last_error or "")
    assert len(nse.fetched_urls) == 3
    received = events.pending()
    assert len(of_type(received, EventType.PIPELINE_ERROR)) == 3
    assert of_type(received, EventType.FILING_STATUS_CHANGED)[-1].new_status is FilingStatus.FAILED


async def test_llm_outage_pauses_summaries_but_not_downloads(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    assert company.id is not None
    nse = FakeExchangeClient(
        Exchange.NSE,
        [make_raw_announcement(company.id, attachment_url=URL)],
        {URL: transcript_bytes(tmp_path)},
    )
    clock = Clock(utcnow())
    worker = make_worker(settings, repo, nse, clock, llm=NoKeyLLMClient("gemini-3.8-flash"))
    filing_id = await discovered(settings, repo, company, nse)

    await worker.process(company.id)

    filing = await repo.get_filing(filing_id)
    assert filing is not None and filing.status is FilingStatus.EXTRACTED  # downloaded+extracted
    assert filing.attempts == 0  # an outage is not the filing's fault
    assert worker.llm_paused() and not worker.is_ready(filing)
    clock.advance(seconds=601)
    assert not worker.llm_paused() and worker.is_ready(filing)


async def test_a_crashing_stage_counts_as_a_failed_attempt(
    settings: Settings, repo: Repository, company: Company, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert company.id is not None
    nse = FakeExchangeClient(Exchange.NSE, [make_raw_announcement(company.id, attachment_url=URL)])
    worker = make_worker(settings, repo, nse, Clock(utcnow()))
    filing_id = await discovered(settings, repo, company, nse)

    async def boom(*args: object) -> None:
        raise RuntimeError("bug in a stage")

    monkeypatch.setattr(worker._ingest, "process", boom)
    await worker.process(company.id)  # must not raise

    filing = await repo.get_filing(filing_id)
    assert filing is not None and filing.attempts == 1
    assert "bug in a stage" in (filing.last_error or "")


async def test_a_company_queued_while_running_runs_once_more(
    settings: Settings, repo: Repository, company: Company
) -> None:
    assert company.id is not None
    nse = FakeExchangeClient(Exchange.NSE)
    worker = make_worker(settings, repo, nse, Clock(utcnow()))
    assert worker.enqueue(company.id) is True
    assert worker.enqueue(company.id) is False  # already queued: not twice
    runs: list[int] = []

    async def process(company_id: int) -> None:
        runs.append(company_id)
        if len(runs) == 1:
            worker.enqueue(company_id)  # e.g. the watcher found a new filing meanwhile

    worker.process = process  # type: ignore[method-assign]  # count the runs, do nothing
    await worker.start()
    await worker.drain()
    await worker.stop()
    assert runs == [company.id, company.id]


async def test_a_crashing_job_is_reported_and_the_worker_takes_the_next(
    settings: Settings, repo: Repository
) -> None:
    bus = EventBus()
    events = bus.subscribe("test")
    worker = make_worker(settings, repo, FakeExchangeClient(Exchange.NSE), Clock(utcnow()), bus=bus)
    runs: list[int] = []

    async def process(company_id: int) -> None:
        runs.append(company_id)
        if company_id == 1:
            raise RuntimeError("bug in a stage")

    worker.process = process  # type: ignore[method-assign]
    await worker.start()
    worker.enqueue(1)
    worker.enqueue(2)
    await worker.drain()
    await worker.stop()

    assert sorted(runs) == [1, 2]
    [error] = of_type(events.pending(), EventType.PIPELINE_ERROR)
    assert error.stage == "worker" and "bug in a stage" in error.error


def test_backoff_doubles_and_is_capped(settings: Settings, repo: Repository) -> None:
    clock = Clock(utcnow())
    worker = make_worker(settings, repo, FakeExchangeClient(Exchange.NSE), clock)
    for attempts, wait in [(1, 60), (2, 120), (3, 240), (10, 3600)]:
        filing = make_filing(attempts=attempts, updated_at=clock.now)
        assert not worker.is_due(filing)
        later = clock.now - timedelta(seconds=wait)
        assert worker.is_due(filing.model_copy(update={"updated_at": later}))
