"""The daily request budget in the worker: postpone when it runs out, resume after the reset."""

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from concalliq.config import Settings
from concalliq.extract import ExtractService
from concalliq.ingest.service import IngestService
from concalliq.models import Company, Document, Exchange, Filing, FilingStatus
from concalliq.net.download import Downloader
from concalliq.pipeline import EventBus, Worker
from concalliq.pipeline.events import EventType
from concalliq.storage import Repository
from concalliq.summarize.budget import CallBudget
from concalliq.summarize.llm import ResponseCache
from concalliq.summarize.prompts import MAP_SYSTEM
from concalliq.summarize.service import SummarizeService
from tests.factories import (
    FakeExchangeClient,
    make_company,
    make_discovered_filing,
    make_summary,
)
from tests.pipeline.helpers import of_type
from tests.summarize.gemini_stub import (
    LITE,
    PRIMARY,
    Clock,
    ModelsByName,
    gemini_client,
    overloaded,
    response,
)
from tests.summarize.sample_call import call_transcript, map_answer, reduce_answer

NOW = datetime(2026, 11, 26, 13, 30, tzinfo=UTC)  # 19:00 IST
RESET = datetime(2026, 11, 27, 8, 0, tzinfo=UTC)  # midnight US Pacific = 13:30 IST


def gemini_answers(config: object) -> object:
    is_map = getattr(config, "system_instruction", None) == MAP_SYSTEM
    return response(map_answer() if is_map else reduce_answer())


async def extracted(repo: Repository, company: Company, tag: str) -> Filing:
    """An EXTRACTED filing of the sample call (1 chunk: 2 calls to summarise)."""
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id, exchange_announcement_id=tag))
    assert filing is not None
    await repo.transition(filing.id, FilingStatus.DOWNLOADED)
    await repo.save_document(
        Document(
            filing_id=filing.id,
            path=f"raw/{tag}.pdf",
            sha256=hashlib.sha256(tag.encode()).hexdigest(),
            size_bytes=1,
        )
    )
    await repo.save_transcript(call_transcript(filing.id), text_path=f"text/{tag}.txt")
    return await repo.transition(filing.id, FilingStatus.EXTRACTED)


def make_worker(
    settings: Settings,
    repo: Repository,
    clock: Clock,
    sdk: ModelsByName,
    bus: EventBus,
    *,
    daily_limit: int = 5,
) -> Worker:
    # Primary: 5 requests a day, lite: 3; one of each kept back for retries.
    calls = CallBudget(repo, daily_limit=daily_limit, limits={LITE: 3}, reserve=1, now=clock)
    llm = gemini_client(sdk, fallbacks=[LITE], clock=clock, budget=calls)
    summarize = SummarizeService(
        repo,
        llm,
        ResponseCache(settings.llm_cache_dir, prompt_version="test", enabled=False),
        data_dir=settings.data_dir,
        summaries_dir=settings.summaries_dir,
        max_attempts=3,
        budget=calls,
        now=clock,
    )
    ingest = IngestService(
        repo,
        [FakeExchangeClient(Exchange.NSE)],
        Downloader(settings.raw_dir),
        data_dir=settings.data_dir,
        max_attempts=3,
        dedup_window_days=2,
    )
    extract = ExtractService(
        repo, data_dir=settings.data_dir, text_dir=settings.text_dir, max_attempts=3
    )
    return Worker(repo, ingest=ingest, extract=extract, summarize=summarize, bus=bus, now=clock)


async def test_budget_runs_out_mid_queue_then_the_rest_resumes_after_the_reset(
    settings: Settings, repo: Repository, company: Company, data_dir: Path
) -> None:
    assert company.id is not None
    clock = Clock(NOW)
    sdk = ModelsByName({PRIMARY: gemini_answers, LITE: gemini_answers})
    bus = EventBus()
    events = bus.subscribe("test")
    worker = make_worker(settings, repo, clock, sdk, bus)
    queue = [await extracted(repo, company, tag) for tag in ("a", "b", "c", "d")]

    await worker.process(company.id)

    async def model_of(filing: Filing) -> list[str] | None:
        summary = await repo.get_summary(filing.id)
        return summary.meta.models_used if summary else None

    # Primary: 4 plannable -> two summaries of 2 calls. Lite: 2 plannable -> one. Then nothing.
    assert [await model_of(f) for f in queue] == [[PRIMARY], [PRIMARY], [LITE], None]
    last = await repo.get_filing(queue[3].id)
    assert last is not None and last.status is FilingStatus.EXTRACTED and last.attempts == 0
    assert last.status_reason == (
        "postponed: daily LLM budget exhausted, resumes after 13:30 IST on 27 Nov 2026"
    )
    lite_upgrade = await repo.get_summary_upgrade(queue[2].id)
    assert lite_upgrade is not None and lite_upgrade.due_at == RESET  # primary is out today

    # Before the reset nothing is tried again (and no request is spent finding that out).
    requests = len(sdk.calls)
    clock.now = RESET - timedelta(minutes=1)
    assert not worker.is_ready(last)
    await worker.process(company.id)
    assert len(sdk.calls) == requests

    # 13:30 IST: a new quota day. The postponed summary runs first, then the upgrade.
    clock.now = RESET + timedelta(minutes=1)
    await worker.process(company.id)

    assert await model_of(queue[3]) == [PRIMARY]
    assert await model_of(queue[2]) == [PRIMARY]  # the lite summary, redone with the primary
    resumed = await repo.get_filing(queue[3].id)
    assert resumed is not None and resumed.status is FilingStatus.SUMMARIZED
    received = events.pending()
    assert len(of_type(received, EventType.SUMMARY_READY)) == 4
    [upgraded] = of_type(received, EventType.SUMMARY_UPDATED)
    assert upgraded.filing_id == queue[2].id


