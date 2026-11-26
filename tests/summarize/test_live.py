"""Real Gemini call on a short real transcript. Needs GEMINI_API_KEY; run with `pytest -m live`."""

import os
from pathlib import Path

import pytest

from concalliq.extract import extract_pdf
from concalliq.models import Company, Exchange, FilingStatus
from concalliq.storage import Repository
from concalliq.summarize.llm import GeminiClient, ResponseCache
from concalliq.summarize.service import SummarizeService
from tests.factories import make_filing

FIXTURE = Path(__file__).parents[1] / "fixtures" / "transcripts" / "hdfcbank_q2fy27_trimmed.pdf"

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("GEMINI_API_KEY"), reason="GEMINI_API_KEY not set"),
]


async def test_real_summary_of_a_trimmed_hdfc_transcript(repo: Repository, tmp_path: Path) -> None:
    transcript = extract_pdf(FIXTURE, filing_id=1, company_name="HDFC Bank Ltd")
    company = Company(
        id=1,
        name="HDFC Bank Ltd",
        nse_symbol="HDFCBANK",
        bse_scrip_code="500180",
        isin="INE040A01018",
        sector="Banking",
    )
    filing = make_filing(id=1, status=FilingStatus.EXTRACTED, exchange=Exchange.NSE)
    llm = GeminiClient(
        api_key=os.environ["GEMINI_API_KEY"],
        model=os.environ.get("GEMINI_MODEL", "gemini-3.8-flash"),
        requests_per_minute=5,
        max_attempts=3,
        timeout_seconds=180,
    )
    summarizer = SummarizeService(
        repo,
        llm,
        ResponseCache(tmp_path, prompt_version="live", enabled=False),
        data_dir=tmp_path,
        summaries_dir=tmp_path,
        max_attempts=1,
    )

    summary = await summarizer.build_summary(filing, company, transcript)

    assert summary.meta.llm_calls >= 2
    assert summary.meta.verification.kept > 0
    assert summary.key_metrics or summary.management_commentary
