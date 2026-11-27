"""scripts/make_samples.py: samples/ from the database, full Flash models only."""

import hashlib
from pathlib import Path

import pytest

from concalliq.config import Settings
from concalliq.models import Company, Document, FilingStatus
from concalliq.storage import Repository
from scripts.make_samples import NotFullFlashError, make_samples
from tests.factories import make_company, make_discovered_filing, make_summary
from tests.summarize.sample_call import call_transcript


async def summarised(repo: Repository, settings: Settings, company: Company, model: str) -> int:
    """A SUMMARIZED filing with its PDF and cleaned text on disk, summarised by `model`."""
    assert company.id is not None
    filing = await repo.add_filing(make_discovered_filing(company.id))
    assert filing is not None
    await repo.transition(filing.id, FilingStatus.DOWNLOADED)
    pdf = settings.data_dir / "raw" / "NSE" / "INFY" / "1.pdf"
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(b"%PDF-1.7 transcript")
    await repo.save_document(
        Document(
            filing_id=filing.id,
            path="raw/NSE/INFY/1.pdf",
            sha256=hashlib.sha256(b"1").hexdigest(),
            size_bytes=19,
        )
    )
    text = settings.data_dir / "text" / "INFY" / "FY27-Q2.txt"
    text.parent.mkdir(parents=True)
    text.write_text("the cleaned transcript", encoding="utf-8")
    await repo.save_transcript(call_transcript(filing.id), text_path="text/INFY/FY27-Q2.txt")
    await repo.transition(filing.id, FilingStatus.EXTRACTED)
    summary = make_summary(filing.id)
    meta = summary.meta.model_copy(update={"models_used": [model]})
    await repo.save_summary(summary.model_copy(update={"meta": meta}), "# the markdown\n")
    await repo.transition(filing.id, FilingStatus.SUMMARIZED)
    return filing.id


async def test_copies_full_flash_summaries_and_lists_companies_without_one(
    repo: Repository, settings: Settings, company: Company, tmp_path: Path
) -> None:
    await summarised(repo, settings, company, "gemini-3.6-flash")
    maruti = await repo.upsert_company(
        make_company(
            name="Maruti Suzuki India Ltd",
            nse_symbol="MARUTI",
            bse_scrip_code="532500",
            isin="INE585B01010",
        )
    )
    assert maruti.id is not None
    letter = await repo.add_filing(
        make_discovered_filing(maruti.id, exchange_announcement_id="M-1")
    )
    assert letter is not None
    await repo.transition(letter.id, FilingStatus.DOWNLOADED)
    await repo.transition(
        letter.id, FilingStatus.SKIPPED, reason="transcript only on company website: https://x"
    )
    out = tmp_path / "samples"

    assert await make_samples(repo, settings, out) == ["INFY"]

    names = sorted(path.name for path in (out / "INFY").iterdir())
    assert names == ["summary.json", "summary.md", "transcript.pdf", "transcript.txt"]
    assert (out / "INFY" / "summary.md").read_text(encoding="utf-8") == "# the markdown\n"
    readme = (out / "README.md").read_text(encoding="utf-8")
    assert "| gemini-3.6-flash |" in readme and "[pdf](INFY/transcript.pdf)" in readme
    assert "Maruti Suzuki India Ltd: skipped, transcript only on company website" in readme


async def test_a_lite_summary_stops_it_before_anything_is_written(
    repo: Repository, settings: Settings, company: Company, tmp_path: Path
) -> None:
    await summarised(repo, settings, company, "gemini-3.5-flash-lite")
    out = tmp_path / "samples"

    with pytest.raises(NotFullFlashError) as error:
        await make_samples(repo, settings, out)

    assert error.value.offenders == ["Infosys Ltd Q2 FY27: gemini-3.5-flash-lite"]
    assert not out.exists()