async def test_failed_calls_use_up_the_budget_too(
    settings: Settings, repo: Repository, company: Company
) -> None:
    """The primary only answers 503: the map call's 3 attempts and 2 of the reduce call's
    spend all 5 of its requests, though nothing was answered; then the cap stops the retries
    and lite does the rest."""
    assert company.id is not None
    clock = Clock(NOW)
    sdk = ModelsByName({PRIMARY: overloaded(), LITE: gemini_answers})
    worker = make_worker(settings, repo, clock, sdk, EventBus())
    await extracted(repo, company, "a")

    await worker.process(company.id)

    usage = await repo.get_llm_usage(NOW.date())
    assert (usage[PRIMARY].ok_calls, usage[PRIMARY].failed_calls) == (0, 5)
    assert usage[LITE].ok_calls == 2  # map + reduce on the fallback
    assert [model for model in sdk.models_called()].count(PRIMARY) == 5  # never a 6th


async def summarized_by_lite(
    repo: Repository, company: Company, tag: str, due_at: datetime
) -> Filing:
    """A SUMMARIZED filing whose summary the fallback wrote, its upgrade due at `due_at`."""
    filing = await extracted(repo, company, tag)
    summary = make_summary(filing.id)
    meta = summary.meta.model_copy(update={"model": LITE, "models_used": [LITE]})
    await repo.save_summary(summary.model_copy(update={"meta": meta}), "md")
    filing = await repo.transition(filing.id, FilingStatus.SUMMARIZED)
    await repo.schedule_summary_upgrade(filing.id, due_at=due_at, reason="written by lite")
    return filing


async def test_an_outage_one_upgrade_finds_holds_back_the_others_without_a_request(
    settings: Settings, repo: Repository, company: Company
) -> None:
    """27 Nov 2026: the primary answered 503 and every company's upgrade spent its own
    requests finding that out. Now the first upgrade's outage holds back the others (two
    workers, so one was already waiting for its turn) until the primary is expected back."""
    other = await repo.upsert_company(
        make_company(
            name="Tata Consultancy Services Ltd",
            nse_symbol="TCS",
            bse_scrip_code="532540",
            isin="INE467B01029",
        )
    )
    clock = Clock(NOW)
    sdk = ModelsByName({PRIMARY: overloaded(), LITE: gemini_answers})
    worker = make_worker(settings, repo, clock, sdk, EventBus(), daily_limit=20)
    upgrades = [
        await summarized_by_lite(repo, company, "a", NOW),
        await summarized_by_lite(repo, other, "b", NOW),
    ]

    await worker.start()
    assert await worker.sweep() == 2  # both companies have an upgrade due
    await worker.drain()

    assert sdk.models_called() == [PRIMARY] * 3  # one map call's 3 attempts, then no more
    assert worker.upgrades_paused() and not worker.llm_paused()  # new summaries may fall back
    for filing in upgrades:
        summary = await repo.get_summary(filing.id)
        assert summary is not None and summary.meta.models_used == [LITE]  # kept meanwhile

    # The stage expects the primary back after SUMMARY_UPGRADE_RETRY_MINUTES (60).
    clock.advance(minutes=59)
    assert await worker.sweep() == 0
    clock.advance(minutes=2)
    sdk.behaviour[PRIMARY] = gemini_answers
    assert await worker.sweep() == 2
    await worker.drain()
    await worker.stop()

    for filing in upgrades:
        summary = await repo.get_summary(filing.id)
        assert summary is not None and summary.meta.models_used == [PRIMARY]
        assert await repo.get_summary_upgrade(filing.id) is None
