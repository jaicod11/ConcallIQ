"""The extract stage: DOWNLOADED filings -> clean, speaker-split transcripts.

For each DOWNLOADED filing (oldest first):
  1. extract the PDF (in a worker thread: PDF parsing / OCR is CPU-bound and would block);
       - Tesseract missing for a scanned PDF -> FAILED right away, with install instructions;
       - unreadable PDF -> one failed attempt (retried on the next run);
  2. sanity check: not a transcript after all -> SKIPPED, with the reason;
  3. same-quarter dedup (see concalliq/dedup.py) against canonical transcripts of the company:
       other exchange          -> DUPLICATE of the canonical filing
       same exchange, older    -> this filing is SUPERSEDED by the newer one
       same exchange, newer    -> this filing becomes canonical, the older one SUPERSEDED
       no other / other quarter -> keep;
  4. canonical transcripts are saved to data/text/<company>/<FYxx-Qn>.txt and moved to EXTRACTED.
The extraction result is stored in the DB in every case except failures, for debugging.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from concalliq.dedup import QuarterAction, decide_by_quarter
from concalliq.extract.errors import ExtractError, OcrUnavailableError
from concalliq.extract.extractor import extract_pdf, render_text_file
from concalliq.extract.sanity import not_a_transcript_reason
from concalliq.logging import get_logger
from concalliq.models import Company, ExtractedTranscript, Filing, FilingStatus
from concalliq.storage import Repository

log = get_logger(__name__)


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
    ) -> None:
        self._repo = repo
        self._data_dir = data_dir
        self._text_dir = text_dir
        self._max_attempts = max_attempts
        self._ocr_min_chars_per_page = ocr_min_chars_per_page
        self._ocr_dpi = ocr_dpi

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
        except OcrUnavailableError as exc:
            # Retrying can't help until someone installs Tesseract: fail now, say how to fix it.
            await self._repo.mark_failed(filing.id, str(exc))
            report.failures.append(f"filing {filing.id}: {exc}")
            log.warning("ocr_unavailable", filing_id=filing.id, hint="brew install tesseract")
            return
        except ExtractError as exc:
            await self._fail_attempt(filing, f"extraction failed: {exc}", report)
            return

        problem = not_a_transcript_reason(transcript)
        if problem:
            await self._repo.save_transcript(transcript)
            skipped = await self._repo.transition(filing.id, FilingStatus.SKIPPED, reason=problem)
            report.skipped.append(skipped)
            log.info("not_a_transcript", filing_id=filing.id, reason=problem)
            return

        await self._apply_quarter_rule(filing, company, transcript, report)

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
