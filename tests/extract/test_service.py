"""Extract stage with a real (in-memory) DB, real synthetic PDFs and a temp data dir."""

from datetime import datetime
from pathlib import Path

import pytest

from concalliq.extract import ExtractService
from concalliq.models import Company, Document, Exchange, Filing, FilingStatus
from concalliq.storage import Repository
from tests.extract.pdfs import image_only_pdf, transcript_pdf
from tests.factories import IST, make_discovered_filing

FIXTURES = Path(__file__).parents[1] / "fixtures" / "transcripts"


async def downloaded(
    repo: Repository,
    company: Company,
    data_dir: Path,
    pdf: Path,
    *,
    announcement_id: str,
    exchange: Exchange = Exchange.NSE,
    announced: datetime = datetime(2026, 10, 21, 18, 0, tzinfo=IST),
) -> Filing:
    """Store a filing at DOWNLOADED with its PDF under data_dir (what ingest leaves behind)."""
    assert company.id is not None
    filing = await repo.add_filing(
        make_discovered_filing(
            company.id,
            exchange=exchange,
            exchange_announcement_id=announcement_id,
            announced_at=announced,
        )
    )
    assert filing is not None
    import hashlib

    relative = f"raw/{exchange}/ACME/{announcement_id}.pdf"
    target = data_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(pdf.read_bytes())
    await repo.save_document(
        Document(
            filing_id=filing.id,
            path=relative,
            sha256=hashlib.sha256(target.read_bytes()).hexdigest(),
            size_bytes=target.stat().st_size,
        )
    )
    return await repo.transition(filing.id, FilingStatus.DOWNLOADED)


@pytest.fixture
def service(repo: Repository, data_dir: Path) -> ExtractService:
    return ExtractService(repo, data_dir=data_dir, text_dir=data_dir / "text", max_attempts=2)


async def status(repo: Repository, filing: Filing) -> FilingStatus:
    reloaded = await repo.get_filing(filing.id)
    assert reloaded is not None
    return reloaded.status


async def test_transcript_is_extracted_saved_and_written_to_text_dir(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    filing = await downloaded(
        repo, company, data_dir, transcript_pdf(tmp_path / "a.pdf"), announcement_id="a"
    )

    report = await service.run()

    assert [f.id for f in report.extracted] == [filing.id]
    assert await status(repo, filing) is FilingStatus.EXTRACTED
    transcript = await repo.get_transcript(filing.id)
    assert transcript is not None and transcript.metadata.quarter_label == "Q2 FY27"
    assert len(transcript.turns) >= 5
    text_path = await repo.get_transcript_path(filing.id)
    assert text_path == "text/INFY/FY27-Q2.txt"  # company folder = NSE symbol
    written = (data_dir / text_path).read_text()
    assert (
        written.startswith("=== FRONT MATTER ===") and "Moderator: Ladies and gentlemen" in written
    )


async def test_same_quarter_other_exchange_becomes_duplicate(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    """Different bytes and 6 days apart (so ingest couldn't tell), but the same quarter."""
    nse = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "n.pdf", tag="NSE copy"),
        announcement_id="n",
    )
    bse = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "b.pdf", tag="BSE copy"),
        announcement_id="b",
        exchange=Exchange.BSE,
        announced=datetime(2026, 10, 27, 18, 0, tzinfo=IST),
    )

    report = await service.run()

    assert [f.id for f in report.extracted] == [nse.id]
    [duplicate] = report.duplicates
    assert (duplicate.id, duplicate.canonical_id) == (bse.id, nse.id)
    assert "same company and quarter (Q2 FY27)" in (duplicate.status_reason or "")
    assert [s.exchange for s in await repo.get_sources(nse.id)] == [Exchange.NSE, Exchange.BSE]


async def test_corrected_reupload_on_same_exchange_supersedes_the_older_one(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    old = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "v1.pdf", tag="first version"),
        announcement_id="v1",
    )
    new = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "v2.pdf", tag="corrected version"),
        announcement_id="v2",
        announced=datetime(2026, 10, 22, 11, 0, tzinfo=IST),  # next day
    )

    report = await service.run()

    assert {f.id for f in report.extracted} == {old.id, new.id}  # both got extracted...
    [superseded] = report.superseded
    assert (superseded.id, superseded.canonical_id) == (old.id, new.id)  # ...newer wins
    assert await status(repo, old) is FilingStatus.SUPERSEDED
    assert await status(repo, new) is FilingStatus.EXTRACTED
    sources = await repo.get_sources(new.id)
    assert [(s.filing_id, s.status) for s in sources] == [
        (new.id, FilingStatus.EXTRACTED),
        (old.id, FilingStatus.SUPERSEDED),  # older URL kept as an alternate source
    ]
    text = (data_dir / "text" / "INFY" / "FY27-Q2.txt").read_text()
    assert "corrected version" in text and "first version" not in text


