"""A seeded app for the API / WebSocket tests.

TestClient runs the app (and its lifespan) in its own event loop, so the database and the
pipeline are created inside the lifespan, through `pipeline_factory`, on a temp-file SQLite DB.
No real network and no LLM: fake exchange clients, NoKeyLLMClient, watcher disabled.

The seed (two companies):
  Infosys  #nse  SUMMARIZED by the lite fallback, one flagged item, upgrade queued (future)
           #bse  DUPLICATE of #nse (BSE copy of the same call)
           #new  EXTRACTED, postponed: daily LLM budget exhausted
  TCS      #tcs  SUMMARIZED by the primary
           #skip SKIPPED (an investor presentation)
  Maruti   #letter  SKIPPED: a cover letter, "transcript only on company website"
           #copy    DUPLICATE of #letter (its NSE copy): no summary for Maruti
"""

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI

from concalliq.config import Settings
from concalliq.extract import ExtractService
from concalliq.ingest.service import IngestService
from concalliq.models import (
    Classification,
    Company,
    ConcallSummary,
    Document,
    Exchange,
    Filing,
    FilingStatus,
    utcnow,
)
from concalliq.net.download import Downloader
from concalliq.pipeline import Pipeline, build_pipeline
from concalliq.serve import create_app
from concalliq.storage import Repository, create_engine, init_db, make_sessionmaker
from concalliq.summarize.budget import CallBudget
from concalliq.summarize.llm import NoKeyLLMClient, ResponseCache
from concalliq.summarize.service import BUDGET_NOTE, SummarizeService
from tests.factories import IST, FakeExchangeClient, make_company, make_discovered_filing
from tests.factories import make_summary as base_summary
from tests.summarize.gemini_stub import LITE, PRIMARY
from tests.summarize.sample_call import call_transcript

TCS = {
    "name": "Tata Consultancy Services Ltd",
    "nse_symbol": "TCS",
    "bse_scrip_code": "532540",
    "isin": "INE467B01029",
    "sector": "IT Services",
}


MARUTI = {
    "name": "Maruti Suzuki India Ltd",
    "nse_symbol": "MARUTI",
    "bse_scrip_code": "532500",
    "isin": "INE585B01010",
    "sector": "Automobiles",
}
WEBSITE_ONLY = "transcript only on company website: https://www.marutisuzuki.com/corporate"


@dataclass
class Seed:
    infy: Company | None = None
    tcs: Company | None = None
    maruti: Company | None = None
    ids: dict[str, int] = field(default_factory=dict)  # nse / bse / new / tcs / skip


def settings_for(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "data_dir": tmp_path / "data",
        "database_url": f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}",
        "watcher_enabled": False,
        "frontend_dist_dir": tmp_path / "no-frontend",
        "gemini_model": PRIMARY,
        "gemini_fallback_models": LITE,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def seeded_app(settings: Settings, seed: Seed) -> FastAPI:
    @asynccontextmanager
    async def factory(app_settings: Settings) -> AsyncIterator[Pipeline]:
        app_settings.ensure_dirs()
        engine = create_engine(app_settings.database_url)
        await init_db(engine)
        repo = Repository(make_sessionmaker(engine))
        try:
            await _seed(repo, seed)
            companies = [seed.infy, seed.tcs, seed.maruti]
            yield _pipeline(app_settings, repo, companies)  # type: ignore[arg-type]
        finally:
            await engine.dispose()

    return create_app(settings, pipeline_factory=factory)


def _pipeline(settings: Settings, repo: Repository, companies: list[Company]) -> Pipeline:
    budget = CallBudget(repo, daily_limit=20, reserve=2)
    summarize = SummarizeService(
        repo,
        NoKeyLLMClient(PRIMARY, [LITE]),  # any summary attempt just waits: never a real call
        ResponseCache(settings.llm_cache_dir, prompt_version="test", enabled=False),
        data_dir=settings.data_dir,
        summaries_dir=settings.summaries_dir,
        max_attempts=3,
        budget=budget,
    )
    ingest = IngestService(
        repo,
        [FakeExchangeClient(Exchange.NSE), FakeExchangeClient(Exchange.BSE)],
        Downloader(settings.raw_dir),
        data_dir=settings.data_dir,
        max_attempts=3,
        dedup_window_days=2,
    )
    extract = ExtractService(
        repo, data_dir=settings.data_dir, text_dir=settings.text_dir, max_attempts=3
    )
    return build_pipeline(
        settings, repo, companies, ingest=ingest, extract=extract, summarize=summarize
    )


