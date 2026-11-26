"""SQLAlchemy ORM tables. Only the storage package imports these; stages use concalliq.models."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from concalliq.models import Classification, Exchange, ExtractionMethod, FilingStatus, utcnow


class UTCDateTime(TypeDecorator[datetime]):
    """Store datetimes as UTC and always hand them back timezone-aware.

    WHY: SQLite has no timezone-aware datetime type. SQLAlchemy stores the value as text and reads
    it back *naive*, losing the offset. Exchange timestamps are IST (+05:30), so we convert to UTC
    on the way in and re-attach UTC on the way out. Otherwise times would be silently off by 5.5 h.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime given to the database; use a timezone-aware value")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value is not None else None


class Base(DeclarativeBase):
    pass


class CompanyRow(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # ISIN is the exchange-neutral identifier (same on NSE and BSE). We still use a surrogate `id`
    # because an ISIN can change after corporate actions such as a stock split.
    isin: Mapped[str] = mapped_column(String(12), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    nse_symbol: Mapped[str | None] = mapped_column(String(20), unique=True)
    bse_scrip_code: Mapped[str | None] = mapped_column(String(6), unique=True)
    sector: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class FilingRow(Base):
    __tablename__ = "filings"
    # One row per exchange announcement. Re-polling the same announcement must not insert twice.
    __table_args__ = (UniqueConstraint("exchange", "exchange_announcement_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    exchange: Mapped[Exchange] = mapped_column(Enum(Exchange, native_enum=False, length=10))
    exchange_code: Mapped[str] = mapped_column(String(20))
    exchange_announcement_id: Mapped[str] = mapped_column(String(100))
    subject: Mapped[str] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(200))
    subcategory: Mapped[str | None] = mapped_column(String(200))
    announced_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    attachment_url: Mapped[str | None] = mapped_column(Text)
    xbrl_url: Mapped[str | None] = mapped_column(Text)
    raw: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    classification: Mapped[Classification] = mapped_column(
        Enum(Classification, native_enum=False, length=20)
    )
    classification_reason: Mapped[str] = mapped_column(Text)

    # Indexed because the pipeline's main query is "give me filings in status X".
    status: Mapped[FilingStatus] = mapped_column(
        Enum(FilingStatus, native_enum=False, length=20),
        default=FilingStatus.DISCOVERED,
        index=True,
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    duplicate_of_id: Mapped[int | None] = mapped_column(ForeignKey("filings.id"), index=True)
    duplicate_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class DocumentRow(Base):
    """The downloaded PDF for a filing, plus its extracted text once the extract stage has run."""

    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("filings.id"), unique=True)
    path: Mapped[str] = mapped_column(Text)
    # Unique: identical PDF bytes (e.g. the NSE and BSE copies) must never be processed twice.
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    downloaded_at: Mapped[datetime] = mapped_column(UTCDateTime)

    # Filled in by the extract stage; NULL until then.
    text: Mapped[str | None] = mapped_column(Text)
    page_count: Mapped[int | None] = mapped_column(Integer)
    extraction_method: Mapped[ExtractionMethod | None] = mapped_column(
        Enum(ExtractionMethod, native_enum=False, length=20)
    )
    extracted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class SummaryRow(Base):
    __tablename__ = "summaries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filing_id: Mapped[int] = mapped_column(ForeignKey("filings.id"), unique=True)
    model: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str] = mapped_column(String(50))
    generated_at: Mapped[datetime] = mapped_column(UTCDateTime)
    # The full ConcallSummary as JSON, so its fields can evolve without a schema change.
    data: Mapped[dict[str, Any]] = mapped_column(JSON)
