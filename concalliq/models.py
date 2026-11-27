"""Shared domain models: the typed contract between ingest / extract / summarize / serve.

Stages never pass ORM rows or raw dicts to each other, only these pydantic models
(directly, or via the storage layer, which also speaks these models).
"""

import re
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


def utcnow() -> datetime:
    """Timezone-aware 'now' in UTC."""
    return datetime.now(UTC)


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


# Every timestamp in these models must carry a timezone and is normalised to UTC on the way in.
# WHY: exchanges report IST, the DB stores UTC. With one convention everywhere (models, DB, API,
# logs), two equal instants always look equal; convert to IST only when displaying.
UtcTimestamp = Annotated[AwareDatetime, AfterValidator(_to_utc)]


class Exchange(StrEnum):
    NSE = "NSE"
    BSE = "BSE"


# --------------------------------------------------------------------------- companies

_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_BSE_CODE_RE = re.compile(r"^[0-9]{6}$")


def isin_check_digit_ok(isin: str) -> bool:
    """Validate the ISIN's last digit (ISO 6166: letters -> numbers, then the Luhn algorithm).

    WHY: the watchlist is typed by hand. A mistyped ISIN would silently match no filings;
    the check digit catches almost every single-character typo at load time.
    """
    # Letters become two-digit numbers (A=10 ... Z=35); int(c, 36) does exactly that.
    digits = "".join(str(int(char, 36)) for char in isin[:-1])
    total = 0
    # Luhn: walking from the right, double every other digit starting with the rightmost one.
    for position, char in enumerate(reversed(digits)):
        value = int(char) * 2 if position % 2 == 0 else int(char)
        total += value // 10 + value % 10
    return (10 - total % 10) % 10 == int(isin[-1])


class Company(BaseModel):
    """A listed company we watch. `id` is None until the storage layer has saved it."""

    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: int | None = None
    name: str = Field(min_length=1)
    nse_symbol: str | None = None
    bse_scrip_code: str | None = None
    isin: str
    sector: str = Field(min_length=1)

    @field_validator("nse_symbol", "isin", mode="before")
    @classmethod
    def _normalise_code(cls, value: object) -> object:
        """Exchange codes are upper-case; tolerate stray whitespace / lower-case in the YAML."""
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("bse_scrip_code", mode="before")
    @classmethod
    def _bse_code_as_string(cls, value: object) -> object:
        """YAML reads `500180` as an int; scrip codes are identifiers, so keep them as strings."""
        return str(value).strip() if isinstance(value, int | str) else value

    @field_validator("isin")
    @classmethod
    def _valid_isin(cls, value: str) -> str:
        if not _ISIN_RE.fullmatch(value):
            raise ValueError(f"ISIN {value!r} must be 2 letters + 9 alphanumerics + 1 digit")
        if not isin_check_digit_ok(value):
            raise ValueError(f"ISIN {value!r} has an invalid check digit (typo?)")
        return value

    @field_validator("bse_scrip_code")
    @classmethod
    def _valid_bse_code(cls, value: str | None) -> str | None:
        if value is not None and not _BSE_CODE_RE.fullmatch(value):
            raise ValueError(f"BSE scrip code {value!r} must be exactly 6 digits")
        return value

    @model_validator(mode="after")
    def _listed_somewhere(self) -> Self:
        if not self.nse_symbol and not self.bse_scrip_code:
            raise ValueError(f"{self.name}: needs at least one of nse_symbol / bse_scrip_code")
        return self


# --------------------------------------------------------------------------- filing lifecycle


