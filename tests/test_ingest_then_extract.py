"""Ingest and extract together: the dedup rules that span both stages."""

from datetime import date, datetime
from pathlib import Path

from concalliq.extract import ExtractService
from concalliq.ingest.downloader import Downloader
from concalliq.ingest.service import IngestService
from concalliq.models import Company, Exchange, FilingStatus
from concalliq.storage import Repository
from tests.extract.pdfs import transcript_pdf
from tests.factories import IST, FakeExchangeClient, make_raw_announcement

URL_V1 = "https://nsearchives.nseindia.in/corporate/ACME_transcript.pdf"
URL_V2 = "https://nsearchives.nseindia.in/corporate/ACME_transcript_revised.pdf"


async def test_corrected_reupload_within_two_days_on_same_exchange(
    repo: Repository, company: Company, data_dir: Path, tmp_path: Path
) -> None:
    """Day 1: NSE transcript. Day 2: NSE re-upload with corrections (different bytes).

    Ingest must download BOTH (same exchange: no metadata dedup); extract then sees the same
    quarter on the same exchange and lets the newer upload supersede the older one.
    """
    assert company.id is not None
    v1 = transcript_pdf(tmp_path / "v1.pdf", tag="original upload").read_bytes()
    v2 = transcript_pdf(tmp_path / "v2.pdf", tag="corrected upload").read_bytes()
    nse = FakeExchangeClient(
        Exchange.NSE,
        [
            make_raw_announcement(
                company.id,
                exchange_announcement_id="v1",
                subject="Transcript",
                announced_at=datetime(2026, 10, 21, 18, 0, tzinfo=IST),
                attachment_url=URL_V1,
            ),
            make_raw_announcement(
                company.id,
                exchange_announcement_id="v2",
                subject="Transcript (revised)",
                announced_at=datetime(2026, 10, 22, 11, 0, tzinfo=IST),
                attachment_url=URL_V2,
            ),
        ],
        {URL_V1: v1, URL_V2: v2},
    )
    ingest = IngestService(
        repo,
        [nse],
        Downloader(data_dir / "raw"),
        data_dir=data_dir,
        max_attempts=3,
        dedup_window_days=2,
    )

    ingest_report = await ingest.run(date(2026, 10, 1), date(2026, 10, 31), [company])

    assert nse.fetched_urls == [URL_V1, URL_V2]  # both downloaded
    assert ingest_report.duplicates == []
    original, revised = sorted(ingest_report.downloaded, key=lambda f: f.announced_at)

    extract = ExtractService(repo, data_dir=data_dir, text_dir=data_dir / "text", max_attempts=3)
    extract_report = await extract.run()

    [superseded] = extract_report.superseded
    assert (superseded.id, superseded.canonical_id) == (original.id, revised.id)
    reloaded = await repo.get_filing(revised.id)
    assert reloaded is not None and reloaded.status is FilingStatus.EXTRACTED
    sources = await repo.get_sources(revised.id)
    assert [s.attachment_url for s in sources] == [URL_V2, URL_V1]  # old URL kept as alternate
    assert "corrected upload" in (data_dir / "text" / "INFY" / "FY27-Q2.txt").read_text()
