"""Shared domain models: the typed contract between ingest / extract / summarize / serve.

Stages never pass ORM rows or raw dicts to each other, only these pydantic models
(directly, or via the storage layer, which also speaks these models).
"""

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Self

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
    DUPLICATE = "DUPLICATE"  # same document as `duplicate_of_id` (e.g. its NSE/BSE twin)


# Statuses the pipeline still works on. Failures can only be recorded against these.
ACTIVE_STATUSES = frozenset(
    {FilingStatus.DISCOVERED, FilingStatus.DOWNLOADED, FilingStatus.EXTRACTED}
)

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
    FilingStatus.DOWNLOADED: frozenset({FilingStatus.EXTRACTED}) | _LATE_OUTCOMES,
    FilingStatus.EXTRACTED: frozenset({FilingStatus.SUMMARIZED}) | _LATE_OUTCOMES,
    FilingStatus.SUMMARIZED: frozenset(),
    FilingStatus.FAILED: frozenset({FilingStatus.DISCOVERED}),  # manual reset / requeue
    FilingStatus.SKIPPED: frozenset(),
    FilingStatus.AUDIO_ONLY: frozenset(),
    FilingStatus.DUPLICATE: frozenset(),
}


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
    # Set when status is DUPLICATE: the canonical filing this one is a copy of, and why.
    duplicate_of_id: int | None
    duplicate_reason: str | None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp


class FilingSource(BaseModel):
    """One place a transcript was published. A canonical filing lists itself + its duplicates."""

    filing_id: int
    exchange: Exchange
    exchange_announcement_id: str
    attachment_url: str | None
    announced_at: UtcTimestamp
    is_canonical: bool


# --------------------------------------------------------------------------- stage outputs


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


class ExtractionMethod(StrEnum):
    TEXT_LAYER = "text_layer"  # PDF had real text
    OCR = "ocr"  # scanned pages, text recovered with Tesseract
    MIXED = "mixed"  # some pages of each


class ExtractedTranscript(BaseModel):
    """Placeholder output of the extract stage; per-page detail and warnings come in that phase."""

    model_config = ConfigDict(from_attributes=True)

    filing_id: int
    text: str
    page_count: int = Field(ge=0)
    method: ExtractionMethod
    extracted_at: UtcTimestamp = Field(default_factory=utcnow)


class ConcallSummary(BaseModel):
    """Placeholder output of the summarize stage.

    The structured fields (financial highlights, guidance, Q&A themes, quotes with page refs, ...)
    are designed in the summarize phase. Storage keeps the whole model as one JSON blob, so adding
    fields later needs no schema change.
    """

    filing_id: int
    model: str
    prompt_version: str
    generated_at: UtcTimestamp = Field(default_factory=utcnow)
    markdown: str = ""