class FilingStatus(StrEnum):
    """Lifecycle of one exchange announcement.

    Forward path: DISCOVERED -> DOWNLOADED -> EXTRACTED -> SUMMARIZED.
    The status always means "the last stage that *succeeded*". A failed attempt does not
    change it (it bumps `attempts` / sets `last_error` so the next poll retries the same
    stage); only after MAX_ATTEMPTS consecutive failures does the filing become FAILED.
    """

    DISCOVERED = "DISCOVERED"
    DOWNLOADED = "DOWNLOADED"
    EXTRACTED = "EXTRACTED"
    SUMMARIZED = "SUMMARIZED"
    FAILED = "FAILED"  # gave up after MAX_ATTEMPTS; manual reset puts it back to DISCOVERED
    SKIPPED = "SKIPPED"  # not a transcript / irrelevant announcement
    AUDIO_ONLY = "AUDIO_ONLY"  # only an audio/video recording link, no transcript text (yet)
    DUPLICATE = "DUPLICATE"  # same document as `canonical_id` (e.g. its NSE/BSE twin)
    # An earlier announcement of the same call replaced by a later one (`canonical_id`): an
    # older upload on the same exchange, or an audio-only announcement once its transcript is in.
    SUPERSEDED = "SUPERSEDED"


# Statuses the pipeline still works on. Failures can only be recorded against these.
ACTIVE_STATUSES = frozenset(
    {FilingStatus.DISCOVERED, FilingStatus.DOWNLOADED, FilingStatus.EXTRACTED}
)

# A filing points at a canonical filing (`canonical_id`) exactly when it is in one of these.
NON_CANONICAL_STATUSES = frozenset({FilingStatus.DUPLICATE, FilingStatus.SUPERSEDED})

# From every active stage a filing may still turn out to be irrelevant, audio-only or a
# duplicate, because we sometimes only learn that late: a duplicate can be spotted by
# metadata before download, by PDF hash after download, or by quarter after extraction.
_LATE_OUTCOMES = frozenset(
    {
        FilingStatus.SKIPPED,
        FilingStatus.AUDIO_ONLY,
        FilingStatus.DUPLICATE,
        FilingStatus.FAILED,
    }
)

ALLOWED_TRANSITIONS: dict[FilingStatus, frozenset[FilingStatus]] = {
    FilingStatus.DISCOVERED: frozenset({FilingStatus.DOWNLOADED}) | _LATE_OUTCOMES,
    # SUPERSEDED needs the quarter, so it is only possible once a PDF exists (from DOWNLOADED on).
    FilingStatus.DOWNLOADED: frozenset({FilingStatus.EXTRACTED, FilingStatus.SUPERSEDED})
    | _LATE_OUTCOMES,
    FilingStatus.EXTRACTED: frozenset({FilingStatus.SUMMARIZED, FilingStatus.SUPERSEDED})
    | _LATE_OUTCOMES,
    # A corrected re-upload can arrive after the old version was summarised; the new one wins.
    FilingStatus.SUMMARIZED: frozenset({FilingStatus.SUPERSEDED}),
    FilingStatus.FAILED: frozenset({FilingStatus.DISCOVERED}),  # manual reset / requeue
    FilingStatus.SKIPPED: frozenset(),
    # When the call's transcript is filed (and extracted), the audio-only announcement points
    # at it, so the summary can list the recording as one of the call's sources.
    FilingStatus.AUDIO_ONLY: frozenset({FilingStatus.SUPERSEDED}),
    # A copy goes back in the queue if the filing it duplicated turns out SKIPPED or FAILED,
    # so a real transcript is never lost behind a bad copy (see Repository._promote_next_copy).
    FilingStatus.DUPLICATE: frozenset({FilingStatus.DISCOVERED}),
    FilingStatus.SUPERSEDED: frozenset(),
}

# A canonical filing ending in one of these hands its role to its next DUPLICATE copy.
LOST_STATUSES = frozenset({FilingStatus.SKIPPED, FilingStatus.FAILED})


class InvalidTransitionError(ValueError):
    """Raised when code tries to move a filing along an edge that isn't in ALLOWED_TRANSITIONS."""


def check_transition(current: FilingStatus, new: FilingStatus) -> None:
    """Raise InvalidTransitionError unless `current -> new` is an allowed edge."""
    if new not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransitionError(f"cannot move filing from {current} to {new}")


# --------------------------------------------------------------------------- filings