async def test_older_upload_extracted_last_is_superseded_by_the_newer(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    new = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "v2.pdf", tag="v2"),
        announcement_id="v2",
        announced=datetime(2026, 10, 22, 11, 0, tzinfo=IST),
    )
    await service.run()  # only the newer one is there yet
    old = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "v1.pdf", tag="v1"),
        announcement_id="v1",
    )

    report = await service.run()

    [superseded] = report.superseded
    assert (superseded.id, superseded.canonical_id) == (old.id, new.id)
    assert report.extracted == []
    assert await status(repo, new) is FilingStatus.EXTRACTED


async def test_supersede_repoints_existing_duplicates(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    old = await downloaded(
        repo, company, data_dir, transcript_pdf(tmp_path / "v1.pdf", tag="v1"), announcement_id="v1"
    )
    bse = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "b.pdf", tag="bse"),
        announcement_id="b",
        exchange=Exchange.BSE,
        announced=datetime(2026, 10, 21, 18, 5, tzinfo=IST),
    )
    await service.run()  # bse becomes a DUPLICATE of old
    new = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "v2.pdf", tag="v2"),
        announcement_id="v2",
        announced=datetime(2026, 10, 23, 9, 0, tzinfo=IST),
    )

    await service.run()

    reloaded_bse = await repo.get_filing(bse.id)
    assert reloaded_bse is not None and reloaded_bse.canonical_id == new.id
    assert {s.filing_id for s in await repo.get_sources(new.id)} == {new.id, old.id, bse.id}


async def test_different_quarters_are_both_kept(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    q1 = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "q1.pdf", quarter="Q1 FY27", call_date="July 20, 2026"),
        announcement_id="q1",
        announced=datetime(2026, 7, 22, 18, 0, tzinfo=IST),
    )
    q2 = await downloaded(
        repo, company, data_dir, transcript_pdf(tmp_path / "q2.pdf"), announcement_id="q2"
    )

    report = await service.run()

    assert {f.id for f in report.extracted} == {q1.id, q2.id}
    assert report.duplicates == [] and report.superseded == []
    assert (data_dir / "text" / "INFY" / "FY27-Q1.txt").exists()
    assert (data_dir / "text" / "INFY" / "FY27-Q2.txt").exists()


async def test_cover_letter_is_skipped_with_reason(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService
) -> None:
    filing = await downloaded(
        repo, company, data_dir, FIXTURES / "lt_cover_letter.pdf", announcement_id="lt"
    )

    report = await service.run()

    [skipped] = report.skipped
    assert skipped.id == filing.id and skipped.status is FilingStatus.SKIPPED
    # The letter links to an investor page; with no fetcher configured we can't follow it.
    assert skipped.status_reason == (
        "transcript only on company website: "
        "https://investors.larsentoubro.com/Transcripts-Archives.aspx"
    )
    assert await repo.get_transcript(filing.id) is not None  # kept for inspection
    assert not (data_dir / "text").exists() or not any((data_dir / "text").rglob("*.txt"))


async def test_scanned_pdf_without_tesseract_fails_immediately_with_hint(
    repo: Repository,
    company: Company,
    data_dir: Path,
    service: ExtractService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("concalliq.extract.ocr.shutil.which", lambda _name: None)
    filing = await downloaded(
        repo, company, data_dir, image_only_pdf(tmp_path / "scan.pdf"), announcement_id="scan"
    )

    report = await service.run()

    failed = await repo.get_filing(filing.id)
    assert failed is not None and failed.status is FilingStatus.FAILED  # no pointless retries
    assert "brew install tesseract" in (failed.last_error or "")
    assert len(report.failures) == 1


async def test_corrupt_pdf_counts_an_attempt_then_fails(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.7\nnot really a pdf")
    filing = await downloaded(repo, company, data_dir, broken, announcement_id="x")

    await service.run()
    after_one = await repo.get_filing(filing.id)
    assert after_one is not None
    assert (after_one.status, after_one.attempts) == (FilingStatus.DOWNLOADED, 1)

    await service.run()  # max_attempts=2
    assert await status(repo, filing) is FilingStatus.FAILED


async def test_run_can_be_limited_to_some_filings(
    repo: Repository, company: Company, data_dir: Path, service: ExtractService, tmp_path: Path
) -> None:
    a = await downloaded(
        repo, company, data_dir, transcript_pdf(tmp_path / "a.pdf"), announcement_id="a"
    )
    b = await downloaded(
        repo,
        company,
        data_dir,
        transcript_pdf(tmp_path / "b.pdf", quarter="Q1 FY27", call_date="July 20, 2026"),
        announcement_id="b",
        announced=datetime(2026, 7, 22, 18, 0, tzinfo=IST),
    )

    report = await service.run([a.id])

    assert [f.id for f in report.extracted] == [a.id]
    assert await status(repo, b) is FilingStatus.DOWNLOADED
