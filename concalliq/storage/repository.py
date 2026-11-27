"""The only door into the database. Takes and returns concalliq.models objects, never ORM rows.

WHY return pydantic models: ORM objects are tied to a session and may try to lazy-load
attributes later, which fails under asyncio. Converting to plain models at the boundary means
callers can never trip over that, and stages stay independent of SQLAlchemy.

Each public method runs in its own short transaction.
"""

from collections.abc import Collection
from datetime import date, datetime

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from concalliq.logging import get_logger
from concalliq.models import (
    ACTIVE_STATUSES,
    LOST_STATUSES,
    NON_CANONICAL_STATUSES,
    Classification,
    Company,
    ConcallSummary,
    DiscoveredFiling,
    Document,
    ExtractedTranscript,
    Filing,
    FilingSource,
    FilingStatus,
    InvalidTransitionError,
    LLMUsage,
    SummaryUpgrade,
    check_transition,
    initial_status,
    utcnow,
)
from concalliq.storage.tables import (
    CompanyRow,
    DocumentRow,
    FilingRow,
    LLMUsageRow,
    SummaryRow,
    SummaryUpgradeRow,
    TranscriptRow,
)

log = get_logger(__name__)

# Exception messages can be huge (whole HTML error pages). Keep enough to debug, not megabytes.
MAX_ERROR_LENGTH = 2000

# Statuses at which a filing has its PDF stored in `documents`.
_HAS_DOCUMENT = (FilingStatus.DOWNLOADED, FilingStatus.EXTRACTED, FilingStatus.SUMMARIZED)
# Statuses at which a filing has a usable extracted transcript and is canonical.
_EXTRACTED_CANONICAL = (FilingStatus.EXTRACTED, FilingStatus.SUMMARIZED)


def _apply_transition(row: FilingRow, new_status: FilingStatus, reason: str | None) -> None:
    """Validate and apply a status change on a row (shared by all status-changing methods)."""
    check_transition(row.status, new_status)
    row.status = new_status
    row.attempts = 0
    row.last_error = None
    if reason is not None:
        # Only replaced when there is a new reason, so a note like "promoted to canonical
        # because filing 12 was a cover letter" stays visible while the filing moves on.
        row.status_reason = reason
    row.updated_at = utcnow()


def _source(row: FilingRow, *, is_canonical: bool) -> FilingSource:
    return FilingSource(
        filing_id=row.id,
        exchange=row.exchange,
        exchange_announcement_id=row.exchange_announcement_id,
        attachment_url=row.attachment_url,
        announced_at=row.announced_at,
        status=row.status,
        is_canonical=is_canonical,
        classification=row.classification,
    )


class NotFoundError(LookupError):
    """The requested row does not exist."""


