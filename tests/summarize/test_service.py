"""Map-reduce orchestration with the fake LLM, a real in-memory DB and a temp data dir."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from concalliq.models import (
    CallSession,
    Company,
    ConcallSummary,
    Document,
    Exchange,
    Filing,
    FilingStatus,
    SpeakerRole,
    Turn,
)
from concalliq.storage import Repository
from concalliq.summarize.budget import CallBudget
from concalliq.summarize.llm import FakeLLMClient, LLMRequest, LLMUnavailableError, ResponseCache
from concalliq.summarize.prompts import MAP_SYSTEM, PROMPT_VERSION
from concalliq.summarize.service import SummarizeReport, SummarizeService
from tests.factories import make_discovered_filing, make_transcript
from tests.summarize.gemini_stub import (
    FLASH,
    LITE,
    PRIMARY,
    Clock,
    ModelsByName,
    gemini_client,
    overloaded,
    quota_error,
    response,
)
from tests.summarize.sample_call import call_transcript, ev, map_answer, reduce_answer


async def extracted_filing(
    repo: Repository, company: Company, announcement_id: str = "a"
) -> Filing:
    assert company.id is not None
    filing = await repo.add_filing(
        make_discovered_filing(company.id, exchange_announcement_id=announcement_id)
    )
    assert filing is not None
    await repo.transition(filing.id, FilingStatus.DOWNLOADED)
    await repo.save_document(
        Document(
            filing_id=filing.id,
            path=f"raw/{announcement_id}.pdf",
            sha256=hashlib.sha256(announcement_id.encode()).hexdigest(),
            size_bytes=1,
        )
    )
    await repo.save_transcript(call_transcript(filing.id), text_path="text/INFY/FY27-Q2.txt")
    return await repo.transition(filing.id, FilingStatus.EXTRACTED)


def service(repo: Repository, data_dir: Path, llm: FakeLLMClient, **options) -> SummarizeService:  # noqa: ANN003
    return SummarizeService(
        repo,
        llm,
        ResponseCache(data_dir / "cache" / "llm", prompt_version="v1"),
        data_dir=data_dir,
        summaries_dir=data_dir / "summaries",
        max_attempts=2,
        **options,
    )


def answers(request: LLMRequest) -> str:
    return map_answer() if request.step == "map" else reduce_answer()


def gemini_answers(config: object) -> object:
    """`answers`, for the SDK stand-in (it only sees the config, so tell steps apart by it)."""
    is_map = getattr(config, "system_instruction", None) == MAP_SYSTEM
    return response(map_answer() if is_map else reduce_answer())


async def test_end_to_end_summary_is_verified_saved_and_marked(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    llm = FakeLLMClient(answers)

    report = await service(repo, data_dir, llm).run()

    [summary] = report.summarized
    assert summary.company == "Infosys Ltd" and summary.quarter == "Q2 FY27"
    assert (summary.nse_symbol, summary.scrip_code) == ("INFY", "500209")
    assert summary.source == "NSE"
    assert [m.metric for m in summary.key_metrics] == ["Revenue", "EBITDA margin"]
    assert summary.tone is not None and summary.tone.label == "positive"
    assert summary.meta.verification.dropped == 0
    assert summary.meta.llm_calls == len(llm.calls("map")) + 1  # map per chunk + one reduce
    assert summary.meta.thinking_levels == {"map": "low", "reduce": "medium"}
    assert summary.meta.tokens.total == 160 * summary.meta.llm_calls  # the fake's usage

    reloaded = await repo.get_filing(filing.id)
    assert reloaded is not None and reloaded.status is FilingStatus.SUMMARIZED
    assert await repo.get_summary(filing.id) == summary
    json_path = data_dir / "summaries" / "INFY" / "FY27-Q2.json"
    md_path = data_dir / "summaries" / "INFY" / "FY27-Q2.md"
    assert json.loads(json_path.read_text())["quarter"] == "Q2 FY27"
    assert md_path.read_text().startswith("# Infosys Ltd — Q2 FY27 earnings call")
    assert await repo.get_summary_markdown(filing.id) == md_path.read_text()


async def test_prompts_carry_the_chunk_and_the_candidates(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    await extracted_filing(repo, company)
    llm = FakeLLMClient(answers)
    await service(repo, data_dir, llm).run()

    [map_request] = llm.calls("map")
    assert map_request.thinking_level == "low"
    assert "[T2] Ravi Kumar (management)" in map_request.prompt
    assert "key_metrics" in json.dumps(map_request.schema)
    [reduce_request] = llm.calls("reduce")
    assert reduce_request.thinking_level == "medium"
    assert '"cid": "c1.km1"' in reduce_request.prompt  # candidate ids from the map step
    assert "tldr" in json.dumps(reduce_request.schema)


async def test_invented_items_are_dropped_and_logged_in_meta(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    await extracted_filing(repo, company)
    sneaky = reduce_answer(
        key_metrics=[
            {
                "id": "km9",
                "metric": "Order book",
                "value": "₹50,000 crore",
                "evidence": [ev("our order book stands at ₹50,000 crore")],
            }
        ],
        tldr=[{"text": "Order book hit ₹50,000 crore.", "based_on": ["km9"]}],
    )
    llm = FakeLLMClient(lambda r: map_answer() if r.step == "map" else sneaky)

    [summary] = (await service(repo, data_dir, llm).run()).summarized

    assert "Order book" not in [m.metric for m in summary.key_metrics]
    assert all("50,000" not in line.text for line in summary.tldr)
    dropped = summary.meta.verification.dropped_items
    assert {d.section for d in dropped} == {"key_metrics", "tldr"}


async def test_invalid_json_is_retried_once_with_the_error(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    llm = FakeLLMClient(
        queue={"map": ["not json at all", map_answer()], "reduce": [reduce_answer()]}
    )

    report = await service(repo, data_dir, llm).run()

    assert len(report.summarized) == 1
    first, retry = llm.calls("map")
    assert "YOUR PREVIOUS ANSWER WAS INVALID" in retry.prompt
    assert retry.prompt.startswith(first.prompt)
    reloaded = await repo.get_filing(filing.id)
    assert reloaded is not None and reloaded.status is FilingStatus.SUMMARIZED


async def test_invalid_json_twice_fails_the_filing_clearly(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    llm = FakeLLMClient(queue={"map": ['{"key_metrics": "oops"}', "still not json"]})

    report = await service(repo, data_dir, llm).run()

    assert report.summarized == []
    failed = await repo.get_filing(filing.id)
    assert failed is not None and failed.status is FilingStatus.FAILED
    assert "map: the model returned invalid JSON twice" in (failed.last_error or "")


TONE = {"label": "positive", "score": 0.5, "rationale": "steady quarter"}
# What gemini-3.6-flash answered for Sun Pharma's reduce step on 27 Nov 2026: valid JSON, but
# only the TL;DR (citing ids that aren't there) and the tone; every section empty.
TLDR_ONLY = json.dumps({"tldr": [{"text": "Sales grew.", "based_on": ["km1"]}], "tone": TONE})


async def test_reduce_answer_without_items_gets_the_one_retry(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    llm = FakeLLMClient(queue={"map": [map_answer()], "reduce": [TLDR_ONLY, reduce_answer()]})

    report = await service(repo, data_dir, llm).run()

    [summary] = report.summarized
    assert summary.meta.verification.kept > 0
    first, retry = llm.calls("reduce")
    assert "every section is empty" in retry.prompt and "every section" not in first.prompt
    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.SUMMARIZED


async def test_map_that_finds_nothing_fails_without_a_reduce_call(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    llm = FakeLLMClient(queue={"map": ["{}"]})

    await service(repo, data_dir, llm).run()

    assert llm.calls("reduce") == []
    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.FAILED
    assert "found nothing to summarise" in (after.last_error or "")


async def test_rerun_that_keeps_nothing_leaves_the_old_summary(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    await service(repo, data_dir, FakeLLMClient(answers)).run()
    old = await repo.get_summary(filing.id)
    assert old is not None and old.meta.verification.kept > 0
    unbacked = json.dumps(
        {
            "key_metrics": [
                {
                    "id": "km1",
                    "metric": "Revenue growth",
                    "value": "99%",
                    "evidence": [ev("revenue grew 99% this quarter")],  # not in the call
                }
            ],
            "tone": TONE,
        }
    )
    llm = FakeLLMClient(queue={"map": [map_answer()], "reduce": [unbacked]}, model="other")
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None

    report = SummarizeReport()
    await service(repo, data_dir, llm).summarize(summarized, report, again=True)

    assert report.summarized == [] and "kept the old summary" in report.failures[0]
    stored = await repo.get_summary(filing.id)
    assert stored == old


async def test_api_outage_is_not_the_filings_fault_and_stops_the_run(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    """A Gemini 503 / quota error leaves filings untouched (no attempt counted), and the run
    stops instead of hitting the same outage for every other filing."""
    first = await extracted_filing(repo, company, "first")
    second = await extracted_filing(repo, company, "second")

    def down(request: LLMRequest) -> str:
        raise LLMUnavailableError("map: Gemini call failed: 503 UNAVAILABLE")

    llm = FakeLLMClient(down)
    report = await service(repo, data_dir, llm).run()

    assert report.api_unavailable and len(report.failures) == 1
    assert len(llm.requests) == 1  # the second filing was not tried
    for filing in (first, second):
        after = await repo.get_filing(filing.id)
        assert after is not None
        assert (after.status, after.attempts) == (FilingStatus.EXTRACTED, 0)


async def test_fallback_model_is_recorded_in_meta_markdown_and_status_reason(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    sdk = ModelsByName({PRIMARY: overloaded(), LITE: gemini_answers})

    report = await service(
        repo, data_dir, gemini_client(sdk, fallbacks=[LITE], max_attempts=1)
    ).run()

    [summary] = report.summarized
    assert summary.meta.model == LITE  # what wrote it
    assert summary.meta.primary_model == PRIMARY  # what was configured
    assert summary.meta.models_used == [LITE]  # every model that answered
    assert [(c.step, c.model) for c in summary.meta.calls][-1] == ("reduce", LITE)
    assert {c.model for c in summary.meta.calls} == {LITE}
    markdown = await repo.get_summary_markdown(filing.id)
    assert markdown is not None
    assert (
        f"({LITE}: fallback because {PRIMARY} was unavailable, prompt {PROMPT_VERSION};" in markdown
    )
    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.SUMMARIZED
    assert (
        after.status_reason == f"summarised with fallback model {LITE} ({PRIMARY} was unavailable)"
    )


async def test_primary_back_online_is_not_served_fallback_answers_from_the_cache(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    """Fallback answers are cached under the fallback's name; the primary asks afresh."""
    await extracted_filing(repo, company, "first")
    during_outage = ModelsByName({PRIMARY: overloaded(), LITE: gemini_answers})
    await service(
        repo, data_dir, gemini_client(during_outage, fallbacks=[LITE], max_attempts=1)
    ).run()

    second = await extracted_filing(repo, company, "second")  # same transcript, same prompts
    recovered = ModelsByName({PRIMARY: gemini_answers, LITE: gemini_answers})
    report = await service(repo, data_dir, gemini_client(recovered, fallbacks=[LITE])).run(
        [second.id]
    )

    [summary] = report.summarized
    assert set(recovered.models_called()) == {PRIMARY}
    assert summary.meta.cached_calls == 0 and summary.meta.models_used == [PRIMARY]
    assert all(not call.cached and call.model == PRIMARY for call in summary.meta.calls)