class RawAnnouncement(BaseModel):
    """One exchange announcement, normalised so NSE and BSE look the same to the rest of the app."""

    model_config = ConfigDict(from_attributes=True)

    company_id: int
    exchange: Exchange
    # The company's code on that exchange: NSE symbol ("INFY") or BSE scrip code ("500209").
    exchange_code: str
    # The exchange's own id for the announcement. Together with `exchange` it is the dedupe key,
    # so re-polling the same announcement never creates a second row.
    exchange_announcement_id: str = Field(min_length=1)
    subject: str
    description: str | None = None
    category: str | None = None
    subcategory: str | None = None
    # Exchanges publish IST; parsers attach IST and UtcTimestamp keeps the same instant as UTC.
    announced_at: UtcTimestamp
    attachment_url: str | None = None
    xbrl_url: str | None = None
    # The untouched record from the exchange, kept for debugging and for fields we don't model.
    raw: dict[str, Any] = Field(default_factory=dict)


class Classification(StrEnum):
    TRANSCRIPT = "TRANSCRIPT"  # an earnings/analyst call transcript: process it
    AUDIO_ONLY = "AUDIO_ONLY"  # recording link only, no transcript yet
    NOT_RELEVANT = "NOT_RELEVANT"  # anything else (intimations, results, presentations, ...)


class DiscoveredFiling(RawAnnouncement):
    """An announcement plus the classifier's decision, ready to be stored."""

    classification: Classification
    # Human-readable "why", stored so every decision can be audited later.
    classification_reason: str


def initial_status(classification: Classification) -> FilingStatus:
    """Only transcripts enter the pipeline; other announcements are stored already finished."""
    return {
        Classification.TRANSCRIPT: FilingStatus.DISCOVERED,
        Classification.AUDIO_ONLY: FilingStatus.AUDIO_ONLY,
        Classification.NOT_RELEVANT: FilingStatus.SKIPPED,
    }[classification]


class Filing(DiscoveredFiling):
    """A filing as stored, including the lifecycle fields that only the storage layer sets."""

    id: int
    status: FilingStatus
    # Consecutive failed tries at the *current* stage; reset to 0 whenever the status moves on.
    attempts: int
    last_error: str | None
    # Set when status is DUPLICATE or SUPERSEDED: the canonical filing that represents this
    # transcript (always the canonical one itself, never a chain).
    canonical_id: int | None
    # Why the filing is in its current status, when that isn't obvious: duplicate/superseded
    # evidence, or why an "extracted" PDF turned out not to be a transcript.
    status_reason: str | None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp


class FilingSource(BaseModel):
    """One place a transcript was published: the canonical filing, its duplicates, and older
    uploads it superseded. Summaries list all of them."""

    filing_id: int
    exchange: Exchange
    exchange_announcement_id: str
    attachment_url: str | None
    announced_at: UtcTimestamp
    status: FilingStatus
    is_canonical: bool
    classification: Classification = Classification.TRANSCRIPT


# --------------------------------------------------------------------------- stage outputs


class DocumentSource(StrEnum):
    EXCHANGE = "exchange"  # the PDF attached to the NSE/BSE announcement
    COMPANY_WEBSITE = "company_website"  # linked from a cover letter that was the attachment


class Document(BaseModel):
    """A downloaded transcript PDF on disk."""

    model_config = ConfigDict(from_attributes=True)

    filing_id: int
    # Relative to DATA_DIR, so the data folder can move (e.g. Docker volume) without breaking rows.
    path: str
    # Content hash: the same PDF filed on both NSE and BSE has the same sha256.
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)
    downloaded_at: UtcTimestamp = Field(default_factory=utcnow)
    # Where the PDF came from. For COMPANY_WEBSITE, source_url is the company page/PDF; the
    # exchange announcement's own URL stays on the filing (Filing.attachment_url).
    source: DocumentSource = DocumentSource.EXCHANGE
    source_url: str | None = None


