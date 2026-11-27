"""The whole pipeline end to end: respx-mocked NSE/BSE, real download/extract/verify, a fake
LLM, an in-memory DB. Each test drives poll cycles by hand instead of waiting on timers."""

import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import respx

from concalliq.config import Settings
from concalliq.models import Company, FilingStatus, utcnow
from concalliq.pipeline.events import EventType
from concalliq.storage import Repository
from concalliq.summarize.llm import FakeLLMClient, NoKeyLLMClient
from tests.factories import make_discovered_filing, make_summary
from tests.pipeline.helpers import (
    BSE_PDF,
    NSE_PDF,
    FakeExchanges,
    bse_record,
    cycle,
    grounded_answer,
    make_pipeline,
    nse_record,
    of_type,
    running,
    transcript_bytes,
)
from tests.summarize.gemini_stub import (
    FLASH,
    LITE,
    PRIMARY,
    Clock,
    ModelsByName,
    gemini_client,
    quota_error,
    response,
)

NSE_TRANSCRIPT = nse_record("106000001", "Earnings Call Transcript", when="28-Oct-2026 17:38:42")


def clock() -> Clock:
    # Real "now": backoff compares it with updated_at, which the database sets from the clock.
    return Clock(utcnow())


@respx.mock
async def test_filing_appearing_on_the_second_poll_is_summarised_and_announced_once(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    exchanges = FakeExchanges(respx.mock)
    pdf = exchanges.pdf(NSE_PDF, transcript_bytes(tmp_path))
    pipeline = make_pipeline(settings, repo, company, FakeLLMClient(grounded_answer), clock=clock())
    events = pipeline.bus.subscribe("test")

    async with running(pipeline):
        await cycle(pipeline)  # nothing filed yet
        assert of_type(events, EventType.FILING_DETECTED) == []
        exchanges.nse = [NSE_TRANSCRIPT]
        await cycle(pipeline)  # the transcript appears
        await cycle(pipeline)  # a third poll sees it again: nothing new happens

    [filing] = await repo.list_filings()
    assert filing.status is FilingStatus.SUMMARIZED
    assert pdf.call_count == 1
    received = events.pending()
    [ready] = of_type(received, EventType.SUMMARY_READY)
    assert (ready.filing_id, ready.quarter) == (filing.id, "Q2 FY27")
    assert [p.filing_id for p in of_type(received, EventType.FILING_DETECTED)] == [filing.id]
    moves = [
        (p.old_status, p.new_status) for p in of_type(received, EventType.FILING_STATUS_CHANGED)
    ]
    assert moves == [
        (FilingStatus.DISCOVERED, FilingStatus.DOWNLOADED),
        (FilingStatus.DOWNLOADED, FilingStatus.EXTRACTED),
        (FilingStatus.EXTRACTED, FilingStatus.SUMMARIZED),
    ]


@respx.mock
async def test_same_transcript_on_nse_then_bse_gives_one_summary(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    exchanges = FakeExchanges(respx.mock)
    exchanges.pdf(NSE_PDF, transcript_bytes(tmp_path))
    bse_pdf = exchanges.pdf(BSE_PDF, transcript_bytes(tmp_path, "bse"))
    pipeline = make_pipeline(settings, repo, company, FakeLLMClient(grounded_answer), clock=clock())
    events = pipeline.bus.subscribe("test")

    async with running(pipeline):
        exchanges.nse = [NSE_TRANSCRIPT]
        await cycle(pipeline)
        exchanges.bse = [bse_record("guid-1", when="2026-10-28T17:41:16.47")]
        await cycle(pipeline)

    nse, bse = sorted(await repo.list_filings(), key=lambda f: f.exchange != "NSE")
    assert nse.status is FilingStatus.SUMMARIZED
    assert (bse.status, bse.canonical_id) == (FilingStatus.DUPLICATE, nse.id)
    assert bse_pdf.call_count == 0  # caught by metadata, never downloaded
    received = events.pending()
    assert len(of_type(received, EventType.SUMMARY_READY)) == 1
    [updated] = of_type(received, EventType.SUMMARY_UPDATED)  # the late copy is a new source
    assert updated.reason == f"new source: BSE filing {bse.id} (duplicate)"
    summary = await repo.get_summary(nse.id)
    assert summary is not None and [s.note for s in summary.sources] == ["", "duplicate"]


@respx.mock
async def test_both_copies_in_one_poll_the_older_is_processed_first(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    """Regression: with two workers, the BSE copy once won the race and was downloaded."""
    exchanges = FakeExchanges(respx.mock)
    exchanges.pdf(NSE_PDF, transcript_bytes(tmp_path))
    bse_pdf = exchanges.pdf(BSE_PDF, transcript_bytes(tmp_path, "bse"))
    exchanges.nse = [NSE_TRANSCRIPT]
    exchanges.bse = [bse_record("guid-1", when="2026-10-28T17:41:16.47")]
    pipeline = make_pipeline(settings, repo, company, FakeLLMClient(grounded_answer), clock=clock())

    async with running(pipeline):
        await cycle(pipeline)

    statuses = {f.exchange: f.status for f in await repo.list_filings()}
    assert statuses == {"NSE": FilingStatus.SUMMARIZED, "BSE": FilingStatus.DUPLICATE}
    assert bse_pdf.call_count == 0


@respx.mock
async def test_restart_finishes_an_extracted_filing_without_downloading_again(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    exchanges = FakeExchanges(respx.mock)
    pdf = exchanges.pdf(NSE_PDF, transcript_bytes(tmp_path))
    exchanges.nse = [NSE_TRANSCRIPT]
    # First run: no LLM available, so the filing stops at EXTRACTED; then the service "dies".
    first = make_pipeline(settings, repo, company, NoKeyLLMClient(PRIMARY), clock=clock())
    async with running(first):
        await cycle(first)
    [filing] = await repo.list_filings()
    assert filing.status is FilingStatus.EXTRACTED

    # Restart with a working LLM: start() alone resumes it (no poll needed).
    second = make_pipeline(settings, repo, company, FakeLLMClient(grounded_answer), clock=clock())
    events = second.bus.subscribe("test")
    async with running(second):
        await second.worker.drain()

    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.SUMMARIZED
    assert pdf.call_count == 1  # downloaded once, in the first run
    assert [p.new_status for p in of_type(events, EventType.FILING_STATUS_CHANGED)] == [
        FilingStatus.SUMMARIZED
    ]


@respx.mock
async def test_audio_only_then_transcript_is_processed_and_linked(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    exchanges = FakeExchanges(respx.mock)
    exchanges.pdf(NSE_PDF, transcript_bytes(tmp_path))
    audio = nse_record(
        "106000000", "Audio Recording of Earnings Call", when="27-Oct-2026 19:05:00", url=None
    )
    pipeline = make_pipeline(settings, repo, company, FakeLLMClient(grounded_answer), clock=clock())

    async with running(pipeline):
        exchanges.nse = [audio]
        await cycle(pipeline)
        [recording] = await repo.list_filings()
        assert recording.status is FilingStatus.AUDIO_ONLY  # stored, nothing to process yet
        exchanges.nse = [audio, NSE_TRANSCRIPT]  # the transcript is filed a day later
        await cycle(pipeline)

    transcript = next(f for f in await repo.list_filings() if f.id != recording.id)
    linked = await repo.get_filing(recording.id)
    assert transcript.status is FilingStatus.SUMMARIZED
    assert linked is not None
    assert (linked.status, linked.canonical_id) == (FilingStatus.SUPERSEDED, transcript.id)
    assert (
        linked.status_reason is not None and "audio recording of the call" in linked.status_reason
    )
    summary = await repo.get_summary(transcript.id)
    assert summary is not None
    assert [s.note for s in summary.sources] == ["", "audio recording of the call"]


@respx.mock
async def test_one_exchange_down_does_not_stop_the_other(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    exchanges = FakeExchanges(respx.mock)
    exchanges.pdf(BSE_PDF, transcript_bytes(tmp_path))
    exchanges.nse_status = 503
    exchanges.bse = [bse_record("guid-1", when="2026-10-28T17:41:16.47")]
    pipeline = make_pipeline(settings, repo, company, FakeLLMClient(grounded_answer), clock=clock())
    events = pipeline.bus.subscribe("test")

    async with running(pipeline):
        await cycle(pipeline)

    [filing] = await repo.list_filings()
    assert (filing.exchange, filing.status) == ("BSE", FilingStatus.SUMMARIZED)
    [error] = of_type(events, EventType.PIPELINE_ERROR)
    assert error.stage == "watch" and "NSE" in error.error


@respx.mock
async def test_fallback_summary_is_redone_with_the_primary_after_its_quota_resets(
    settings: Settings, repo: Repository, company: Company, tmp_path: Path
) -> None:
    exchanges = FakeExchanges(respx.mock)
    exchanges.pdf(NSE_PDF, transcript_bytes(tmp_path))
    exchanges.nse = [NSE_TRANSCRIPT]
    now = clock()
    lite_answers = ModelsByName(  # the primary's daily quota is spent; lite answers
        {
            PRIMARY: quota_error("3600s"),
            LITE: lambda config: response(grounded_answer(_as_request(config))),
        }
    )
    llm = gemini_client(lite_answers, fallbacks=[LITE], clock=now)
    pipeline = make_pipeline(settings, repo, company, llm, clock=now)
    events = pipeline.bus.subscribe("test")

    async with running(pipeline):
        await cycle(pipeline)
        [filing] = await repo.list_filings()
        summary = await repo.get_summary(filing.id)
        assert summary is not None and summary.meta.models_used == [LITE]
        await cycle(pipeline)  # before the reset: nothing to redo yet
        assert of_type(events, EventType.SUMMARY_UPDATED) == []

        now.advance(seconds=3601)  # the quota resets
        lite_answers.behaviour[PRIMARY] = lite_answers.behaviour[LITE]
        await cycle(pipeline)

    [updated] = of_type(events, EventType.SUMMARY_UPDATED)
    assert updated.filing_id == filing.id and updated.models_used == [PRIMARY]
    stored = await repo.get_summary(filing.id)
    assert stored is not None and stored.meta.models_used == [PRIMARY]
    assert await repo.get_summary_upgrade(filing.id) is None


def _as_request(config: object) -> object:
    """grounded_answer only looks at the step; the map step's system prompt starts so."""
    system = getattr(config, "system_instruction", "") or ""
    return SimpleNamespace(step="map" if system.startswith("You extract") else "reduce")


async def test_startup_queues_upgrades_for_summaries_by_another_model(
    settings: Settings, repo: Repository, company: Company
) -> None:
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None
    lite_summary = make_summary(filing.id)
    lite_summary = lite_summary.model_copy(
        update={"meta": lite_summary.meta.model_copy(update={"model": LITE})}
    )
    await repo.save_summary(lite_summary, "md")
    now = clock()
    pipeline = make_pipeline(settings, repo, company, NoKeyLLMClient(PRIMARY), clock=now)

    await pipeline.start()
    await pipeline.stop()

    upgrade = await repo.get_summary_upgrade(filing.id)
    assert upgrade is not None and upgrade.due_at <= now.now
    assert "another model than the primary" in upgrade.reason


async def test_a_fallback_summary_is_queued_at_startup_unless_auto_upgrade_is_off(
    settings: Settings, repo: Repository, company: Company
) -> None:
    """The six samples of 27 Nov: written by gemini-3.6-flash with gemini-3.8-flash configured.
    AUTO_UPGRADE_ON_STARTUP=false keeps them as they are once their queue is cleared."""
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None
    summary = make_summary(filing.id)
    meta = summary.meta.model_copy(
        update={"model": FLASH, "primary_model": PRIMARY, "models_used": [FLASH]}
    )
    await repo.save_summary(summary.model_copy(update={"meta": meta}), "md")

    kept = settings.model_copy(update={"auto_upgrade_on_startup": False})
    pipeline = make_pipeline(kept, repo, company, NoKeyLLMClient(PRIMARY), clock=clock())
    await pipeline.start()
    await pipeline.stop()
    assert await repo.get_summary_upgrade(filing.id) is None

    pipeline = make_pipeline(settings, repo, company, NoKeyLLMClient(PRIMARY), clock=clock())
    await pipeline.start()  # the default: queued, to be redone with the primary
    await pipeline.stop()
    assert await repo.get_summary_upgrade(filing.id) is not None


@respx.mock
async def test_run_stops_promptly_when_asked(
    settings: Settings, repo: Repository, company: Company
) -> None:
    FakeExchanges(respx.mock)
    slow = settings.model_copy(update={"poll_interval_seconds": 3600})
    pipeline = make_pipeline(slow, repo, company, FakeLLMClient(grounded_answer), clock=clock())
    stop = asyncio.Event()

    task = asyncio.create_task(pipeline.run(stop))
    await asyncio.sleep(0.05)  # first poll done, now waiting an hour for the next one
    stop.set()
    await asyncio.wait_for(task, timeout=2)  # woke up and shut down at once


@respx.mock
async def test_an_empty_database_backfills_the_latest_results_season_first(
    settings: Settings, repo: Repository, company: Company
) -> None:
    """BACKFILL_ON_EMPTY_DB: a fresh install shows the latest season's calls, not just the
    last 3 days. The fake exchanges ignore dates, so check what was asked for."""
    FakeExchanges(respx.mock)
    first_start = settings.model_copy(
        update={"backfill_on_empty_db": True, "poll_interval_seconds": 3600}
    )
    pipeline = make_pipeline(
        first_start,
        repo,
        company,
        FakeLLMClient(grounded_answer),
        clock=clock(),
        today=date(2026, 11, 26),
    )
    stop = asyncio.Event()

    task = asyncio.create_task(pipeline.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=2)

    nse_from = [
        call.request.url.params["from_date"]
        for call in respx.mock.calls
        if call.request.url.host == "www.nseindia.in"
    ]
    assert nse_from == ["01-10-2026", "23-11-2026"]  # the season, then the usual window
