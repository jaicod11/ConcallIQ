"""The only door into the database. Takes and returns concalliq.models objects, never ORM rows.

WHY return pydantic models: ORM objects are tied to a session and may try to lazy-load
attributes later, which fails under asyncio. Converting to plain models at the boundary means
callers can never trip over that, and stages stay independent of SQLAlchemy.

Each public method runs in its own short transaction.
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from concalliq.models import (
    ACTIVE_STATUSES,
    Company,
    ConcallSummary,
    DiscoveredFiling,
    Document,
    ExtractedTranscript,
    Filing,
    FilingStatus,
    InvalidTransitionError,
    check_transition,
    utcnow,
)
from concalliq.storage.tables import CompanyRow, DocumentRow, FilingRow, SummaryRow

# Exception messages can be huge (whole HTML error pages). Keep enough to debug, not megabytes.
MAX_ERROR_LENGTH = 2000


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

    async def get_company_by_isin(self, isin: str) -> Company | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(select(CompanyRow).where(CompanyRow.isin == isin))
            return Company.model_validate(row) if row else None

    # ------------------------------------------------------------------ filings

    async def add_filing(self, filing: DiscoveredFiling) -> Filing | None:
        """Store a newly discovered filing as DISCOVERED.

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
            row = FilingRow(**filing.model_dump())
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
        company_id: int | None = None,
        limit: int = 100,
    ) -> list[Filing]:
        """Newest announcements first, optionally filtered by status and/or company."""
        query = select(FilingRow).order_by(FilingRow.announced_at.desc(), FilingRow.id.desc())
        if status is not None:
            query = query.where(FilingRow.status == status)
        if company_id is not None:
            query = query.where(FilingRow.company_id == company_id)
        async with self._sessionmaker() as session:
            rows = await session.scalars(query.limit(limit))
            return [Filing.model_validate(row) for row in rows]

    async def count_filings(self) -> int:
        async with self._sessionmaker() as session:
            return await session.scalar(select(func.count()).select_from(FilingRow)) or 0

    async def transition(
        self, filing_id: int, new_status: FilingStatus, *, duplicate_of_id: int | None = None
    ) -> Filing:
        """Move a filing to `new_status` after its current stage succeeded (or it was classified).

        Raises InvalidTransitionError for edges not in ALLOWED_TRANSITIONS. Resets `attempts` and
        `last_error`, because those count failures of the stage the filing has just left.
        """
        if duplicate_of_id is not None:
            if new_status is not FilingStatus.SKIPPED:
                raise ValueError("duplicate_of_id only makes sense when moving to SKIPPED")
            if duplicate_of_id == filing_id:
                raise ValueError("a filing cannot be a duplicate of itself")

        async with self._sessionmaker.begin() as session:
            row = await self._get_filing_row(session, filing_id)
            check_transition(row.status, new_status)
            row.status = new_status
            row.attempts = 0
            row.last_error = None
            if duplicate_of_id is not None:
                row.duplicate_of_id = duplicate_of_id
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
            row.updated_at = utcnow()
            await session.flush()
            return Filing.model_validate(row)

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
            # New PDF bytes make any earlier extraction stale.
            row.text = None
            row.page_count = None
            row.extraction_method = None
            row.extracted_at = None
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

    async def save_transcript(self, transcript: ExtractedTranscript) -> None:
        """Attach extracted text to the filing's document. The document must already exist."""
        async with self._sessionmaker.begin() as session:
            row = await session.scalar(
                select(DocumentRow).where(DocumentRow.filing_id == transcript.filing_id)
            )
            if row is None:
                raise NotFoundError(f"no document for filing {transcript.filing_id}")
            row.text = transcript.text
            row.page_count = transcript.page_count
            row.extraction_method = transcript.method
            row.extracted_at = transcript.extracted_at

    async def get_transcript(self, filing_id: int) -> ExtractedTranscript | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(
                select(DocumentRow).where(DocumentRow.filing_id == filing_id)
            )
            if row is None or row.text is None:
                return None
            return ExtractedTranscript(
                filing_id=row.filing_id,
                text=row.text,
                page_count=row.page_count or 0,
                method=row.extraction_method,
                extracted_at=row.extracted_at,
            )

    # ------------------------------------------------------------------ summaries

    async def save_summary(self, summary: ConcallSummary) -> None:
        """Insert or replace the summary for a filing (replace = re-summarised, e.g. new prompt)."""
        async with self._sessionmaker.begin() as session:
            row = await session.scalar(
                select(SummaryRow).where(SummaryRow.filing_id == summary.filing_id)
            )
            if row is None:
                row = SummaryRow(filing_id=summary.filing_id)
                session.add(row)
            row.model = summary.model
            row.prompt_version = summary.prompt_version
            row.generated_at = summary.generated_at
            row.data = summary.model_dump(mode="json")

    async def get_summary(self, filing_id: int) -> ConcallSummary | None:
        async with self._sessionmaker() as session:
            row = await session.scalar(select(SummaryRow).where(SummaryRow.filing_id == filing_id))
            return ConcallSummary.model_validate(row.data) if row else None