class ExtractionMethod(StrEnum):
    TEXT_LAYER = "text_layer"  # PDF had real text
    OCR = "ocr"  # little/no text layer, so pages were rendered and read with Tesseract


class SpeakerRole(StrEnum):
    MODERATOR = "moderator"  # conference-call operator / host
    MANAGEMENT = "management"  # company representatives
    ANALYST = "analyst"  # questioners: analysts, investors, journalists on media calls
    UNKNOWN = "unknown"


class CallSession(StrEnum):
    """Which call a turn belongs to. One PDF can hold two (Infosys, ICICI Bank: media call +
    earnings call). Summaries use the earnings call as the main content."""

    EARNINGS_CALL = "earnings_call"  # with analysts and investors
    MEDIA_CALL = "media_call"  # press conference with journalists
    UNKNOWN = "unknown"


class Turn(BaseModel):
    """One uninterrupted stretch of speech. `text` is the speaker's words, unchanged."""

    speaker: str
    role: SpeakerRole
    organization: str | None = None  # analyst's firm / journalist's outlet, when known
    session: CallSession = CallSession.UNKNOWN
    text: str


class CallDateSource(StrEnum):
    TEXT = "text"  # stated in the transcript
    ANNOUNCEMENT_DATE = "announcement_date"  # not found; the exchange filing date is used


class QuarterSource(StrEnum):
    TEXT = "text"  # stated in the transcript ("Q2 FY27", "quarter ended September 30, 2026")
    CALL_DATE = "call_date"  # inferred: the last fiscal quarter that ended before the call
    ANNOUNCEMENT_DATE = "announcement_date"  # inferred the same way from the filing date


class TranscriptMetadata(BaseModel):
    company_name: str | None = None
    call_date: date | None = None
    call_date_source: CallDateSource | None = None
    fiscal_year: int | None = None  # Indian FY named by its end year: FY2027 = Apr 2026-Mar 2027
    fiscal_quarter: int | None = Field(default=None, ge=1, le=4)
    quarter_source: QuarterSource | None = None

    @property
    def quarter_label(self) -> str | None:
        """'Q2 FY27', or None if the quarter is unknown."""
        if self.fiscal_year is None or self.fiscal_quarter is None:
            return None
        return f"Q{self.fiscal_quarter} FY{self.fiscal_year % 100:02d}"


class ExtractedTranscript(BaseModel):
    """Output of the extract stage: clean text split into speaker turns, plus metadata.

    Cleaning removes layout noise only (headers, footers, page numbers, broken line wraps);
    the words themselves are never rewritten.
    """

    filing_id: int | None = None  # None when extracting a loose PDF from the CLI
    metadata: TranscriptMetadata
    # Cover letter, title page, participants list, disclaimer: everything before the first turn.
    front_matter: str
    text: str  # the full clean text: front matter + body
    turns: list[Turn]
    page_count: int = Field(ge=0)
    char_count: int = Field(ge=0)
    method: ExtractionMethod
    warnings: list[str] = Field(default_factory=list)
    extracted_at: UtcTimestamp = Field(default_factory=utcnow)


# --------------------------------------------------------------------------- summaries
#
# The assignment's schema, field names unchanged so its consumers still work:
#   company, scrip_code, nse_symbol, quarter, call_date, source, source_url, tldr[],
#   management_commentary[], guidance[], segment_performance[{segment, notes}],
#   key_metrics[{metric, value, context}], notable_qa[{question, answer, asked_by}], risks[]
# Extensions: every item carries `evidence` (verbatim quotes + speaker, checked against the
# transcript in code), key metrics also get `period` and `unit`, plus `sources`, `tone`, `meta`.
# Items have an `id` so TL;DR lines can say which items they are based on.


class Evidence(BaseModel):
    quote: str  # verbatim from the transcript
    speaker: str = ""


# Set by the grounding check (never by the LLM): why a kept item is not fully backed by its
# quotes, e.g. "term 'NIM' not in its evidence". Shown with a marker in the Markdown.
Flags = Annotated[list[str], Field(default_factory=list)]


