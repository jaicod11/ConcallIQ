"""Cover letters that only point to the company website: finding and following the link."""

from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from concalliq.config import Settings
from concalliq.extract import ExtractService, open_extract_service
from concalliq.extract.links import find_links, transcript_candidates
from concalliq.models import Company, DocumentSource, Exchange, FilingStatus
from concalliq.net.errors import FetchError, NotAPdfError
from concalliq.storage import Repository
from tests.extract.pdfs import cover_letter_pdf, transcript_pdf
from tests.extract.test_service import downloaded
from tests.factories import IST

FIXTURES = Path(__file__).parents[1] / "fixtures" / "transcripts"
PDF_LINK = "https://investors.acme.example/media/Q2FY27-transcript.pdf"


# ---------------------------------------------------------------------- finding links


def test_real_lt_letter_links_to_its_transcript_archive() -> None:
    letter = FIXTURES / "lt_cover_letter.pdf"
    links = find_links(letter)
    urls = [link.url for link in links]
    assert "https://investors.larsentoubro.com/Transcripts-Archives.aspx" in urls
    assert "https://www.Larsentoubro.com" in urls  # letterhead, not a transcript link

    candidates = transcript_candidates(links, "L&T cover letter text")
    assert [c.url for c in candidates] == [
        "https://investors.larsentoubro.com/Transcripts-Archives.aspx"
    ]


def test_clickable_and_visible_urls_are_both_collected(tmp_path: Path) -> None:
    """Maruti's clickable link and its visible text point to different pages."""
    letter = cover_letter_pdf(
        tmp_path / "letter.pdf",
        link="https://www.acme.example/investors/company-reports",
        link_text="https://www.acme.example/investors/company-updates",
    )
    urls = [link.url for link in find_links(letter)]
    assert urls == [
        "https://www.acme.example/investors/company-reports",  # clickable first
        "https://www.acme.example/investors/company-updates",
    ]


def test_pdf_on_the_companys_own_domain_is_a_candidate_even_without_keywords() -> None:
    from concalliq.extract.links import Link

    links = [
        Link("https://www.acme.example/", "letterhead"),
        Link("https://cdn.acme.example/files/q2.pdf", "please see"),
        Link("https://other.example/files/q2.pdf", "please see"),  # someone else's domain
        Link("https://www.bseindia.com/x/transcript.pdf", "transcript"),  # exchange: skip
    ]
    candidates = transcript_candidates(links, "Email: ir@acme.example")
    assert [c.url for c in candidates] == ["https://cdn.acme.example/files/q2.pdf"]


# ---------------------------------------------------------------------- following links


def service_with(repo: Repository, data_dir: Path, fetch) -> ExtractService:  # noqa: ANN001
    return ExtractService(
        repo, data_dir=data_dir, text_dir=data_dir / "text", max_attempts=2, fetch_link=fetch
    )


async def test_linked_pdf_becomes_the_filings_document(
    repo: Repository, company: Company, data_dir: Path, tmp_path: Path
) -> None:
    transcript_bytes = transcript_pdf(tmp_path / "real.pdf").read_bytes()
    fetched: list[str] = []

    async def fetch(url: str) -> bytes:
        fetched.append(url)
        return transcript_bytes

    filing = await downloaded(
        repo,
        company,
        data_dir,
        cover_letter_pdf(tmp_path / "l.pdf", link=PDF_LINK),
        announcement_id="letter",
        exchange=Exchange.BSE,
    )

    report = await service_with(repo, data_dir, fetch).run()

    assert fetched == [PDF_LINK]
    assert [f.id for f in report.extracted] == [filing.id]
    document = await repo.get_document(filing.id)
    assert document is not None
    assert (document.source, document.source_url) == (DocumentSource.COMPANY_WEBSITE, PDF_LINK)
    assert document.path.endswith(".linked.pdf")
    reloaded = await repo.get_filing(filing.id)
    assert reloaded is not None  # the exchange filing's own URL is kept
    assert reloaded.attachment_url == filing.attachment_url
    transcript = await repo.get_transcript(filing.id)
    assert transcript is not None and len(transcript.turns) >= 5


