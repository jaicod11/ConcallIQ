"""Response models of the REST API and the WebSocket feed.

The summary itself is `models.ConcallSummary` (the assignment's field names plus evidence,
per-item `flags`, `meta.models_used`, `meta.verification`); API responses add what the UI
needs around it (its id, whether an upgrade to the primary model is queued, ...).
"""

from datetime import date
from typing import Any, Literal, Self

from pydantic import BaseModel, Field, model_validator

from concalliq.models import (
    Classification,
    ConcallSummary,
    DocumentSource,
    Exchange,
    ExchangePollStatus,
    FilingStatus,
    LLMBudgetStatus,
    TldrLine,
    Tone,
    UtcTimestamp,
)

# ---------------------------------------------------------------------- errors


class ErrorBody(BaseModel):
    code: str  # not_found / validation_error / bad_request / ...
    message: str
    details: Any = None


class ErrorResponse(BaseModel):
    """Every error the API returns has this shape: {"error": {"code", "message", "details"}}."""

    error: ErrorBody


# ---------------------------------------------------------------------- health


class BudgetOut(LLMBudgetStatus):
    resets_at_ist: str  # "13:30 IST on 27 Nov 2026"


class QueueOut(BaseModel):
    queued_companies: int
    running_companies: int


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]  # degraded: an exchange's last poll failed
    server_time: UtcTimestamp
    started_at: UtcTimestamp | None
    watcher_enabled: bool
    exchanges: list[ExchangePollStatus]
    queue: QueueOut
    filings_by_status: dict[FilingStatus, int]
    postponed_summaries: int  # EXTRACTED, waiting for the LLM (daily budget or an outage)
    pending_upgrades: int  # summaries queued to be redone with the primary model
    llm_budget: list[BudgetOut]


# ---------------------------------------------------------------------- companies & summaries


class UpgradeOut(BaseModel):
    """The summary will be redone with the primary model (a fallback model wrote it)."""

    due_at: UtcTimestamp
    due_at_ist: str
    reason: str


class SummaryResponse(ConcallSummary):
    """A full summary: everything in ConcallSummary, plus its id and upgrade state."""

    id: int  # the summary's id is its filing's id (one summary per filing)
    company_id: int
    filing_status: FilingStatus
    primary_model: str  # the model configured now (GEMINI_MODEL)
    # Not (only) written by primary_model, or an upgrade is queued: the UI's "fallback" badge.
    fallback: bool  # SUMMARIZED, or SUPERSEDED once a corrected upload replaced it
    upgrade_pending: bool
    upgrade: UpgradeOut | None = None


class VerificationCounts(BaseModel):
    kept: int
    dropped: int
    flagged: int


class SummaryItem(BaseModel):
    """A summary in a list: enough for a card; GET /api/summaries/{id} has the rest."""

    id: int
    company: str
    nse_symbol: str | None
    quarter: str | None
    call_date: date | None
    tone: Tone | None
    tldr: list[TldrLine]
    models_used: list[str]
    fallback: bool  # see SummaryResponse.fallback
    upgrade_pending: bool
    verification: VerificationCounts
    generated_at: UtcTimestamp


class LatestFilingOut(BaseModel):
    """A company's newest transcript filing: explains a company that has no summary yet."""

    id: int
    status: FilingStatus
    status_reason: str | None
    postponed: bool
    announced_at: UtcTimestamp


class CompanyOut(BaseModel):
    id: int
    name: str
    nse_symbol: str | None
    bse_scrip_code: str | None
    isin: str
    sector: str
    summary_count: int
    latest_summary_id: int | None = None
    latest_quarter: str | None = None
    last_call_date: date | None = None
    latest_tone: str | None = None  # positive / neutral / cautious / negative
    latest_fallback: bool = False  # its latest summary is a fallback model's (sidebar marker)
    # Its newest canonical transcript filing, e.g. SKIPPED "transcript only on company website"
    latest_filing: LatestFilingOut | None = None


# ---------------------------------------------------------------------- filings


class FilingOut(BaseModel):
    """One exchange announcement and where it is in the pipeline, with the reasons."""

    id: int
    company_id: int
    company: str
    nse_symbol: str | None
    exchange: Exchange
    exchange_announcement_id: str
    announced_at: UtcTimestamp
    subject: str
    classification: Classification
    classification_reason: str
    status: FilingStatus
    status_reason: str | None  # why: duplicate evidence, postponement, not a transcript, ...
    postponed: bool  # EXTRACTED and waiting for the LLM (budget / outage)
    attempts: int
    last_error: str | None
    canonical_id: int | None  # DUPLICATE / SUPERSEDED: the filing that represents it
    source_url: str | None  # the exchange attachment
    document_source: DocumentSource | None  # where the stored PDF came from
    document_url: str | None  # set when the PDF came from the company website
    has_summary: bool


# ---------------------------------------------------------------------- backfill


class BackfillRequest(BaseModel):
    company: str = Field(description="NSE symbol, BSE scrip code, ISIN or company id")
    quarters: int | None = Field(default=None, ge=1, le=12)
    days: int | None = Field(default=None, ge=1, le=730)

    @model_validator(mode="after")
    def _one_window(self) -> Self:
        if (self.quarters is None) == (self.days is None):
            raise ValueError("give exactly one of quarters or days")
        return self


class BackfillJob(BaseModel):
    job_id: str
    company: str
    start: date
    end: date
    status: Literal["running", "done", "failed"]
    created_at: UtcTimestamp
    finished_at: UtcTimestamp | None = None
    seen: int | None = None  # announcements fetched
    new: int | None = None  # newly stored
    errors: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------- WebSocket

EnvelopeType = Literal[
    "hello",
    "summary_ready",
    "summary_updated",
    "filing_detected",
    "filing_status_changed",
    "ping",
    "error",
]


class Envelope(BaseModel):
    """Every WebSocket message: {"type", "id", "ts", "data"} (see serve/websocket.py)."""

    type: EnvelopeType
    id: str
    ts: UtcTimestamp
    data: dict[str, Any] = Field(default_factory=dict)