class SummaryPoint(BaseModel):
    """An item of management_commentary, guidance or risks."""

    id: str = ""
    text: str
    evidence: list[Evidence] = Field(default_factory=list)
    flags: Flags


class SegmentNote(BaseModel):
    id: str = ""
    segment: str
    notes: str
    evidence: list[Evidence] = Field(default_factory=list)
    flags: Flags


class KeyMetric(BaseModel):
    id: str = ""
    metric: str
    value: str  # exactly as spoken, e.g. "₹25,339 crore", "4.18%", "40 bps"
    context: str = ""
    period: str = ""  # e.g. "Q2 FY27", "H1 FY27"; empty if not stated
    unit: str = ""
    evidence: list[Evidence] = Field(default_factory=list)
    flags: Flags


class NotableQA(BaseModel):
    id: str = ""
    question: str
    answer: str
    asked_by: str = ""  # "Name (Firm)", or "Name (Outlet)" for a journalist
    session: CallSession = CallSession.EARNINGS_CALL
    evidence: list[Evidence] = Field(default_factory=list)
    flags: Flags


class TldrLine(BaseModel):
    """A TL;DR line, written only from other items: `based_on` lists their ids."""

    text: str
    based_on: list[str] = Field(default_factory=list)
    flags: Flags


ToneLabel = Literal["positive", "neutral", "cautious", "negative"]


class Tone(BaseModel):
    label: ToneLabel
    score: float = Field(ge=-1, le=1)  # -1 very negative ... 1 very positive
    rationale: str = ""


class SummarySource(BaseModel):
    """Where the transcript was published: each exchange filing, plus a company-website PDF."""

    kind: Literal["exchange_filing", "company_website"]
    exchange: Exchange | None = None
    url: str | None = None
    filing_id: int | None = None
    note: str = ""  # e.g. "duplicate", "superseded older upload", "linked from BSE filing"


class VerificationIssue(BaseModel):
    section: str
    item: str  # the item's text (shortened)
    reason: str


class VerificationStats(BaseModel):
    """What the grounding check did. Dropped items are not in the summary; flagged ones are,
    with a note (e.g. a fuzzy rather than exact quote match)."""

    kept: int = 0
    dropped: int = 0
    flagged: int = 0
    dropped_items: list[VerificationIssue] = Field(default_factory=list)
    flagged_items: list[VerificationIssue] = Field(default_factory=list)


class TokenUsage(BaseModel):
    prompt: int = 0
    output: int = 0
    thinking: int = 0
    total: int = 0

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            prompt=self.prompt + other.prompt,
            output=self.output + other.output,
            thinking=self.thinking + other.thinking,
            total=self.total + other.total,
        )


class LLMCallRecord(BaseModel):
    """One LLM call made for a summary (cache hits included, with zero tokens)."""

    step: str  # map / reduce
    model: str  # the model that actually answered
    cached: bool = False
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    fallback_reason: str = ""  # why the models before it were passed over, if any


class SummaryMeta(BaseModel):
    # The model that wrote the summary: the one that answered its last step (the reduce).
    # Every model that answered is in `models_used` (a fallback can mix models in one summary).
    model: str
    # The configured primary model (GEMINI_MODEL) when it was written. A summary that any other
    # model wrote (part of) is a fallback summary.
    primary_model: str
    prompt_version: str
    chunk_count: int
    llm_calls: int  # calls actually sent to the API (cache hits not counted)
    cached_calls: int = 0
    generated_at: UtcTimestamp = Field(default_factory=utcnow)
    transcript_sha256: str  # of the cleaned text the evidence was checked against
    verification: VerificationStats = Field(default_factory=VerificationStats)
    tokens: TokenUsage = Field(default_factory=TokenUsage)
    thinking_levels: dict[str, str] = Field(default_factory=dict)  # per step: map / reduce
    duration_seconds: float = 0.0  # wall-clock time to build the summary (LLM calls dominate)
    # Every model that answered, in order of first use.
    models_used: list[str] = Field(default_factory=list)
    calls: list[LLMCallRecord] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _read_older_meta(cls, data: Any) -> Any:
        """Summaries written before 27 Nov 2026 have no `primary_model`: their `model` held the
        configured primary, not the model that wrote them. Read them the current way: the
        writer is the model of their last call (else the last one in models_used)."""
        if not isinstance(data, dict) or "primary_model" in data:
            return data
        calls = data.get("calls") or []
        last = calls[-1] if calls else None
        writer = last.get("model") if isinstance(last, dict) else getattr(last, "model", None)
        writer = writer or (data.get("models_used") or [None])[-1] or data.get("model")
        return {**data, "primary_model": data.get("model"), "model": writer}