@pytest.mark.parametrize(
    "error",
    [NotAPdfError("got an HTML page instead of a PDF"), FetchError("HTTP 404 for the link")],
)
async def test_html_page_or_unreachable_link_means_website_only(
    repo: Repository, company: Company, data_dir: Path, tmp_path: Path, error: Exception
) -> None:
    page = "https://www.acme.example/investors/transcripts.aspx"

    async def fetch(url: str) -> bytes:
        raise error

    filing = await downloaded(
        repo,
        company,
        data_dir,
        cover_letter_pdf(tmp_path / "l.pdf", link=page),
        announcement_id="letter",
    )

    report = await service_with(repo, data_dir, fetch).run()

    [skipped] = report.skipped
    assert skipped.id == filing.id
    assert (skipped.status_reason or "").startswith(f"transcript only on company website: {page} (")
    assert str(error) in (skipped.status_reason or "")


async def test_html_page_is_not_crawled(
    repo: Repository, company: Company, data_dir: Path, tmp_path: Path
) -> None:
    """The real fetcher + downloader: an HTML page is rejected; no link inside it is followed."""
    page = "https://www.acme.example/investors/transcripts.aspx"
    with respx.mock:
        route = respx.get(page).mock(
            return_value=httpx.Response(
                200, html='<html><a href="/files/q2-transcript.pdf">Q2</a></html>'
            )
        )
        pdf_route = respx.get("https://www.acme.example/files/q2-transcript.pdf")
        await downloaded(
            repo,
            company,
            data_dir,
            cover_letter_pdf(tmp_path / "l.pdf", link=page),
            announcement_id="letter",
        )
        settings = Settings(_env_file=None, data_dir=data_dir, website_requests_per_minute=6000)
        async with open_extract_service(settings, repo) as service:
            report = await service.run()

    assert route.call_count == 1 and pdf_route.call_count == 0
    reason = report.skipped[0].status_reason or ""
    assert reason.startswith(f"transcript only on company website: {page} (")
    assert "HTML page with no transcript PDF link(s) for Q2 FY27" in reason


async def test_skipped_cover_letter_promotes_the_other_exchange_copy(
    repo: Repository, company: Company, data_dir: Path, tmp_path: Path
) -> None:
    """BSE copy is a website-only cover letter; its NSE twin goes back into the queue."""
    bse = await downloaded(
        repo,
        company,
        data_dir,
        cover_letter_pdf(tmp_path / "l.pdf", link="https://www.acme.example/transcripts"),
        announcement_id="bse",
        exchange=Exchange.BSE,
    )
    assert company.id is not None
    from tests.factories import make_discovered_filing

    nse = await repo.add_filing(
        make_discovered_filing(
            company.id,
            exchange_announcement_id="nse",
            announced_at=datetime(2026, 10, 21, 18, 5, tzinfo=IST),
        )
    )
    assert nse is not None
    await repo.mark_duplicate(nse.id, canonical_id=bse.id, reason="same call")

    await service_with(repo, data_dir, None).run()

    promoted = await repo.get_filing(nse.id)
    assert promoted is not None
    assert (promoted.status, promoted.canonical_id) == (FilingStatus.DISCOVERED, None)
    assert "transcript only on company website" in (promoted.status_reason or "")


async def test_linked_pdf_already_held_by_another_filing_makes_this_a_duplicate(
    repo: Repository, company: Company, data_dir: Path, tmp_path: Path
) -> None:
    """NSE filed the real PDF; BSE's cover letter links to the very same file."""
    real = transcript_pdf(tmp_path / "real.pdf")
    nse = await downloaded(repo, company, data_dir, real, announcement_id="nse")

    async def fetch(url: str) -> bytes:
        return real.read_bytes()

    bse = await downloaded(
        repo,
        company,
        data_dir,
        cover_letter_pdf(tmp_path / "l.pdf", link=PDF_LINK),
        announcement_id="bse",
        exchange=Exchange.BSE,
    )

    report = await service_with(repo, data_dir, fetch).run()

    duplicate = next(f for f in report.duplicates if f.id == bse.id)
    assert duplicate.canonical_id == nse.id
    assert "links to the same PDF" in (duplicate.status_reason or "")


