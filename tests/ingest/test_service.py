"""Ingest service tests: fake exchange clients, real downloader + in-memory DB + temp data dir."""

from datetime import date, datetime
from pathlib import Path

import pytest

from concalliq.ingest.downloader import Downloader
from concalliq.ingest.errors import FetchError
from concalliq.ingest.service import IngestService
from concalliq.models import Company, Exchange, FilingStatus, RawAnnouncement
from concalliq.storage import Repository
from tests.factories import IST, FakeExchangeClient, make_raw_announcement, pdf_bytes

START, END = date(2026, 9, 1), date(2026, 11, 26)
NSE_URL = "https://nsearchives.nseindia.in/corporate/INFY_transcript.pdf"
BSE_URL = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/guid.pdf"


def nse_transcript(company: Company, **overrides: object) -> RawAnnouncement:
    assert company.id is not None
    fields: dict[str, object] = {
        "exchange": Exchange.NSE,
        "exchange_code": "INFY",
        "exchange_announcement_id": "106000001",
        "subject": "Earnings Call Transcript",
        "announced_at": datetime(2026, 10, 28, 17, 38, tzinfo=IST),
        "attachment_url": NSE_URL,
    }
    fields.update(overrides)
    return make_raw_announcement(company.id, **fields)


def bse_transcript(company: Company, **overrides: object) -> RawAnnouncement:
    assert company.id is not None
    fields: dict[str, object] = {
        "exchange": Exchange.BSE,
        "exchange_code": "500209",
        "exchange_announcement_id": "7982fc61-guid",
        "subject": "Announcement under Regulation 30 (LODR)-Earnings Call Transcript",
        "subcategory": "Earnings Call Transcript",
        "announced_at": datetime(2026, 10, 28, 17, 41, tzinfo=IST),
        "attachment_url": BSE_URL,
    }
    fields.update(overrides)
    return make_raw_announcement(company.id, **fields)


def make_service(
    repo: Repository, data_dir: Path, *clients: FakeExchangeClient, max_attempts: int = 3
) -> IngestService:
    return IngestService(
        repo,
        list(clients),
        Downloader(data_dir / "raw"),
        data_dir=data_dir,
        max_attempts=max_attempts,
        dedup_window_days=2,
    )


