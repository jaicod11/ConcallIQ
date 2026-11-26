"""The extract stage: DOWNLOADED filings -> clean, speaker-split transcripts.

For each DOWNLOADED filing (oldest first):
  1. extract the PDF (in a worker thread: PDF parsing / OCR is CPU-bound and would block);
       - Tesseract missing for a scanned PDF -> FAILED right away, with install instructions;
       - unreadable PDF -> one failed attempt (retried on the next run);
  2. sanity check: not a transcript after all -> SKIPPED, with the reason. A short document
     (cover letter) that links to the transcript on the company website gets one chance first:
     transcript-looking links are fetched politely, and if one is a real PDF it becomes the
     filing's document and is extracted instead. HTML pages are never crawled: such filings are
     SKIPPED as "transcript only on company website: <url>";
  3. same-quarter dedup (see concalliq/dedup.py) against canonical transcripts of the company:
       other exchange          -> DUPLICATE of the canonical filing
       same exchange, older    -> this filing is SUPERSEDED by the newer one
       same exchange, newer    -> this filing becomes canonical, the older one SUPERSEDED
       no other / other quarter -> keep;
  4. canonical transcripts are saved to data/text/<company>/<FYxx-Qn>.txt and moved to EXTRACTED.
The extraction result is stored in the DB in every case except failures, for debugging.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from concalliq.config import Settings
from concalliq.dedup import QuarterAction, decide_by_quarter
from concalliq.extract.errors import ExtractError, OcrUnavailableError
from concalliq.extract.extractor import extract_pdf, render_text_file
from concalliq.extract.links import (
    find_links,
    matching_transcript_links,
    pdf_links_on_page,
    transcript_candidates,
)
from concalliq.extract.sanity import MIN_TRANSCRIPT_CHARS, not_a_transcript_reason
from concalliq.logging import get_logger
from concalliq.models import (
    Company,
    Document,
    DocumentSource,
    ExtractedTranscript,
    Filing,
    FilingStatus,
)
from concalliq.net.download import Downloader, check_pdf
from concalliq.net.errors import FetchError, NetError, NotAPdfError
from concalliq.net.http import build_http
from concalliq.storage import Repository

log = get_logger(__name__)

# Fetches a URL's bytes (raises NetError on failure). Injected so tests need no network.
LinkFetcher = Callable[[str], Awaitable[bytes]]
# A cover letter rarely has more than one or two transcript links; don't hammer the website.
_MAX_LINKS_TO_TRY = 2


@dataclass
class _LinkOutcome:
    transcript: ExtractedTranscript | None = None  # the linked PDF, extracted
    url: str | None = None  # where that PDF came from
    website_url: str | None = None  # a transcript link we could not use (HTML page, error)
    detail: str = ""  # why it could not be used
    handled: bool = False  # the filing's fate was already decided (duplicate / failure)


@dataclass
class ExtractReport:
    extracted: list[Filing] = field(default_factory=list)
    skipped: list[Filing] = field(default_factory=list)
    duplicates: list[Filing] = field(default_factory=list)
    superseded: list[Filing] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


class ExtractService:
    def __init__(
        self,
        repo: Repository,
        *,
        data_dir: Path,
        text_dir: Path,
        max_attempts: int,
        ocr_min_chars_per_page: int = 200,
        ocr_dpi: int = 300,
        fetch_link: LinkFetcher | None = None,
    ) -> None:
        self._repo = repo
        self._data_dir = data_dir
        self._text_dir = text_dir
        self._max_attempts = max_attempts
        self._ocr_min_chars_per_page = ocr_min_chars_per_page
        self._ocr_dpi = ocr_dpi
        self._fetch_link = fetch_link  # None: don't follow cover-letter links (no network)
        self._downloader = Downloader(data_dir)

    async def run(self, filing_ids: Sequence[int] | None = None) -> ExtractReport:
        """Extract every DOWNLOADED filing (or just `filing_ids`), oldest first."""
        report = ExtractReport()
        pending = await self._repo.list_filings(
            status=FilingStatus.DOWNLOADED, oldest_first=True, limit=10_000
        )
        for filing in pending:
            if filing_ids is None or filing.id in filing_ids:
                await self.process(filing, report)
        log.info(
            "extract_finished",
            extracted=len(report.extracted),
            skipped=len(report.skipped),
            duplicates=len(report.duplicates),
            superseded=len(report.superseded),
            failures=len(report.failures),
        )
        return report

    async def process(self, filing: Filing, report: ExtractReport) -> None:
        company = await self._repo.get_company(filing.company_id)
        document = await self._repo.get_document(filing.id)
        if company is None or document is None:
            await self._fail_attempt(filing, "no stored PDF or company for this filing", report)
            return

        transcript = await self._extract(filing, company, self._data_dir / document.path, report)
        if transcript is None:
            return  # the failure is already recorded

        problem = not_a_transcript_reason(transcript)
        if problem and transcript.char_count < MIN_TRANSCRIPT_CHARS:
            # Too short: maybe a cover letter pointing to the transcript on the company website.
            linked = await self._follow_cover_letter(filing, company, document, transcript, report)
            if linked.handled:
                return
            if linked.transcript is not None:
                transcript = linked.transcript
                problem = not_a_transcript_reason(transcript)
                if problem:
                    problem = f"linked PDF {linked.url} is not a transcript either: {problem}"
            elif linked.website_url:
                problem = f"transcript only on company website: {linked.website_url}"
                if linked.detail:
                    problem += f" ({linked.detail})"
        if problem:
            await self._repo.save_transcript(transcript)
            skipped = await self._repo.transition(filing.id, FilingStatus.SKIPPED, reason=problem)
            report.skipped.append(skipped)
            log.info("not_a_transcript", filing_id=filing.id, reason=problem)
            return

        await self._apply_quarter_rule(filing, company, transcript, report)

    async def reextract(self, filing: Filing, report: ExtractReport) -> None:
        """Extract an EXTRACTED / SUMMARIZED filing's stored PDF again, replacing the stored
        transcript and text file, e.g. after an extraction fix (like the Infosys rupee glyph).

        Status, dedup decisions and summaries are left alone: re-summarise afterwards for the
        summary to use the new text. A failure here is reported, not counted as an attempt
        (the filing's earlier extraction still stands).
        """
        if filing.status not in (FilingStatus.EXTRACTED, FilingStatus.SUMMARIZED):
            report.failures.append(f"filing {filing.id} is {filing.status}, not extracted yet")
            return
        company = await self._repo.get_company(filing.company_id)
        document = await self._repo.get_document(filing.id)
        old = await self._repo.get_transcript(filing.id)
        if company is None or document is None:
            report.failures.append(f"filing {filing.id}: no stored PDF or company")
            return
        try:
            transcript = await asyncio.to_thread(
                extract_pdf,
                self._data_dir / document.path,
                filing_id=filing.id,
                company_name=company.name,
                announced_at=filing.announced_at,
                ocr_min_chars_per_page=self._ocr_min_chars_per_page,
                ocr_dpi=self._ocr_dpi,
            )
        except ExtractError as exc:
            report.failures.append(f"filing {filing.id}: re-extraction failed: {exc}")
            return
        if old is not None and old.metadata.quarter_label != transcript.metadata.quarter_label:
            log.warning(
                "reextract_quarter_changed",
                filing_id=filing.id,
                old=old.metadata.quarter_label,
                new=transcript.metadata.quarter_label,
            )
        text_path = self._write_text(company, filing, transcript)
        await self._repo.save_transcript(transcript, text_path=text_path)
        report.extracted.append(filing)
        log.info("transcript_reextracted", filing_id=filing.id, chars=transcript.char_count)

    async def _extract(
        self, filing: Filing, company: Company, pdf_path: Path, report: ExtractReport
    ) -> ExtractedTranscript | None:
        """Run the extractor; on failure record it and return None."""
        try:
            return await asyncio.to_thread(
                extract_pdf,
                pdf_path,
                filing_id=filing.id,
                company_name=company.name,
                announced_at=filing.announced_at,
                ocr_min_chars_per_page=self._ocr_min_chars_per_page,
                ocr_dpi=self._ocr_dpi,
            )
        except OcrUnavailableError as exc:
            # Retrying can't help until someone installs Tesseract: fail now, say how to fix it.
            await self._repo.mark_failed(filing.id, str(exc))
            report.failures.append(f"filing {filing.id}: {exc}")
            log.warning("ocr_unavailable", filing_id=filing.id, hint="brew install tesseract")
        except ExtractError as exc:
            await self._fail_attempt(filing, f"extraction failed: {exc}", report)
        return None

    async def _follow_cover_letter(
        self,
        filing: Filing,
        company: Company,
        document: Document,
        letter: ExtractedTranscript,
        report: ExtractReport,
    ) -> _LinkOutcome:
        """Try the transcript links in a cover letter; use the first that leads to a real PDF.

        The PDF replaces the cover letter as the filing's document (source=company_website, with
        the PDF's URL); the exchange announcement URL stays on the filing.
        """
        letter_path = self._data_dir / document.path
        candidates = transcript_candidates(find_links(letter_path), letter.text)
        if not candidates:
            return _LinkOutcome()
        if self._fetch_link is None:
            return _LinkOutcome(website_url=candidates[0].url)

        details: list[str] = []  # why each link didn't work, for the SKIPPED reason
        for link in candidates[:_MAX_LINKS_TO_TRY]:
            found = await self._resolve_link(link.url, letter, details)
            if found is None:
                continue
            pdf_url, content = found
            destination = letter_path.with_name(f"{letter_path.stem}.linked.pdf")
            destination.unlink(missing_ok=True)  # always store what we just fetched

            async def fetched(data: bytes = content) -> bytes:
                return data

            downloaded = await self._downloader.download(destination, fetched)
            existing = await self._repo.find_document_by_sha256(downloaded.sha256)
            if existing is not None and existing.filing_id != filing.id:
                reason = (
                    f"its cover letter links to the same PDF ({pdf_url}) as filing "
                    f"{existing.filing_id}"
                )
                duplicate = await self._repo.mark_duplicate(
                    filing.id, canonical_id=existing.filing_id, reason=reason
                )
                report.duplicates.append(duplicate)
                return _LinkOutcome(handled=True)

            await self._repo.save_document(
                Document(
                    filing_id=filing.id,
                    path=downloaded.path.relative_to(self._data_dir).as_posix(),
                    sha256=downloaded.sha256,
                    size_bytes=downloaded.size_bytes,
                    source=DocumentSource.COMPANY_WEBSITE,
                    source_url=pdf_url,
                )
            )
            log.info("linked_transcript_downloaded", filing_id=filing.id, url=pdf_url)
            transcript = await self._extract(filing, company, downloaded.path, report)
            if transcript is None:
                return _LinkOutcome(handled=True)
            return _LinkOutcome(transcript=transcript, url=pdf_url)
        return _LinkOutcome(website_url=candidates[0].url, detail="; ".join(details))

    async def _resolve_link(
        self, url: str, letter: ExtractedTranscript, details: list[str]
    ) -> tuple[str, bytes] | None:
        """(PDF URL, bytes) behind a cover-letter link, or None (with the reason in `details`).

        The link itself may be the PDF. If it is an HTML page, we look at that one page only
        (no JavaScript, no further crawling) for exactly one same-site PDF whose link says
        "transcript" and names the filing's quarter or call month.
        """
        assert self._fetch_link is not None
        try:
            content = await self._fetch_link(url)
        except NetError as exc:
            details.append(f"{url}: {exc}")
            return None
        if _is_pdf(content):
            return url, content
        if not _looks_like_html(content):
            details.append(f"{url}: neither a PDF nor an HTML page")
            return None

        meta = letter.metadata
        quarter = None
        if meta.fiscal_year is not None and meta.fiscal_quarter is not None:
            quarter = (meta.fiscal_year, meta.fiscal_quarter)
        page_links = pdf_links_on_page(content.decode("utf-8", errors="replace"), url)
        matches = matching_transcript_links(page_links, quarter, meta.call_date)
        period = " / ".join(
            part
            for part in (meta.quarter_label, f"{meta.call_date:%B %Y}" if meta.call_date else "")
            if part
        )
        if len(matches) != 1:
            found = "no" if not matches else f"{len(matches)}"
            wanted = period or "the filing"
            details.append(
                f"{url}: HTML page with {found} transcript PDF link(s) for {wanted} "
                f"({len(page_links)} same-site PDF links in its HTML)"
            )
            return None
        pdf_url = matches[0].url
        try:
            pdf = await self._fetch_link(pdf_url)
            check_pdf(pdf)
        except NetError as exc:
            details.append(f"{pdf_url} (linked from {url}): {exc}")
            return None
        log.info("transcript_found_on_page", page=url, pdf=pdf_url, link_text=matches[0].text)
        return pdf_url, pdf

    async def _apply_quarter_rule(
        self,
        filing: Filing,
        company: Company,
        transcript: ExtractedTranscript,
        report: ExtractReport,
    ) -> None:
        meta = transcript.metadata
        same_quarter: list[Filing] = []
        if meta.fiscal_year is not None and meta.fiscal_quarter is not None:
            same_quarter = await self._repo.list_quarter_canonicals(
                filing.company_id, meta.fiscal_year, meta.fiscal_quarter
            )
        decision = decide_by_quarter(filing, meta.quarter_label or "", same_quarter)

        if decision.action is QuarterAction.DUPLICATE:
            assert decision.other is not None
            await self._repo.save_transcript(transcript)
            duplicate = await self._repo.mark_duplicate(
                filing.id, canonical_id=decision.other.id, reason=decision.reason
            )
            report.duplicates.append(duplicate)
            log.info(
                "duplicate_found",
                filing_id=filing.id,
                canonical_id=decision.other.id,
                reason=decision.reason,
            )
            return
        if decision.action is QuarterAction.SUPERSEDED:
            assert decision.other is not None
            await self._repo.save_transcript(transcript)
            superseded = await self._repo.mark_superseded(
                filing.id, newer_id=decision.other.id, reason=decision.reason
            )
            report.superseded.append(superseded)
            log.info("superseded", filing_id=filing.id, by=decision.other.id)
            return

        # KEEP or SUPERSEDES: this filing is (now) the canonical transcript for its quarter.
        text_path = self._write_text(company, filing, transcript)
        await self._repo.save_transcript(transcript, text_path=text_path)
        extracted = await self._repo.transition(filing.id, FilingStatus.EXTRACTED)
        report.extracted.append(extracted)
        if decision.action is QuarterAction.SUPERSEDES:
            assert decision.other is not None
            superseded = await self._repo.mark_superseded(
                decision.other.id, newer_id=filing.id, reason=decision.reason
            )
            report.superseded.append(superseded)
            log.info("superseded", filing_id=decision.other.id, by=filing.id)
        log.info(
            "transcript_extracted",
            filing_id=filing.id,
            quarter=meta.quarter_label,
            turns=len(transcript.turns),
            chars=transcript.char_count,
            path=text_path,
        )

    def _write_text(self, company: Company, filing: Filing, transcript: ExtractedTranscript) -> str:
        """Write data/text/<company>/<FYxx-Qn>.txt; returns the path relative to DATA_DIR."""
        meta = transcript.metadata
        if meta.fiscal_year is not None and meta.fiscal_quarter is not None:
            name = f"FY{meta.fiscal_year % 100:02d}-Q{meta.fiscal_quarter}.txt"
        else:
            name = f"filing-{filing.id}.txt"
        folder = company.nse_symbol or company.bse_scrip_code or company.isin
        path = self._text_dir / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_text_file(transcript), encoding="utf-8")
        return path.relative_to(self._data_dir).as_posix()

    async def _fail_attempt(self, filing: Filing, message: str, report: ExtractReport) -> None:
        updated = await self._repo.record_failure(
            filing.id, message, max_attempts=self._max_attempts
        )
        report.failures.append(f"filing {filing.id}: {message}")
        log.warning("extract_failed", filing_id=filing.id, attempts=updated.attempts, error=message)


@asynccontextmanager
async def open_extract_service(
    settings: Settings, repo: Repository
) -> AsyncIterator[ExtractService]:
    """The real extract service, able to fetch transcripts linked from cover letters."""
    async with build_http(
        settings, requests_per_minute=settings.website_requests_per_minute
    ) as http:

        async def fetch(url: str) -> bytes:
            response = await http.get(url, headers={"Accept": "application/pdf,*/*"})
            if response.status_code != 200:
                raise FetchError(f"HTTP {response.status_code} for {url}")
            return response.content

        yield ExtractService(
            repo,
            data_dir=settings.data_dir,
            text_dir=settings.text_dir,
            max_attempts=settings.max_attempts,
            ocr_min_chars_per_page=settings.ocr_min_chars_per_page,
            ocr_dpi=settings.ocr_dpi,
            fetch_link=fetch,
        )


def _is_pdf(content: bytes) -> bool:
    try:
        check_pdf(content)
    except NotAPdfError:
        return False
    return True


def _looks_like_html(content: bytes) -> bool:
    head = content[:4096].lower()
    return b"<html" in head or b"<!doctype html" in head or b"<a " in head