# ---------------------------------------------------------------------- one level into an HTML page

IR_PAGE = "https://investors.acme.example/transcripts.aspx"


def ir_page(*links: tuple[str, str]) -> str:
    anchors = "".join(f'<li><a href="{href}">{text}</a></li>' for href, text in links)
    return f"<!DOCTYPE html><html><body><h1>Transcripts</h1><ul>{anchors}</ul></body></html>"


async def run_with_page(
    repo: Repository,
    company: Company,
    data_dir: Path,
    tmp_path: Path,
    html: str,
    pdfs: dict[str, bytes],
) -> tuple[list[str], object]:
    fetched: list[str] = []

    async def fetch(url: str) -> bytes:
        fetched.append(url)
        if url == IR_PAGE:
            return html.encode()
        if url in pdfs:
            return pdfs[url]
        raise FetchError(f"HTTP 404 for {url}")

    await downloaded(
        repo,
        company,
        data_dir,
        cover_letter_pdf(tmp_path / "l.pdf", link=IR_PAGE),
        announcement_id="letter",
        exchange=Exchange.BSE,
    )
    report = await service_with(repo, data_dir, fetch).run()
    return fetched, report


async def test_single_matching_pdf_one_level_down_is_used(
    repo: Repository, company: Company, data_dir: Path, tmp_path: Path
) -> None:
    good = "https://investors.acme.example/files/Q2FY27-Earnings-Call-Transcript.pdf"
    html = ir_page(
        ("/files/Q2FY27-Earnings-Call-Transcript.pdf", "Q2 FY27 Earnings Call Transcript"),
        ("/files/Q1FY27-Earnings-Call-Transcript.pdf", "Q1 FY27 Earnings Call Transcript"),
        ("/files/Q2FY27-Investor-Presentation.pdf", "Q2 FY27 Investor Presentation"),
        ("https://other.example/Q2FY27-transcript.pdf", "Q2 FY27 transcript (other site)"),
        ("/about-us", "About us"),
    )
    real = transcript_pdf(tmp_path / "real.pdf").read_bytes()

    fetched, report = await run_with_page(repo, company, data_dir, tmp_path, html, {good: real})

    assert fetched == [IR_PAGE, good]  # the page, then the one matching PDF: nothing else
    [extracted] = report.extracted
    document = await repo.get_document(extracted.id)
    assert document is not None
    assert (document.source, document.source_url) == (DocumentSource.COMPANY_WEBSITE, good)


@pytest.mark.parametrize(
    ("links", "expected"),
    [
        ([("/files/Q1FY27-transcript.pdf", "Q1 FY27 transcript")], "no transcript PDF link"),
        (
            [("/files/a.pdf", "Q2 FY27 transcript"), ("/files/b.pdf", "Transcript - October 2026")],
            "2 transcript PDF link(s)",
        ),
        ([], "no transcript PDF link"),  # e.g. a page rendered by JavaScript: no links in HTML
    ],
)
async def test_no_or_ambiguous_match_keeps_the_filing_skipped(
    repo: Repository,
    company: Company,
    data_dir: Path,
    tmp_path: Path,
    links: list[tuple[str, str]],
    expected: str,
) -> None:
    fetched, report = await run_with_page(repo, company, data_dir, tmp_path, ir_page(*links), {})

    assert fetched == [IR_PAGE]  # never guessed, never crawled further
    reason = report.skipped[0].status_reason or ""
    assert reason.startswith(f"transcript only on company website: {IR_PAGE} (")
    assert expected in reason