async def _seed(repo: Repository, seed: Seed) -> None:
    seed.infy = await repo.upsert_company(make_company())
    seed.tcs = await repo.upsert_company(make_company(**TCS))
    assert seed.infy.id is not None and seed.tcs.id is not None

    nse = await _filing(repo, seed.infy.id, "nse", Exchange.NSE, datetime(2026, 10, 28, 17, 38))
    await _summarised(repo, nse, seed.infy, models_used=[LITE], quarter="Q2 FY27", flagged=True)
    await repo.schedule_summary_upgrade(
        nse.id,
        due_at=utcnow() + timedelta(hours=10),
        reason=f"written by {LITE} ({PRIMARY}: 429 daily quota spent)",
    )
    bse = await _filing(repo, seed.infy.id, "bse", Exchange.BSE, datetime(2026, 10, 28, 17, 41))
    await repo.mark_duplicate(bse.id, canonical_id=nse.id, reason="same call on BSE")
    new = await _filing(repo, seed.infy.id, "new", Exchange.NSE, datetime(2026, 11, 20, 18, 0))
    await _extracted(repo, new)
    await repo.set_status_reason(new.id, f"{BUDGET_NOTE}, resumes after 13:30 IST on 27 Nov 2026")

    tcs = await _filing(repo, seed.tcs.id, "tcs", Exchange.NSE, datetime(2026, 10, 9, 19, 0))
    await _summarised(repo, tcs, seed.tcs, models_used=[PRIMARY], quarter="Q2 FY27")
    skip = await repo.add_filing(
        make_discovered_filing(
            seed.tcs.id,
            exchange_announcement_id="skip",
            subject="Investor Presentation",
            classification=Classification.NOT_RELEVANT,
            classification_reason="an investor/analyst presentation, not a transcript",
            announced_at=datetime(2026, 10, 1, 10, 0, tzinfo=IST),
        )
    )
    assert skip is not None
    seed.maruti = await repo.upsert_company(make_company(**MARUTI))
    assert seed.maruti.id is not None
    letter = await _filing(repo, seed.maruti.id, "letter", Exchange.BSE, datetime(2026, 10, 31, 9))
    await repo.transition(letter.id, FilingStatus.SKIPPED, reason=WEBSITE_ONLY)
    copy = await _filing(repo, seed.maruti.id, "copy", Exchange.NSE, datetime(2026, 10, 31, 10))
    await repo.mark_duplicate(copy.id, canonical_id=letter.id, reason="identical PDF bytes")

    for _ in range(5):  # some of today's primary budget is used
        await CallBudget(repo).record(PRIMARY, ok=True)
    seed.ids = {
        "nse": nse.id,
        "bse": bse.id,
        "new": new.id,
        "tcs": tcs.id,
        "skip": skip.id,
        "letter": letter.id,
        "copy": copy.id,
    }


async def _filing(
    repo: Repository, company_id: int, tag: str, exchange: Exchange, when: datetime
) -> Filing:
    filing = await repo.add_filing(
        make_discovered_filing(
            company_id,
            exchange=exchange,
            exchange_announcement_id=tag,
            announced_at=when.replace(tzinfo=IST),
            attachment_url=f"https://example.invalid/{tag}.pdf",
        )
    )
    assert filing is not None
    return filing


async def _extracted(repo: Repository, filing: Filing) -> Filing:
    await repo.transition(filing.id, FilingStatus.DOWNLOADED)
    await repo.save_document(
        Document(
            filing_id=filing.id,
            path=f"raw/{filing.exchange_announcement_id}.pdf",
            sha256=hashlib.sha256(filing.exchange_announcement_id.encode()).hexdigest(),
            size_bytes=1,
        )
    )
    await repo.save_transcript(call_transcript(filing.id))
    return await repo.transition(filing.id, FilingStatus.EXTRACTED)


async def _summarised(
    repo: Repository,
    filing: Filing,
    company: Company,
    *,
    models_used: list[str],
    quarter: str,
    flagged: bool = False,
) -> None:
    await _extracted(repo, filing)
    summary = summary_for(filing.id, company, models_used=models_used, quarter=quarter)
    if flagged:
        risk = summary.risks[0].model_copy(update={"flags": ["term(s) NIM not in its evidence"]})
        summary = summary.model_copy(update={"risks": [risk]})
    await repo.save_summary(summary, f"# {company.name} — {quarter}\n")
    await repo.transition(filing.id, FilingStatus.SUMMARIZED)


def summary_for(
    filing_id: int, company: Company, *, models_used: list[str], quarter: str
) -> ConcallSummary:
    summary = base_summary(
        filing_id, company=company.name, nse_symbol=company.nse_symbol, quarter=quarter
    )
    meta = summary.meta.model_copy(update={"model": PRIMARY, "models_used": models_used})
    return summary.model_copy(update={"meta": meta})