async def test_same_pdf_on_both_exchanges_gives_one_canonical_with_two_sources(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    # 5 days apart, so only the hash (not the metadata window) can tell they are the same.
    nse = FakeExchangeClient(Exchange.NSE, [nse_transcript(company)], {NSE_URL: pdf_bytes("same")})
    bse = FakeExchangeClient(
        Exchange.BSE,
        [bse_transcript(company, announced_at=datetime(2026, 11, 2, 10, 0, tzinfo=IST))],
        {BSE_URL: pdf_bytes("same")},
    )

    report = await make_service(repo, data_dir, nse, bse).run(START, END, [company])

    assert len(report.downloaded) == 1 and len(report.duplicates) == 1
    [canonical] = report.downloaded
    [duplicate] = report.duplicates
    assert canonical.exchange is Exchange.NSE  # earliest announcement wins
    assert duplicate.status is FilingStatus.DUPLICATE
    assert duplicate.duplicate_of_id == canonical.id
    assert duplicate.duplicate_reason is not None and "identical PDF" in duplicate.duplicate_reason

    sources = await repo.get_sources(canonical.id)
    assert [(s.exchange, s.attachment_url, s.is_canonical) for s in sources] == [
        (Exchange.NSE, NSE_URL, True),
        (Exchange.BSE, BSE_URL, False),
    ]
    # One stored document, and the duplicate's bytes were not kept on disk.
    stored_pdfs = list((data_dir / "raw").rglob("*.pdf"))
    assert [p.parent.parent.name for p in stored_pdfs] == ["NSE"]


async def test_different_bytes_same_call_is_caught_by_metadata_without_downloading(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    nse = FakeExchangeClient(Exchange.NSE, [nse_transcript(company)], {NSE_URL: pdf_bytes("nse")})
    bse = FakeExchangeClient(
        Exchange.BSE,
        [bse_transcript(company, announced_at=datetime(2026, 10, 29, 9, 0, tzinfo=IST))],
        {BSE_URL: pdf_bytes("bse-rescanned")},
    )

    report = await make_service(repo, data_dir, nse, bse).run(START, END, [company])

    [duplicate] = report.duplicates
    assert duplicate.exchange is Exchange.BSE
    assert duplicate.duplicate_reason is not None
    assert "1 day(s) apart (IST)" in duplicate.duplicate_reason
    assert bse.fetched_urls == []  # never downloaded: kinder to the exchange
    assert [s.exchange for s in await repo.get_sources(duplicate.id)] == [
        Exchange.NSE,
        Exchange.BSE,
    ]


async def test_metadata_window_uses_ist_dates(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    """00:30 IST 1 Oct vs 10:00 IST 3 Oct: 2 IST days apart (match), 3 UTC days apart."""
    nse = FakeExchangeClient(
        Exchange.NSE,
        [nse_transcript(company, announced_at=datetime(2026, 10, 1, 0, 30, tzinfo=IST))],
        {NSE_URL: pdf_bytes("nse")},
    )
    bse = FakeExchangeClient(
        Exchange.BSE,
        [bse_transcript(company, announced_at=datetime(2026, 10, 3, 10, 0, tzinfo=IST))],
        {BSE_URL: pdf_bytes("bse")},
    )

    report = await make_service(repo, data_dir, nse, bse).run(START, END, [company])

    assert len(report.duplicates) == 1


async def test_two_different_calls_are_both_kept(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    q1 = nse_transcript(
        company,
        exchange_announcement_id="q1",
        announced_at=datetime(2026, 7, 20, tzinfo=IST),
        attachment_url=NSE_URL + "?q1",
    )
    q2 = nse_transcript(company, exchange_announcement_id="q2")
    nse = FakeExchangeClient(
        Exchange.NSE, [q1, q2], {NSE_URL + "?q1": pdf_bytes("q1"), NSE_URL: pdf_bytes("q2")}
    )

    report = await make_service(repo, data_dir, nse).run(START, END, [company])

    assert len(report.downloaded) == 2 and report.duplicates == []


async def test_rerunning_is_idempotent(repo: Repository, company: Company, data_dir: Path) -> None:
    nse = FakeExchangeClient(Exchange.NSE, [nse_transcript(company)], {NSE_URL: pdf_bytes("same")})
    bse = FakeExchangeClient(Exchange.BSE, [bse_transcript(company)], {BSE_URL: pdf_bytes("same")})
    service = make_service(repo, data_dir, nse, bse)

    await service.run(START, END, [company])
    second = await service.run(START, END, [company])

    assert second.new_filings == [] and second.already_known == 2
    assert second.downloaded == [] and second.duplicates == []
    assert await repo.count_filings() == 2
    assert nse.fetched_urls == [NSE_URL]  # downloaded exactly once


async def test_non_transcripts_are_stored_with_reason_but_not_downloaded(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    assert company.id is not None
    intimation = make_raw_announcement(
        company.id, exchange_announcement_id="i", subject="Schedule of meet"
    )
    recording = make_raw_announcement(
        company.id, exchange_announcement_id="r", subject="Link of Recording"
    )
    nse = FakeExchangeClient(Exchange.NSE, [intimation, recording])

    report = await make_service(repo, data_dir, nse).run(START, END, [company])

    statuses = {f.subject: (f.status, f.classification_reason) for f in report.new_filings}
    assert statuses["Schedule of meet"][0] is FilingStatus.SKIPPED
    assert "upcoming" in statuses["Schedule of meet"][1]
    assert statuses["Link of Recording"][0] is FilingStatus.AUDIO_ONLY
    assert nse.fetched_urls == []


async def test_download_failure_is_retried_on_next_run_then_fails_for_good(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    nse = FakeExchangeClient(
        Exchange.NSE, [nse_transcript(company)], {NSE_URL: FetchError("HTTP 503 from nsearchives")}
    )
    service = make_service(repo, data_dir, nse, max_attempts=2)

    first = await service.run(START, END, [company])
    [filing] = first.new_filings
    after_first = await repo.get_filing(filing.id)
    assert after_first is not None
    assert (after_first.status, after_first.attempts) == (FilingStatus.DISCOVERED, 1)
    assert "HTTP 503" in (after_first.last_error or "")

    await service.run(START, END, [company])  # retried automatically
    after_second = await repo.get_filing(filing.id)
    assert after_second is not None and after_second.status is FilingStatus.FAILED


async def test_transient_failure_then_success(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    nse = FakeExchangeClient(
        Exchange.NSE, [nse_transcript(company)], {NSE_URL: FetchError("timeout")}
    )
    service = make_service(repo, data_dir, nse)
    await service.run(START, END, [company])

    nse.attachments[NSE_URL] = pdf_bytes("ok")
    report = await service.run(START, END, [company])

    [downloaded] = report.downloaded
    assert (downloaded.status, downloaded.attempts, downloaded.last_error) == (
        FilingStatus.DOWNLOADED,
        0,
        None,
    )
    document = await repo.get_document(downloaded.id)
    assert document is not None and document.path.startswith("raw/NSE/INFY/")


async def test_html_error_page_counts_as_a_failed_attempt(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    nse = FakeExchangeClient(
        Exchange.NSE,
        [nse_transcript(company)],
        {NSE_URL: b"<html><body>Access Denied</body></html>"},
    )
    report = await make_service(repo, data_dir, nse).run(START, END, [company])

    assert report.downloaded == []
    [failure] = report.failures
    assert "HTML page" in failure


async def test_one_exchange_down_does_not_stop_the_other(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    nse = FakeExchangeClient(Exchange.NSE, fetch_error=FetchError("NSE: HTTP 403"))
    bse = FakeExchangeClient(Exchange.BSE, [bse_transcript(company)], {BSE_URL: pdf_bytes("b")})

    report = await make_service(repo, data_dir, nse, bse).run(START, END, [company])

    assert len(report.downloaded) == 1 and report.downloaded[0].exchange is Exchange.BSE
    assert any("NSE: HTTP 403" in f for f in report.failures)


async def test_if_first_copy_keeps_failing_the_second_becomes_canonical(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    nse = FakeExchangeClient(Exchange.NSE, [nse_transcript(company)], {NSE_URL: FetchError("down")})
    bse = FakeExchangeClient(Exchange.BSE, [bse_transcript(company)], {BSE_URL: pdf_bytes("b")})
    service = make_service(repo, data_dir, nse, bse)

    first = await service.run(START, END, [company])
    [bse_filing] = first.downloaded
    assert bse_filing.exchange is Exchange.BSE  # NSE failed, so BSE wasn't parked as its duplicate

    second = await service.run(START, END, [company])  # NSE retried: now matches BSE by metadata
    [nse_duplicate] = second.duplicates
    assert nse_duplicate.exchange is Exchange.NSE
    assert nse_duplicate.duplicate_of_id == bse_filing.id
    assert nse.fetched_urls == [NSE_URL]  # not downloaded again once known to be a copy


async def test_transcript_without_attachment_is_recorded_as_failure(
    repo: Repository, company: Company, data_dir: Path
) -> None:
    nse = FakeExchangeClient(Exchange.NSE, [nse_transcript(company, attachment_url=None)])
    report = await make_service(repo, data_dir, nse).run(START, END, [company])
    assert any("no attachment URL" in f for f in report.failures)


@pytest.mark.parametrize("cached", [True, False])
async def test_existing_file_on_disk_is_reused(
    repo: Repository, company: Company, data_dir: Path, cached: bool
) -> None:
    nse = FakeExchangeClient(Exchange.NSE, [nse_transcript(company)], {NSE_URL: pdf_bytes("net")})
    if cached:
        path = data_dir / "raw" / "NSE" / "INFY" / "106000001.pdf"
        path.parent.mkdir(parents=True)
        path.write_bytes(pdf_bytes("disk"))

    report = await make_service(repo, data_dir, nse).run(START, END, [company])

    assert len(report.downloaded) == 1
    assert nse.fetched_urls == ([] if cached else [NSE_URL])
