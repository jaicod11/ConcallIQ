"""The ingest stage: find transcript filings on NSE/BSE, store them once, download each PDF once.

For each company:
  1. discover: fetch announcements from every exchange, classify each, and store it. Storing is
     idempotent, so re-polling the same date range never creates duplicate rows.
  2. process: for each of its DISCOVERED transcripts, oldest first:
       a. metadata dedup: same company + both transcripts + OTHER exchange + within N IST days
          of a transcript we already have a PDF for -> DUPLICATE, without downloading it at all
          (same-exchange re-uploads are downloaded and compared by quarter at extract time);
       b. download (cached; must really be a PDF);
       c. hash dedup: identical bytes to a stored PDF -> DUPLICATE;
       d. otherwise store the document and move the filing to DOWNLOADED.
     A failure leaves the status as it is and counts an attempt, so the next run retries.
Oldest first matters: the earliest filing becomes the canonical one and later copies point to it.

The pipeline (concalliq/pipeline) uses the two halves separately: `discover()` on every poll,
and `process()` for one filing at a time in its worker pool. `run()` does both, in order.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from concalliq.config import Settings
from concalliq.dedup import find_metadata_duplicate, hash_match_reason
from concalliq.ingest.base import ExchangeClient
from concalliq.ingest.bse import BseClient
from concalliq.ingest.classifier import classify
from concalliq.ingest.errors import IngestError
from concalliq.ingest.nse import NseClient
from concalliq.logging import get_logger
from concalliq.models import Company, DiscoveredFiling, Document, Exchange, Filing, FilingStatus
from concalliq.net.download import Downloader
from concalliq.net.errors import FetchError, NetError
from concalliq.net.http import build_http
from concalliq.storage import Repository

log = get_logger(__name__)


@dataclass
class IngestReport:
    """What one ingest run did, for logs and the CLI."""

    new_filings: list[Filing] = field(default_factory=list)
    already_known: int = 0
    downloaded: list[Filing] = field(default_factory=list)
    duplicates: list[Filing] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    # Exchanges that answered, and (exchange, error) for those that didn't (per company).
    fetched: set[Exchange] = field(default_factory=set)
    fetch_errors: list[tuple[Exchange, str]] = field(default_factory=list)

    @property
    def seen(self) -> int:
        """Announcements fetched from the exchanges (new and already known)."""
        return len(self.new_filings) + self.already_known


class IngestService:
    def __init__(
        self,
        repo: Repository,
        clients: Sequence[ExchangeClient],
        downloader: Downloader,
        *,
        data_dir: Path,
        max_attempts: int,
        dedup_window_days: int,
    ) -> None:
        self._repo = repo
        self._clients: dict[Exchange, ExchangeClient] = {c.exchange: c for c in clients}
        self._downloader = downloader
        self._data_dir = data_dir
        self._max_attempts = max_attempts
        self._dedup_window_days = dedup_window_days

    async def run(self, start: date, end: date, companies: Sequence[Company]) -> IngestReport:
        """Ingest announcements between two IST dates (inclusive) for the given saved companies."""
        report = IngestReport()
        for company in companies:
            await self.discover(company, start, end, report)
            await self._process_pending(company, report)
        log.info(
            "ingest_finished",
            new=len(report.new_filings),
            already_known=report.already_known,
            downloaded=len(report.downloaded),
            duplicates=len(report.duplicates),
            failures=len(report.failures),
        )
        return report

    async def discover(
        self, company: Company, start: date, end: date, report: IngestReport
    ) -> None:
        """Fetch, classify and store the company's announcements between two IST dates; new
        ones are added to `report.new_filings`. Nothing is downloaded here."""
        for client in self._clients.values():
            try:
                announcements = await client.fetch_announcements(start, end, company)
            except (IngestError, NetError) as exc:
                # One exchange being down must not stop the other exchange or other companies.
                message = f"{client.exchange} {company.name}: could not fetch announcements: {exc}"
                log.warning(
                    "fetch_failed", exchange=client.exchange, company=company.name, error=str(exc)
                )
                report.failures.append(message)
                report.fetch_errors.append((client.exchange, message))
                continue
            report.fetched.add(client.exchange)
            for announcement in announcements:
                result = classify(announcement)
                discovered = DiscoveredFiling(
                    **announcement.model_dump(),
                    classification=result.label,
                    classification_reason=result.reason,
                )
                filing = await self._repo.add_filing(discovered)
                if filing is None:
                    report.already_known += 1
                    continue
                report.new_filings.append(filing)
                log.info(
                    "filing_discovered",
                    filing_id=filing.id,
                    exchange=filing.exchange,
                    company=company.name,
                    classification=filing.classification,
                    subject=filing.subject[:80],
                )

    async def _process_pending(self, company: Company, report: IngestReport) -> None:
        assert company.id is not None
        pending = await self._repo.list_filings(
            status=FilingStatus.DISCOVERED, company_id=company.id, oldest_first=True, limit=1000
        )
        for filing in pending:
            await self._process(filing, company, report)

    async def process(self, filing: Filing, report: IngestReport) -> None:
        """The download step for one DISCOVERED filing (dedup first, then download)."""
        company = await self._repo.get_company(filing.company_id)
        if company is None:
            report.failures.append(f"filing {filing.id}: unknown company {filing.company_id}")
            return
        await self._process(filing, company, report)

    async def _process(self, filing: Filing, company: Company, report: IngestReport) -> None:
        # a. Metadata dedup first: it needs no download, which is kinder to the exchanges.
        canonical_transcripts = await self._repo.list_canonical_transcripts(filing.company_id)
        match = find_metadata_duplicate(filing, canonical_transcripts, self._dedup_window_days)
        if match:
            canonical, reason = match
            await self._mark_duplicate(filing, canonical, reason, report)
            return

        # b. Download.
        client = self._clients.get(filing.exchange)
        url = filing.attachment_url
        try:
            if client is None:
                raise FetchError(f"no client configured for {filing.exchange}")
            if url is None:
                raise FetchError("announcement has no attachment URL")
            dest = self._downloader.path_for(
                filing.exchange, _company_key(company), filing.exchange_announcement_id
            )
            downloaded = await self._downloader.download(dest, lambda: client.fetch_attachment(url))
        except (IngestError, NetError) as exc:
            updated = await self._repo.record_failure(
                filing.id, f"download failed: {exc}", max_attempts=self._max_attempts
            )
            report.failures.append(f"filing {filing.id} ({filing.exchange} {company.name}): {exc}")
            log.warning(
                "download_failed",
                filing_id=filing.id,
                attempts=updated.attempts,
                status=updated.status,
                error=str(exc),
            )
            return

        # c. Hash dedup: same bytes as a PDF we already stored for another filing.
        existing = await self._repo.find_document_by_sha256(downloaded.sha256)
        if existing is not None and existing.filing_id != filing.id:
            canonical = await self._repo.get_filing(existing.filing_id)
            assert canonical is not None  # documents always belong to a filing (foreign key)
            # The bytes are already stored under the canonical filing; don't keep a second copy.
            downloaded.path.unlink(missing_ok=True)
            await self._mark_duplicate(
                filing, canonical, hash_match_reason(downloaded.sha256, canonical), report
            )
            return

        # d. A new transcript: keep it.
        await self._repo.save_document(
            Document(
                filing_id=filing.id,
                path=downloaded.path.relative_to(self._data_dir).as_posix(),
                sha256=downloaded.sha256,
                size_bytes=downloaded.size_bytes,
            )
        )
        stored = await self._repo.transition(filing.id, FilingStatus.DOWNLOADED)
        report.downloaded.append(stored)
        log.info(
            "transcript_downloaded",
            filing_id=filing.id,
            path=str(downloaded.path),
            size_bytes=downloaded.size_bytes,
            from_cache=downloaded.from_cache,
        )

    async def _mark_duplicate(
        self, filing: Filing, canonical: Filing, reason: str, report: IngestReport
    ) -> None:
        duplicate = await self._repo.mark_duplicate(
            filing.id, canonical_id=canonical.id, reason=reason
        )
        report.duplicates.append(duplicate)
        log.info("duplicate_found", filing_id=filing.id, canonical_id=canonical.id, reason=reason)


def _company_key(company: Company) -> str:
    """Folder name for a company's PDFs: the NSE symbol if listed there, else the BSE code."""
    return company.nse_symbol or company.bse_scrip_code or company.isin


@asynccontextmanager
async def open_ingest_service(settings: Settings, repo: Repository) -> AsyncIterator[IngestService]:
    """Build the real service (live NSE + BSE clients) and close its HTTP clients afterwards."""
    async with (
        build_http(settings, requests_per_minute=settings.nse_requests_per_minute) as nse_http,
        build_http(settings, requests_per_minute=settings.bse_requests_per_minute) as bse_http,
    ):
        yield IngestService(
            repo,
            [
                NseClient(nse_http, base_url=settings.nse_base_url),
                BseClient(
                    bse_http,
                    api_base_url=settings.bse_api_base_url,
                    site_base_url=settings.bse_site_base_url,
                ),
            ],
            Downloader(settings.raw_dir),
            data_dir=settings.data_dir,
            max_attempts=settings.max_attempts,
            dedup_window_days=settings.dedup_window_days,
        )