async def test_all_models_down_leaves_the_filing_extracted_with_a_clear_reason(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    down = ModelsByName({PRIMARY: overloaded(), LITE: overloaded()})

    report = await service(repo, data_dir, gemini_client(down, fallbacks=[LITE])).run()

    assert report.api_unavailable and report.summarized == []
    after = await repo.get_filing(filing.id)
    assert after is not None
    assert (after.status, after.attempts) == (FilingStatus.EXTRACTED, 0)  # not FAILED
    assert after.status_reason == (
        "summary postponed, will retry: map: all Gemini models unavailable "
        f"({PRIMARY}: 503; {LITE}: 503)"
    )

    # The next run, once Gemini answers again, summarises it and replaces the note.
    healthy = ModelsByName({PRIMARY: gemini_answers})
    await service(repo, data_dir, gemini_client(healthy)).run()
    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.SUMMARIZED
    assert after.status_reason == f"summarised by {PRIMARY}"


async def test_a_note_like_promoted_to_canonical_survives_a_normal_summary(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    await repo.set_status_reason(filing.id, "promoted to canonical: filing 9 was a cover letter")

    await service(repo, data_dir, FakeLLMClient(answers)).run()

    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.SUMMARIZED
    assert after.status_reason == "promoted to canonical: filing 9 was a cover letter"


async def test_rerun_uses_the_cache_and_spends_no_quota(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    first = FakeLLMClient(answers)
    await service(repo, data_dir, first).run()

    second = FakeLLMClient(answers)
    company_row = await repo.get_company(filing.company_id)
    transcript = await repo.get_transcript(filing.id)
    assert company_row is not None and transcript is not None
    summary = await service(repo, data_dir, second).build_summary(filing, company_row, transcript)

    assert second.requests == []
    assert (summary.meta.llm_calls, summary.meta.cached_calls) == (0, len(first.requests))


@pytest.mark.parametrize(
    "status", [FilingStatus.DUPLICATE, FilingStatus.SUPERSEDED, FilingStatus.SKIPPED]
)
async def test_only_canonical_filings_are_summarised(
    repo: Repository, company: Company, data_dir: Path, status: FilingStatus
) -> None:
    canonical = await extracted_filing(repo, company, "canon")
    other = await extracted_filing(repo, company, "other")
    if status is FilingStatus.DUPLICATE:
        other = await repo.mark_duplicate(other.id, canonical_id=canonical.id, reason="twin")
    elif status is FilingStatus.SUPERSEDED:
        other = await repo.mark_superseded(other.id, newer_id=canonical.id, reason="old")
    else:
        other = await repo.transition(other.id, FilingStatus.SKIPPED, reason="not a transcript")
    llm = FakeLLMClient(answers)
    summarizer = service(repo, data_dir, llm)

    report = await summarizer.run()  # pending work = canonical EXTRACTED filings only
    assert [s.filing_id for s in report.summarized] == [canonical.id]

    explicit = SummarizeReport()
    await summarizer.summarize(other, explicit)  # asking for it by id is refused
    assert explicit.summarized == [] and "not a canonical EXTRACTED" in explicit.failures[0]


async def test_sources_list_the_other_exchange_copy(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    canonical = await extracted_filing(repo, company)
    assert company.id is not None
    twin = await repo.add_filing(
        make_discovered_filing(
            company.id,
            exchange=Exchange.BSE,
            exchange_announcement_id="b",
            attachment_url="https://www.bseindia.com/xml-data/corpfiling/AttachLive/b.pdf",
        )
    )
    assert twin is not None
    await repo.mark_duplicate(twin.id, canonical_id=canonical.id, reason="same call")

    [summary] = (await service(repo, data_dir, FakeLLMClient(answers)).run()).summarized

    assert [(s.exchange, s.note) for s in summary.sources] == [
        (Exchange.NSE, ""),
        (Exchange.BSE, "duplicate"),
    ]


async def test_company_website_source_is_recorded_with_the_exchange_url(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    from concalliq.models import DocumentSource

    filing = await extracted_filing(repo, company)
    website = "https://investors.acme.example/q2-transcript.pdf"
    await repo.save_document(
        Document(
            filing_id=filing.id,
            path="raw/a.linked.pdf",
            sha256="e" * 64,
            size_bytes=1,
            source=DocumentSource.COMPANY_WEBSITE,
            source_url=website,
        )
    )
    await repo.save_transcript(call_transcript(filing.id))  # save_document cleared it

    [summary] = (await service(repo, data_dir, FakeLLMClient(answers)).run()).summarized

    assert summary.source == "company_website (linked from NSE filing)"
    assert summary.source_url == website
    assert [(s.kind, s.url) for s in summary.sources] == [
        ("exchange_filing", filing.attachment_url),  # the exchange filing URL is kept
        ("company_website", website),
    ]


async def test_again_resummarises_and_replaces_a_fallback_summary(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    """Once the primary model is back, a fallback model's summary can be redone with it."""
    filing = await extracted_filing(repo, company)
    during_outage = ModelsByName({PRIMARY: overloaded(), LITE: gemini_answers})
    await service(
        repo, data_dir, gemini_client(during_outage, fallbacks=[LITE], max_attempts=1)
    ).run()
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None

    refused = SummarizeReport()
    healthy = gemini_client(ModelsByName({PRIMARY: gemini_answers}))
    await service(repo, data_dir, healthy).summarize(summarized, refused)
    assert refused.summarized == [] and "--again" in refused.failures[0]

    report = SummarizeReport()
    await service(repo, data_dir, healthy).summarize(summarized, report, again=True)

    [summary] = report.summarized
    assert summary.meta.models_used == [PRIMARY]
    stored = await repo.get_summary(filing.id)
    assert stored is not None and stored.meta.models_used == [PRIMARY]
    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.SUMMARIZED
    assert after.status_reason == f"summarised by {PRIMARY}"


# ---------------------------------------------------------------------- upgrades to the primary

QUOTA_RESET = timedelta(seconds=65256)  # what Gemini said on 2026-11-26: ~18 h


async def test_quota_fallback_queues_an_upgrade_for_when_the_quota_resets(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    clock = Clock()
    sdk = ModelsByName({PRIMARY: quota_error("65256s"), LITE: gemini_answers})
    llm = gemini_client(sdk, fallbacks=[LITE], clock=clock)

    await service(repo, data_dir, llm, now=clock).run()

    upgrade = await repo.get_summary_upgrade(filing.id)
    assert upgrade is not None
    assert upgrade.due_at == clock.now + QUOTA_RESET
    assert upgrade.reason == (
        f"written by {LITE} ({PRIMARY}: 429 daily quota spent, retry in 18.1 h)"
    )
    assert sdk.models_called().count(PRIMARY) == 1  # later calls skipped the spent model


async def test_503_fallback_queues_an_upgrade_after_the_configured_wait(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    clock = Clock()
    sdk = ModelsByName({PRIMARY: overloaded(), LITE: gemini_answers})
    llm = gemini_client(sdk, fallbacks=[LITE], max_attempts=1, clock=clock)

    await service(repo, data_dir, llm, now=clock, upgrade_retry_minutes=30).run()

    upgrade = await repo.get_summary_upgrade(filing.id)
    assert upgrade is not None and upgrade.due_at == clock.now + timedelta(minutes=30)


async def test_upgrade_waits_while_the_primary_is_out_then_replaces_the_summary(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    clock = Clock()
    sdk = ModelsByName({PRIMARY: quota_error("65256s"), LITE: gemini_answers})
    llm = gemini_client(sdk, fallbacks=[LITE], clock=clock)
    summarizer = service(repo, data_dir, llm, now=clock)
    await summarizer.run()
    lite_calls = sdk.models_called().count(LITE)

    # Too early: the primary is still out. No request at all, the old summary stays.
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None
    early = SummarizeReport()
    await summarizer.upgrade(summarized, early)
    assert early.summarized == [] and early.api_unavailable
    assert sdk.models_called().count(LITE) == lite_calls  # never fell back again
    stored = await repo.get_summary(filing.id)
    assert stored is not None and stored.meta.models_used == [LITE]
    upgrade = await repo.get_summary_upgrade(filing.id)
    assert upgrade is not None and upgrade.due_at == clock.now + QUOTA_RESET

    # After the reset the primary answers: the summary is replaced, the upgrade done.
    clock.advance(seconds=QUOTA_RESET.total_seconds() + 1)
    sdk.behaviour[PRIMARY] = gemini_answers
    report = SummarizeReport()
    await summarizer.upgrade(summarized, report)

    [upgraded] = report.summarized
    assert upgraded.meta.models_used == [PRIMARY]
    stored = await repo.get_summary(filing.id)
    assert stored is not None and stored.meta.models_used == [PRIMARY]
    assert await repo.get_summary_upgrade(filing.id) is None
    after = await repo.get_filing(filing.id)
    assert after is not None and after.status_reason == f"summarised by {PRIMARY}"


async def test_lite_summary_upgrade_may_land_on_the_full_flash_model_never_on_lite(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    """Chain 3.8-flash -> 3.6-flash -> lite: a lite summary's upgrade may use 3.8-flash or
    3.6-flash, never lite again. On 3.6-flash, the last step up waits for the quota reset."""
    filing = await extracted_filing(repo, company)
    clock = Clock()  # 13:30 UTC on 26 Nov; the quota resets at 08:00 UTC on 27 Nov
    sdk = ModelsByName({PRIMARY: overloaded(), FLASH: overloaded(), LITE: gemini_answers})
    llm = gemini_client(sdk, fallbacks=[FLASH, LITE], max_attempts=1, clock=clock)
    summarizer = service(repo, data_dir, llm, now=clock)
    await summarizer.run()
    stored = await repo.get_summary(filing.id)
    assert stored is not None and stored.meta.models_used == [LITE]

    sdk.behaviour[FLASH] = gemini_answers  # 3.6-flash is back; 3.8-flash still overloaded
    lite_calls = sdk.models_called().count(LITE)
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None
    report = SummarizeReport()
    await summarizer.upgrade(summarized, report)

    [upgraded] = report.summarized
    assert upgraded.meta.models_used == [FLASH]
    assert sdk.models_called().count(LITE) == lite_calls  # never fell back to lite again
    upgrade = await repo.get_summary_upgrade(filing.id)
    assert upgrade is not None and upgrade.due_at == datetime(2026, 11, 27, 8, 0, tzinfo=UTC)
    assert upgrade.reason.startswith(f"written by {FLASH}")


async def test_full_flash_summary_upgrade_asks_the_primary_only(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    clock = Clock()
    sdk = ModelsByName({PRIMARY: overloaded(), FLASH: gemini_answers, LITE: gemini_answers})
    llm = gemini_client(sdk, fallbacks=[FLASH, LITE], max_attempts=1, clock=clock)
    summarizer = service(repo, data_dir, llm, now=clock)
    await summarizer.run()  # 3.8-flash overloaded: 3.6-flash wrote it
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None
    requests = len(sdk.calls)

    report = SummarizeReport()
    await summarizer.upgrade(summarized, report)

    assert report.summarized == [] and report.api_unavailable
    assert sdk.models_called()[requests:] == [PRIMARY]  # one request, no fallback at all
    stored = await repo.get_summary(filing.id)
    assert stored is not None and stored.meta.models_used == [FLASH]


async def test_reverify_starts_from_the_draft_without_any_llm_call(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    await service(repo, data_dir, FakeLLMClient(answers)).run()
    draft_path = data_dir / "summaries" / "INFY" / "FY27-Q2.draft.json"
    draft = ConcallSummary.model_validate_json(draft_path.read_text())
    stored = await repo.get_summary(filing.id)
    assert stored is not None and len(stored.key_metrics) == 2
    # An older verifier wrongly dropped EBITDA margin, and wrongly kept a bad revenue figure:
    bad = draft.key_metrics[0].model_copy(update={"value": "₹9,999 crore"})
    draft_path.write_text(
        draft.model_copy(update={"key_metrics": [bad, draft.key_metrics[1]]}).model_dump_json()
    )
    await repo.save_summary(stored.model_copy(update={"key_metrics": [bad]}), "old markdown")

    no_llm = FakeLLMClient(queue={})  # any LLM call would fail the test
    summarizer = service(repo, data_dir, no_llm)
    first, second = SummarizeReport(), SummarizeReport()
    await summarizer.reverify(filing, first)
    await summarizer.reverify(filing, second)  # repeatable: same input, same answer

    assert no_llm.requests == []
    for report in (first, second):
        [rechecked] = report.summarized
        assert [m.metric for m in rechecked.key_metrics] == ["EBITDA margin"]  # back again
        dropped = rechecked.meta.verification.dropped_items
        assert "9999 not in its evidence quotes" in dropped[0].reason
    markdown = await repo.get_summary_markdown(filing.id)
    assert markdown is not None and markdown != "old markdown"


async def test_map_prompt_carries_the_sector_checklist(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    await extracted_filing(repo, company)  # Infosys: IT Services
    llm = FakeLLMClient(answers)
    await service(repo, data_dir, llm).run()
    prompt = llm.calls("map")[0].prompt
    assert "Sector: IT Services" in prompt
    assert "attrition, utilisation, guidance" in prompt
    assert "extract each ONLY if this part states it" in prompt


async def test_guidance_revision_from_the_media_call_is_kept(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    """Infosys Q2 FY27: the old range (1.5% to 3%) was only said in the media call."""
    old = "So if you look at our guidance, our last guidance was 1.5% to 3%."
    new = "Our revenue growth guidance is 1% to 2% YoY in constant currency terms."
    media = Turn(
        speaker="Jayesh Sanghrajka",
        role=SpeakerRole.MANAGEMENT,
        text=old,
        session=CallSession.MEDIA_CALL,
    )
    earnings = Turn(
        speaker="Salil Parekh",
        role=SpeakerRole.MANAGEMENT,
        text=new,
        session=CallSession.EARNINGS_CALL,
    )
    filing = await extracted_filing(repo, company)
    text = f"Jayesh Sanghrajka: {old}\n\nSalil Parekh: {new}"
    await repo.save_transcript(
        make_transcript(filing.id, turns=[media, earnings], text=text, char_count=len(text)),
        text_path="text/INFY/FY27-Q2.txt",
    )
    revision = {
        "id": "g1",
        "text": "FY27 revenue growth guidance revised from 1.5% to 3% to 1% to 2%.",
        "evidence": [ev(old, "Jayesh Sanghrajka"), ev(new, "Salil Parekh")],
    }

    def answer(request: LLMRequest) -> str:
        if request.step == "map":
            return json.dumps({"guidance": [revision]})
        return json.dumps({"guidance": [revision], "tone": {"label": "cautious", "score": -0.2}})

    llm = FakeLLMClient(answer)
    report = await service(repo, data_dir, llm).run()

    assert '"session": "media_call"' in llm.calls("reduce")[0].prompt  # candidates reach reduce
    [summary] = report.summarized
    [guidance] = summary.guidance
    assert "1.5% to 3% to 1% to 2%" in guidance.text and guidance.flags == []


async def test_invalid_json_on_a_rerun_keeps_the_old_summary(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)
    await service(repo, data_dir, FakeLLMClient(answers)).run()
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None

    report = SummarizeReport()
    broken = FakeLLMClient(lambda request: "not json", model="broken-model")  # no cache hits
    await service(repo, data_dir, broken).summarize(summarized, report, again=True)

    assert "invalid JSON twice" in report.failures[0]
    after = await repo.get_filing(filing.id)
    assert after is not None and after.status is FilingStatus.SUMMARIZED  # not FAILED
    assert await repo.get_summary(filing.id) is not None


# ---------------------------------------------------------------------- the daily budget


async def test_plan_shows_the_queue_without_calling_the_api(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    clock = Clock(datetime(2026, 11, 26, 13, 30, tzinfo=UTC))
    budget = CallBudget(repo, daily_limit=5, limits={LITE: 3}, reserve=1, now=clock)
    llm = FakeLLMClient(answers, model=PRIMARY, fallback_models=[LITE])
    summarizer = service(repo, data_dir, llm, budget=budget, now=clock)
    new = [await extracted_filing(repo, company, tag) for tag in ("a", "b", "c")]
    redo = await extracted_filing(repo, company, "d")  # stands in for a summary to upgrade

    plans = await summarizer.plan(new, upgrades=[redo])

    assert llm.requests == []
    assert [(p.filing_id, p.calls, p.model, p.upgrade) for p in plans] == [
        (new[0].id, 2, PRIMARY, False),
        (new[1].id, 2, PRIMARY, False),
        (new[2].id, 2, LITE, False),  # the primary has 0 plannable left
        (redo.id, 2, None, True),  # an upgrade may only use the primary: wait for the reset
    ]
    assert plans[3].resumes_at == datetime(2026, 11, 27, 8, 0, tzinfo=UTC)


async def test_plan_puts_a_lite_upgrade_on_the_full_flash_model_when_the_primary_is_spent(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    clock = Clock(datetime(2026, 11, 26, 13, 30, tzinfo=UTC))
    budget = CallBudget(repo, daily_limit=20, reserve=2, now=clock)
    for _ in range(19):
        await budget.record(PRIMARY, ok=False)  # 1 left: less than the reserve + 2 calls
    filing = await extracted_filing(repo, company)
    await service(repo, data_dir, FakeLLMClient(answers, model=LITE)).run()  # lite wrote it
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None
    llm = FakeLLMClient(answers, model=PRIMARY, fallback_models=[FLASH, LITE])

    plans = await service(repo, data_dir, llm, budget=budget, now=clock).plan(
        [], upgrades=[summarized]
    )

    assert [(p.filing_id, p.model, p.upgrade) for p in plans] == [(filing.id, FLASH, True)]
    assert llm.requests == []


async def test_upgrade_without_primary_budget_waits_for_the_reset_without_a_request(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    clock = Clock(datetime(2026, 11, 26, 13, 30, tzinfo=UTC))
    budget = CallBudget(repo, daily_limit=20, reserve=2, now=clock)
    for _ in range(19):
        await budget.record(PRIMARY, ok=True)  # 1 left, less than the reserve + 2 calls
    filing = await extracted_filing(repo, company)
    await service(repo, data_dir, FakeLLMClient(answers)).run()  # summarised (by another model)
    summarized = await repo.get_filing(filing.id)
    assert summarized is not None
    sdk = ModelsByName({PRIMARY: gemini_answers})
    llm = gemini_client(sdk, clock=clock, budget=budget)

    report = SummarizeReport()
    await service(repo, data_dir, llm, budget=budget, now=clock).upgrade(summarized, report)

    assert sdk.calls == [] and report.summarized == []
    assert report.postponed == {filing.id: datetime(2026, 11, 27, 8, 0, tzinfo=UTC)}
    upgrade = await repo.get_summary_upgrade(filing.id)
    assert upgrade is not None and upgrade.due_at == datetime(2026, 11, 27, 8, 0, tzinfo=UTC)
    assert "daily LLM budget exhausted" in upgrade.reason
