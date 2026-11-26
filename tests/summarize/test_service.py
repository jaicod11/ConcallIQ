"""Map-reduce orchestration with the fake LLM, a real in-memory DB and a temp data dir."""

import hashlib
import json
from pathlib import Path

import pytest

from concalliq.models import Company, Document, Exchange, Filing, FilingStatus
from concalliq.storage import Repository
from concalliq.summarize.llm import FakeLLMClient, LLMRequest, LLMUnavailableError, ResponseCache
from concalliq.summarize.service import SummarizeReport, SummarizeService
from tests.factories import make_discovered_filing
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


async def test_api_unavailable_counts_an_attempt_and_retries_later(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    filing = await extracted_filing(repo, company)

    def down(request: LLMRequest) -> str:
        raise LLMUnavailableError("map: Gemini call failed: 429 quota")

    await service(repo, data_dir, FakeLLMClient(down)).run()

    after = await repo.get_filing(filing.id)
    assert after is not None
    assert (after.status, after.attempts) == (FilingStatus.EXTRACTED, 1)  # will be retried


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