class SummaryUpgrade(BaseModel):
    """A summary written (partly) by a fallback model, queued to be redone with the primary
    model once that is expected to answer again (e.g. when its daily quota resets)."""

    model_config = ConfigDict(from_attributes=True)

    filing_id: int
    due_at: UtcTimestamp
    reason: str


class LLMUsage(BaseModel):
    """Requests sent to one model on one quota day (a day in US Pacific time, when Gemini's
    free-tier quotas reset). Failed requests count too: the free tier counts them."""

    model_config = ConfigDict(from_attributes=True)

    model: str
    quota_day: date
    ok_calls: int = 0
    failed_calls: int = 0
    exhausted: bool = False  # Gemini said the daily quota is spent (a long-delay 429)

    @property
    def calls(self) -> int:
        return self.ok_calls + self.failed_calls


class LLMBudgetStatus(BaseModel):
    """One model's daily request budget right now (for `summarize --plan` and /api/health)."""

    model: str
    quota_day: date
    limit: int  # requests per quota day (free tier: 20)
    reserve: int  # kept back for retries: not planned for new summaries
    used: int  # ok + failed so far today (= limit once Gemini said the quota is spent)
    failed: int
    remaining: int  # limit - used: requests that may still be sent today
    plannable: int  # remaining - reserve: what new summaries may be planned with
    resets_at: UtcTimestamp


class ExchangePollStatus(BaseModel):
    """How polling one exchange went lately (for the health endpoint)."""

    exchange: Exchange
    last_poll_at: UtcTimestamp | None = None  # last time it was asked
    last_success_at: UtcTimestamp | None = None  # last time every company's request worked
    last_error: str | None = None  # from the last poll, if one of its requests failed


class PipelineStatus(BaseModel):
    """A snapshot of the running pipeline: the contract with the serve stage's /api/health."""

    started_at: UtcTimestamp | None
    watcher_enabled: bool
    exchanges: list[ExchangePollStatus]
    queued_companies: int  # jobs waiting for a worker
    running_companies: int  # jobs being worked on
    filings_by_status: dict[FilingStatus, int]
    postponed_summaries: int  # EXTRACTED, waiting for the LLM (budget or outage)
    pending_upgrades: int  # summaries queued to be redone with the primary model
    llm_budget: list[LLMBudgetStatus]


class ConcallSummary(BaseModel):
    filing_id: int
    company: str
    scrip_code: str | None = None  # BSE
    nse_symbol: str | None = None
    quarter: str | None = None  # "Q2 FY27"
    call_date: date | None = None
    source: str  # "NSE", "BSE", or "company_website (linked from BSE filing)"
    source_url: str | None = None
    tldr: list[TldrLine] = Field(default_factory=list)
    management_commentary: list[SummaryPoint] = Field(default_factory=list)
    guidance: list[SummaryPoint] = Field(default_factory=list)
    segment_performance: list[SegmentNote] = Field(default_factory=list)
    key_metrics: list[KeyMetric] = Field(default_factory=list)
    notable_qa: list[NotableQA] = Field(default_factory=list)
    risks: list[SummaryPoint] = Field(default_factory=list)
    sources: list[SummarySource] = Field(default_factory=list)
    tone: Tone | None = None
    meta: SummaryMeta