class Repository:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    # ------------------------------------------------------------------ companies

    async def upsert_company(self, company: Company) -> Company:
        """Insert the company, or update it if its ISIN already exists. Returns it with `id` set."""
        async with self._sessionmaker.begin() as session:
            row = await session.scalar(select(CompanyRow).where(CompanyRow.isin == company.isin))
            if row is None:
                row = CompanyRow(isin=company.isin)
                session.add(row)
            else:
                row.updated_at = utcnow()
            row.name = company.name
            row.nse_symbol = company.nse_symbol
            row.bse_scrip_code = company.bse_scrip_code
            row.sector = company.sector
            await session.flush()  # assigns row.id for new rows
            return Company.model_validate(row)

    async def list_companies(self) -> list[Company]:
        async with self._sessionmaker() as session:
            rows = await session.scalars(select(CompanyRow).order_by(CompanyRow.name))
            return [Company.model_validate(row) for row in rows]

    async def get_company(self, company_id: int) -> Company | None:
        async with self._sessionmaker() as session:
            row = await session.get(CompanyRow, company_id)
            return Company.model_validate(row) if row else None

    async def get_company_by_isin(self, isin: str) -> Company | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(select(CompanyRow).where(CompanyRow.isin == isin))
            return Company.model_validate(row) if row else None

    # ------------------------------------------------------------------ filings: reading

    async def add_filing(self, filing: DiscoveredFiling) -> Filing | None:
        """Store a newly seen announcement. Its starting status follows its classification
        (transcripts start DISCOVERED; audio-only and irrelevant ones are stored already finished).

        Returns None if this (exchange, exchange_announcement_id) is already stored. That makes
        discovery idempotent: every poll re-sees recent announcements, and only new ones get a row.
        The UNIQUE constraint on those columns backs this check up at the database level.
        """
        async with self._sessionmaker.begin() as session:
            existing_id = await session.scalar(
                select(FilingRow.id).where(
                    FilingRow.exchange == filing.exchange,
                    FilingRow.exchange_announcement_id == filing.exchange_announcement_id,
                )
            )
            if existing_id is not None:
                return None
            row = FilingRow(**filing.model_dump(), status=initial_status(filing.classification))
            session.add(row)
            await session.flush()
            return Filing.model_validate(row)

    async def get_filing(self, filing_id: int) -> Filing | None:
        async with self._sessionmaker() as session:
            row = await session.get(FilingRow, filing_id)
            return Filing.model_validate(row) if row else None

    async def list_filings(
        self,
        *,
        status: FilingStatus | None = None,
        statuses: Collection[FilingStatus] | None = None,
        company_id: int | None = None,
        announced_since: datetime | None = None,
        oldest_first: bool = False,
        limit: int = 100,
    ) -> list[Filing]:
        """Newest announcements first (or oldest first), optionally filtered."""
        if oldest_first:
            order = (FilingRow.announced_at.asc(), FilingRow.id.asc())
        else:
            order = (FilingRow.announced_at.desc(), FilingRow.id.desc())
        query = select(FilingRow).order_by(*order)
        if status is not None:
            query = query.where(FilingRow.status == status)
        if statuses is not None:
            query = query.where(FilingRow.status.in_(list(statuses)))
        if company_id is not None:
            query = query.where(FilingRow.company_id == company_id)
        if announced_since is not None:
            query = query.where(FilingRow.announced_at >= announced_since)
        async with self._sessionmaker() as session:
            rows = await session.scalars(query.limit(limit))
            return [Filing.model_validate(row) for row in rows]

    async def list_canonical_transcripts(self, company_id: int) -> list[Filing]:
        """Transcripts of a company that have their own PDF stored (oldest first).

        These are the filings a newly found transcript may turn out to be a copy of. Only
        downloaded-or-later filings count: if the first copy's download keeps failing, the second
        copy is processed instead of being parked as a duplicate of a filing that may never work.
        """
        query = (
            select(FilingRow)
            .where(
                FilingRow.company_id == company_id,
                FilingRow.classification == Classification.TRANSCRIPT,
                FilingRow.status.in_(_HAS_DOCUMENT),
            )
            .order_by(FilingRow.announced_at.asc(), FilingRow.id.asc())
        )
        async with self._sessionmaker() as session:
            return [Filing.model_validate(row) for row in await session.scalars(query)]

    async def list_quarter_canonicals(
        self, company_id: int, fiscal_year: int, fiscal_quarter: int
    ) -> list[Filing]:
        """Canonical, already-extracted transcripts of a company for one fiscal quarter.

        Normally there is at most one: the extract stage turns every other same-quarter
        transcript into a DUPLICATE or SUPERSEDED filing.
        """
        query = (
            select(FilingRow)
            .join(TranscriptRow, TranscriptRow.filing_id == FilingRow.id)
            .where(
                FilingRow.company_id == company_id,
                FilingRow.status.in_(_EXTRACTED_CANONICAL),
                TranscriptRow.fiscal_year == fiscal_year,
                TranscriptRow.fiscal_quarter == fiscal_quarter,
            )
            .order_by(FilingRow.announced_at.asc(), FilingRow.id.asc())
        )
        async with self._sessionmaker() as session:
            return [Filing.model_validate(row) for row in await session.scalars(query)]

    async def get_sources(self, filing_id: int) -> list[FilingSource]:
        """Every published copy of this transcript: the canonical filing first, then the filings
        that point at it (other-exchange duplicates and superseded older uploads), oldest first.

        Asking with a non-canonical filing's id gives the same answer as with its canonical's id.
        """
        async with self._sessionmaker() as session:
            row = await self._get_filing_row(session, filing_id)
            canonical = row
            if row.canonical_id is not None:
                canonical = await self._get_filing_row(session, row.canonical_id)
            copies = await session.scalars(
                select(FilingRow)
                .where(FilingRow.canonical_id == canonical.id)
                .order_by(FilingRow.announced_at.asc(), FilingRow.id.asc())
            )
            return [_source(canonical, is_canonical=True)] + [
                _source(copy, is_canonical=False) for copy in copies
            ]

    async def count_filings(self) -> int:
        async with self._sessionmaker() as session:
            return await session.scalar(select(func.count()).select_from(FilingRow)) or 0

    # ------------------------------------------------------------------ filings: status changes

    async def transition(
        self, filing_id: int, new_status: FilingStatus, *, reason: str | None = None
    ) -> Filing:
        """Move a filing to `new_status` after its current stage succeeded (or it was classified).

        Raises InvalidTransitionError for edges not in ALLOWED_TRANSITIONS. Resets `attempts` and
        `last_error`, because those count failures of the stage the filing has just left.
        `reason` is stored as `status_reason` (e.g. why a PDF turned out not to be a transcript).
        DUPLICATE / SUPERSEDED need a canonical filing too: use mark_duplicate / mark_superseded.
        """
        if new_status in NON_CANONICAL_STATUSES:
            raise ValueError(f"use mark_duplicate() / mark_superseded() for {new_status}")
        async with self._sessionmaker.begin() as session:
            row = await self._get_filing_row(session, filing_id)
            _apply_transition(row, new_status, reason)
            await self._promote_next_copy(session, row)
            await session.flush()
            return Filing.model_validate(row)

    async def mark_duplicate(self, filing_id: int, *, canonical_id: int, reason: str) -> Filing:
        """Mark a filing as the same document as `canonical_id`, recording why we think so.

        If `canonical_id` itself points at a canonical filing, we point there instead, so a
        source list is always one hop away (no chains).
        """
        async with self._sessionmaker.begin() as session:
            target = await self._get_filing_row(session, canonical_id)
            if target.canonical_id is not None:
                target = await self._get_filing_row(session, target.canonical_id)
            if target.id == filing_id:
                raise ValueError("a filing cannot be a duplicate of itself")
            row = await self._get_filing_row(session, filing_id)
            _apply_transition(row, FilingStatus.DUPLICATE, reason)
            row.canonical_id = target.id
            await self._repoint(session, old_canonical_id=filing_id, new_canonical_id=target.id)
            await session.flush()
            return Filing.model_validate(row)

    async def mark_superseded(self, filing_id: int, *, newer_id: int, reason: str) -> Filing:
        """Mark an older upload as replaced by `newer_id`, which becomes the canonical filing.

        Everything that pointed at the older filing (e.g. its other-exchange duplicate) is
        re-pointed at the newer one, so the newer filing's sources include all of them.
        """
        if newer_id == filing_id:
            raise ValueError("a filing cannot supersede itself")
        async with self._sessionmaker.begin() as session:
            newer = await self._get_filing_row(session, newer_id)
            if newer.status in NON_CANONICAL_STATUSES:
                raise ValueError(f"filing {newer_id} is {newer.status}; it can't be canonical")
            row = await self._get_filing_row(session, filing_id)
            _apply_transition(row, FilingStatus.SUPERSEDED, reason)
            row.canonical_id = newer_id
            await self._repoint(session, old_canonical_id=filing_id, new_canonical_id=newer_id)
            await session.flush()
            return Filing.model_validate(row)

    async def set_status_reason(self, filing_id: int, reason: str) -> Filing:
        """Note why a filing is waiting, without changing its status or counting an attempt
        (e.g. "summary postponed": the LLM API is down, which is not the filing's fault)."""
        async with self._sessionmaker.begin() as session:
            row = await self._get_filing_row(session, filing_id)
            row.status_reason = reason[:MAX_ERROR_LENGTH]
            row.updated_at = utcnow()
            await session.flush()
            return Filing.model_validate(row)

    async def record_failure(self, filing_id: int, error: str, *, max_attempts: int) -> Filing:
        """Record one failed attempt at the filing's current stage.

        The status stays where it is, so the next poll retries the same stage. Once `attempts`
        reaches `max_attempts`, the filing is marked FAILED and the pipeline stops retrying it.
        """
        async with self._sessionmaker.begin() as session:
            row = await self._get_filing_row(session, filing_id)
            if row.status not in ACTIVE_STATUSES:
                raise InvalidTransitionError(f"cannot record a failure for a {row.status} filing")
            row.attempts += 1
            row.last_error = error[:MAX_ERROR_LENGTH]
            if row.attempts >= max_attempts:
                row.status = FilingStatus.FAILED
                await self._promote_next_copy(session, row)
            row.updated_at = utcnow()
            await session.flush()
            return Filing.model_validate(row)

    async def mark_failed(self, filing_id: int, error: str) -> Filing:
        """Give up on a filing right away, for errors that retrying can't fix (e.g. Tesseract
        is not installed). A human fixes the cause, then resets the filing to DISCOVERED."""
        async with self._sessionmaker.begin() as session:
            row = await self._get_filing_row(session, filing_id)
            check_transition(row.status, FilingStatus.FAILED)
            row.status = FilingStatus.FAILED
            row.attempts += 1
            row.last_error = error[:MAX_ERROR_LENGTH]
            row.updated_at = utcnow()
            await self._promote_next_copy(session, row)
            await session.flush()
            return Filing.model_validate(row)

    @staticmethod
    async def _repoint(
        session: AsyncSession, *, old_canonical_id: int, new_canonical_id: int
    ) -> None:
        """Everything that pointed at a filing that is no longer canonical now points at the new
        canonical one, so sources stay one hop away (no chains)."""
        await session.execute(
            update(FilingRow)
            .where(FilingRow.canonical_id == old_canonical_id, FilingRow.id != new_canonical_id)
            .values(canonical_id=new_canonical_id, updated_at=utcnow())
        )

    async def _promote_next_copy(self, session: AsyncSession, lost: FilingRow) -> FilingRow | None:
        """If a canonical filing just became SKIPPED or FAILED, put its best DUPLICATE copy back
        in the queue as the new canonical, so a real transcript is never lost behind a bad copy
        (e.g. a cover letter on BSE whose NSE twin is the actual transcript).

        Preference: a copy from the other exchange first, then the oldest. SUPERSEDED filings are
        older versions, not copies, so they are not promoted.
        """
        if lost.status not in LOST_STATUSES:
            return None
        copies = list(
            await session.scalars(
                select(FilingRow).where(
                    FilingRow.canonical_id == lost.id,
                    FilingRow.status == FilingStatus.DUPLICATE,
                )
            )
        )
        if not copies:
            return None
        # False sorts before True: other-exchange copies first, then oldest announcement.
        copies.sort(key=lambda c: (c.exchange == lost.exchange, c.announced_at, c.id))
        promoted = copies[0]
        why = lost.status_reason or lost.last_error or ""
        _apply_transition(
            promoted,
            FilingStatus.DISCOVERED,
            f"promoted to canonical: filing {lost.id} ({lost.exchange}) ended {lost.status}"
            + (f" ({why[:200]})" if why else ""),
        )
        promoted.canonical_id = None
        await self._repoint(session, old_canonical_id=lost.id, new_canonical_id=promoted.id)
        log.info("copy_promoted", lost_filing_id=lost.id, promoted_filing_id=promoted.id)
        return promoted

    @staticmethod
    async def _get_filing_row(session: AsyncSession, filing_id: int) -> FilingRow:
        row = await session.get(FilingRow, filing_id)
        if row is None:
            raise NotFoundError(f"filing {filing_id} not found")
        return row

    # ------------------------------------------------------------------ documents

    async def save_document(self, document: Document) -> Document:
        """Insert or replace the PDF record for a filing (a replace happens after a manual requeue).

        Callers should check find_document_by_sha256() first to detect NSE/BSE duplicates; the
        UNIQUE constraint on sha256 raises IntegrityError if that check was skipped.
        """
        async with self._sessionmaker.begin() as session:
            row = await session.scalar(
                select(DocumentRow).where(DocumentRow.filing_id == document.filing_id)
            )
            if row is None:
                row = DocumentRow(filing_id=document.filing_id)
                session.add(row)
            row.path = document.path
            row.sha256 = document.sha256
            row.size_bytes = document.size_bytes
            row.downloaded_at = document.downloaded_at
            row.source = document.source
            row.source_url = document.source_url
            # New PDF bytes make any earlier extraction stale.
            await session.execute(
                delete(TranscriptRow).where(TranscriptRow.filing_id == document.filing_id)
            )
            await session.flush()
            return Document.model_validate(row)

    async def get_document(self, filing_id: int) -> Document | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(
                select(DocumentRow).where(DocumentRow.filing_id == filing_id)
            )
            return Document.model_validate(row) if row else None

    async def find_document_by_sha256(self, sha256: str) -> Document | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(select(DocumentRow).where(DocumentRow.sha256 == sha256))
            return Document.model_validate(row) if row else None

    # ------------------------------------------------------------------ transcripts

    async def save_transcript(
        self, transcript: ExtractedTranscript, *, text_path: str | None = None
    ) -> None:
        """Insert or replace the extraction result for a filing (which must have a document)."""
        if transcript.filing_id is None:
            raise ValueError("only transcripts of stored filings can be saved")
        async with self._sessionmaker.begin() as session:
            has_document = await session.scalar(
                select(DocumentRow.id).where(DocumentRow.filing_id == transcript.filing_id)
            )
            if has_document is None:
                raise NotFoundError(f"no document for filing {transcript.filing_id}")
            row = await session.scalar(
                select(TranscriptRow).where(TranscriptRow.filing_id == transcript.filing_id)
            )
            if row is None:
                row = TranscriptRow(filing_id=transcript.filing_id)
                session.add(row)
            row.fiscal_year = transcript.metadata.fiscal_year
            row.fiscal_quarter = transcript.metadata.fiscal_quarter
            row.call_date = transcript.metadata.call_date
            row.method = transcript.method
            row.page_count = transcript.page_count
            row.char_count = transcript.char_count
            row.text_path = text_path
            row.data = transcript.model_dump(mode="json")
            row.extracted_at = transcript.extracted_at

    async def get_transcript(self, filing_id: int) -> ExtractedTranscript | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(
                select(TranscriptRow).where(TranscriptRow.filing_id == filing_id)
            )
            return ExtractedTranscript.model_validate(row.data) if row else None

    async def get_transcript_path(self, filing_id: int) -> str | None:
        async with self._sessionmaker() as session:
            return await session.scalar(
                select(TranscriptRow.text_path).where(TranscriptRow.filing_id == filing_id)
            )

    # ------------------------------------------------------------------ summaries

    async def save_summary(self, summary: ConcallSummary, markdown: str) -> None:
        """Insert or replace the summary for a filing (replace = re-summarised, e.g. new prompt)."""
        async with self._sessionmaker.begin() as session:
            row = await session.scalar(
                select(SummaryRow).where(SummaryRow.filing_id == summary.filing_id)
            )
            if row is None:
                row = SummaryRow(filing_id=summary.filing_id)
                session.add(row)
            row.model = summary.meta.model
            row.prompt_version = summary.meta.prompt_version
            row.generated_at = summary.meta.generated_at
            row.data = summary.model_dump(mode="json")
            row.markdown = markdown

    async def get_summary(self, filing_id: int) -> ConcallSummary | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(select(SummaryRow).where(SummaryRow.filing_id == filing_id))
            return ConcallSummary.model_validate(row.data) if row else None

    async def get_summary_markdown(self, filing_id: int) -> str | None:
        async with self._sessionmaker() as session:
            return await session.scalar(
                select(SummaryRow.markdown).where(SummaryRow.filing_id == filing_id)
            )

    async def list_summaries_not_written_by(self, model: str) -> list[int]:
        """Filing ids of summaries that any other model wrote (part of): a fallback model, or
        one configured as the primary back then. Candidates for an upgrade to `model`."""
        async with self._sessionmaker() as session:
            rows = await session.scalars(select(SummaryRow))
            result = []
            for row in rows:
                meta = ConcallSummary.model_validate(row.data).meta
                if any(used != model for used in meta.models_used or [meta.model]):
                    result.append(row.filing_id)
            return result

    # ------------------------------------------------------------------ summary upgrades

    async def schedule_summary_upgrade(
        self, filing_id: int, *, due_at: datetime, reason: str
    ) -> None:
        """Queue (or re-time) the upgrade of a filing's summary to the primary model."""
        async with self._sessionmaker.begin() as session:
            row = await session.scalar(
                select(SummaryUpgradeRow).where(SummaryUpgradeRow.filing_id == filing_id)
            )
            if row is None:
                row = SummaryUpgradeRow(filing_id=filing_id)
                session.add(row)
            row.due_at = due_at
            row.reason = reason[:MAX_ERROR_LENGTH]

    async def clear_summary_upgrade(self, filing_id: int) -> None:
        async with self._sessionmaker.begin() as session:
            await session.execute(
                delete(SummaryUpgradeRow).where(SummaryUpgradeRow.filing_id == filing_id)
            )

    async def get_summary_upgrade(self, filing_id: int) -> SummaryUpgrade | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(
                select(SummaryUpgradeRow).where(SummaryUpgradeRow.filing_id == filing_id)
            )
            return SummaryUpgrade.model_validate(row) if row else None

    async def list_due_summary_upgrades(self, now: datetime) -> list[SummaryUpgrade]:
        """Upgrades whose time has come, earliest first."""
        query = (
            select(SummaryUpgradeRow)
            .where(SummaryUpgradeRow.due_at <= now)
            .order_by(SummaryUpgradeRow.due_at.asc(), SummaryUpgradeRow.id.asc())
        )
        async with self._sessionmaker() as session:
            return [SummaryUpgrade.model_validate(row) for row in await session.scalars(query)]

    # ------------------------------------------------------------------ LLM request budget

    async def record_llm_call(self, model: str, quota_day: date, *, ok: bool) -> None:
        """Count one request sent to `model` on that quota day (successful or not).

        One atomic INSERT ... ON CONFLICT DO UPDATE, so two workers counting at the same time
        can't lose a request."""
        column = "ok_calls" if ok else "failed_calls"
        statement = sqlite_insert(LLMUsageRow).values(
            model=model, quota_day=quota_day, ok_calls=int(ok), failed_calls=int(not ok)
        )
        statement = statement.on_conflict_do_update(
            index_elements=["model", "quota_day"],
            set_={column: getattr(LLMUsageRow, column) + 1},
        )
        async with self._sessionmaker.begin() as session:
            await session.execute(statement)

    async def mark_llm_quota_exhausted(self, model: str, quota_day: date) -> None:
        """Gemini said this model's daily quota is spent: remember it until the quota day ends
        (it may count requests we didn't make, e.g. from another machine on the same key)."""
        statement = sqlite_insert(LLMUsageRow).values(
            model=model, quota_day=quota_day, ok_calls=0, failed_calls=0, exhausted=True
        )
        statement = statement.on_conflict_do_update(
            index_elements=["model", "quota_day"], set_={"exhausted": True}
        )
        async with self._sessionmaker.begin() as session:
            await session.execute(statement)

    async def get_llm_usage(self, quota_day: date) -> dict[str, LLMUsage]:
        """model -> usage on that quota day (models not used that day are missing)."""
        async with self._sessionmaker() as session:
            rows = await session.scalars(
                select(LLMUsageRow).where(LLMUsageRow.quota_day == quota_day)
            )
            return {row.model: LLMUsage.model_validate(row) for row in rows}

    # ------------------------------------------------------------------ for the API

    async def count_filings_by_status(self) -> dict[FilingStatus, int]:
        async with self._sessionmaker() as session:
            rows = await session.execute(
                select(FilingRow.status, func.count()).group_by(FilingRow.status)
            )
            return {status: count for status, count in rows.all()}

    async def count_filings_with_reason(
        self, status: FilingStatus, *, prefixes: Collection[str]
    ) -> int:
        """Filings in `status` whose status_reason starts with one of `prefixes`."""
        conditions = [FilingRow.status_reason.startswith(prefix) for prefix in prefixes]
        async with self._sessionmaker() as session:
            query = select(func.count()).where(FilingRow.status == status, or_(*conditions))
            return await session.scalar(query) or 0

    async def count_summary_upgrades(self) -> int:
        async with self._sessionmaker() as session:
            return await session.scalar(select(func.count()).select_from(SummaryUpgradeRow)) or 0

    async def list_summary_upgrades(self) -> dict[int, SummaryUpgrade]:
        """filing id -> its queued upgrade."""
        async with self._sessionmaker() as session:
            rows = await session.scalars(select(SummaryUpgradeRow))
            return {row.filing_id: SummaryUpgrade.model_validate(row) for row in rows}

    async def list_summaries(
        self, *, company_id: int | None = None, limit: int = 100
    ) -> list[ConcallSummary]:
        """Summaries of canonical, summarised filings, newest announcement first."""
        query = (
            select(SummaryRow)
            .join(FilingRow, FilingRow.id == SummaryRow.filing_id)
            .where(FilingRow.status == FilingStatus.SUMMARIZED)
            .order_by(FilingRow.announced_at.desc(), FilingRow.id.desc())
            .limit(limit)
        )
        if company_id is not None:
            query = query.where(FilingRow.company_id == company_id)
        async with self._sessionmaker() as session:
            return [ConcallSummary.model_validate(row.data) for row in await session.scalars(query)]

    async def summary_filing_ids(self, filing_ids: Collection[int]) -> set[int]:
        """Which of these filings have a stored summary."""
        async with self._sessionmaker() as session:
            rows = await session.scalars(
                select(SummaryRow.filing_id).where(SummaryRow.filing_id.in_(list(filing_ids)))
            )
            return set(rows)

    async def get_documents(self, filing_ids: Collection[int]) -> dict[int, Document]:
        """filing id -> its stored PDF record, for the filings that have one."""
        async with self._sessionmaker() as session:
            rows = await session.scalars(
                select(DocumentRow).where(DocumentRow.filing_id.in_(list(filing_ids)))
            )
            return {row.filing_id: Document.model_validate(row) for row in rows}
