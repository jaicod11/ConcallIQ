"""Building blocks for pipeline tests: mocked exchanges (respx), a pipeline wired to them, and
LLM answers grounded in the synthetic transcript PDF (tests/extract/pdfs.py)."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import respx

from concalliq.config import Settings
from concalliq.extract import ExtractService
from concalliq.ingest.bse import BseClient
from concalliq.ingest.nse import NseClient
from concalliq.ingest.service import IngestService
from concalliq.models import Company
from concalliq.net.download import Downloader
from concalliq.pipeline import Pipeline, build_pipeline
from concalliq.pipeline.events import Event, EventType, Subscription
from concalliq.storage import Repository
from concalliq.summarize.llm import LLMClient, LLMRequest, ResponseCache
from concalliq.summarize.service import SummarizeService
from tests.extract.pdfs import transcript_pdf
from tests.factories import make_http
from tests.summarize.gemini_stub import Clock

TODAY = date(2026, 10, 30)  # the records below are from 28-29 Oct 2026
NSE_PDF = "https://nsearchives.nseindia.in/corporate/INFY_28102026_transcript.pdf"
BSE_PDF = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/7982fc61.pdf"

# What Ravi Kumar says in transcript_pdf(); the fake LLM quotes it.
QUOTE = "Revenue for the quarter grew 8% year-on-year, driven by strong demand in our core markets"


def nse_record(seq_id: str, subject: str, *, when: str, url: str | None = NSE_PDF) -> dict:
    """An NSE announcement with the fields of a real one (tests/fixtures/nse_*.json)."""
    return {
        "an_dt": when,  # IST, e.g. "28-Oct-2026 17:38:42"
        "seq_id": seq_id,
        "attchmntFile": url,
        "attchmntText": f"Infosys Limited has informed the Exchange regarding '{subject}'.",
        "desc": "Updates",
        "symbol": "INFY",
        "sm_isin": "INE009A01021",
        "sm_name": "Infosys Limited",
    }


def bse_record(news_id: str, *, when: str, attachment: str = "7982fc61.pdf") -> dict:
    """A BSE "Earnings Call Transcript" announcement, fields as in a real one."""
    return {
        "NEWSID": news_id,
        "SCRIP_CD": 500209,
        "NEWSSUB": "Announcement under Regulation 30 (LODR)-Earnings Call Transcript",
        "HEADLINE": "Enclosed",
        "CATEGORYNAME": "Company Update",
        "SUBCATNAME": "Earnings Call Transcript",
        "NEWS_DT": when,  # IST, e.g. "2026-10-28T17:41:16.47"
        "DT_TM": when,
        "ATTACHMENTNAME": attachment,
        "SLONGNAME": "Infosys Ltd",
    }


class FakeExchanges:
    """respx routes for NSE and BSE. Tests change `nse` / `bse` (or the error codes) between
    polls, like announcements appearing on the live sites."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.nse: list[dict] = []
        self.bse: list[dict] = []
        self.nse_status = 200
        self.bse_status = 200
        self._router = router
        router.get(host="www.nseindia.in", path="/api/corporate-announcements").mock(
            side_effect=lambda request: httpx.Response(self.nse_status, json=self.nse)
        )
        router.get(host="api.bseindia.com").mock(
            side_effect=lambda request: httpx.Response(
                self.bse_status, json={"Table": self.bse, "Table1": [{"ROWCNT": len(self.bse)}]}
            )
        )

    def pdf(self, url: str, content: bytes) -> respx.Route:
        return self._router.get(url).mock(return_value=httpx.Response(200, content=content))


def grounded_answer(request: LLMRequest) -> str:
    """Map/reduce answers whose quote really is in transcript_pdf(), so nothing is dropped."""
    metric = {
        "metric": "Revenue growth",
        "value": "8%",
        "period": "Q2 FY27",
        "context": "year-on-year",
        "evidence": [{"quote": QUOTE, "speaker": "Ravi Kumar"}],
    }
    if request.step == "map":
        return json.dumps({"key_metrics": [metric]})
    return json.dumps(
        {
            "key_metrics": [{**metric, "id": "km1"}],
            "tldr": [{"text": "Revenue grew 8% year-on-year.", "based_on": ["km1"]}],
            "tone": {"label": "positive", "score": 0.5, "rationale": "Revenue grew."},
        }
    )


def make_pipeline(
    settings: Settings,
    repo: Repository,
    company: Company,
    llm: LLMClient,
    *,
    clock: Clock,
    today: date = TODAY,
) -> Pipeline:
    """The real stages and pipeline, against respx-mocked exchanges and a test LLM."""
    ingest = IngestService(
        repo,
        [
            NseClient(make_http(), base_url=settings.nse_base_url),
            BseClient(
                make_http(),
                api_base_url=settings.bse_api_base_url,
                site_base_url=settings.bse_site_base_url,
            ),
        ],
        Downloader(settings.raw_dir),
        data_dir=settings.data_dir,
        max_attempts=settings.max_attempts,
        dedup_window_days=settings.dedup_window_days,
    )
    extract = ExtractService(
        repo, data_dir=settings.data_dir, text_dir=settings.text_dir, max_attempts=3
    )
    summarize = SummarizeService(
        repo,
        llm,
        ResponseCache(settings.llm_cache_dir, prompt_version="test"),
        data_dir=settings.data_dir,
        summaries_dir=settings.summaries_dir,
        max_attempts=settings.max_attempts,
        now=clock,
    )
    return build_pipeline(
        settings,
        repo,
        [company],
        ingest=ingest,
        extract=extract,
        summarize=summarize,
        now=clock,
        today=lambda: today,
    )


@asynccontextmanager
async def running(pipeline: Pipeline) -> AsyncIterator[Pipeline]:
    await pipeline.start()
    try:
        yield pipeline
    finally:
        await pipeline.stop()


async def cycle(pipeline: Pipeline) -> None:
    """One poll, then wait until the workers have done everything it queued."""
    await pipeline.run_cycle()
    await pipeline.worker.drain()


def of_type(events: Subscription | list[Event], kind: EventType) -> list[Any]:
    """Payloads of one event type, from a subscription's waiting events (or a list)."""
    items = events.pending() if isinstance(events, Subscription) else events
    return [event.payload for event in items if event.type is kind]


def transcript_bytes(tmp_path: Path, tag: str = "") -> bytes:
    return transcript_pdf(tmp_path / f"transcript{tag}.pdf", tag=tag).read_bytes()
