"""Builders and fakes for tests. Override only the fields a test cares about."""

import json
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from concalliq.models import (
    CallDateSource,
    Classification,
    Company,
    ConcallSummary,
    DiscoveredFiling,
    Evidence,
    Exchange,
    ExtractedTranscript,
    ExtractionMethod,
    Filing,
    FilingStatus,
    KeyMetric,
    NotableQA,
    QuarterSource,
    RawAnnouncement,
    SegmentNote,
    SpeakerRole,
    SummaryMeta,
    SummaryPoint,
    SummarySource,
    TldrLine,
    Tone,
    TranscriptMetadata,
    Turn,
    VerificationStats,
    utcnow,
)
from concalliq.net.http import CircuitBreaker, HostRateLimiter, PoliteHttp

IST = timezone(timedelta(hours=5, minutes=30))
FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> Any:
    """A saved, real exchange API response from tests/fixtures/."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def pdf_bytes(tag: str = "transcript") -> bytes:
    """Tiny bytes that pass the PDF check; different tags give different SHA-256s."""
    return b"%PDF-1.7\n% " + tag.encode() + b"\n%%EOF\n"


def make_company(**overrides: object) -> Company:
    fields: dict[str, object] = {
        "name": "Infosys Ltd",
        "nse_symbol": "INFY",
        "bse_scrip_code": "500209",
        "isin": "INE009A01021",
        "sector": "IT Services",
    }
    fields.update(overrides)
    return Company.model_validate(fields)


def make_raw_announcement(company_id: int, **overrides: object) -> RawAnnouncement:
    fields: dict[str, object] = {
        "company_id": company_id,
        "exchange": Exchange.NSE,
        "exchange_code": "INFY",
        "exchange_announcement_id": "ANN-1",
        "subject": "Transcript of the earnings conference call for Q2 FY27",
        "category": "Analysts/Institutional Investor Meet/Con. Call Updates",
        "announced_at": datetime(2026, 10, 20, 18, 30, tzinfo=IST),
        "attachment_url": "https://example.invalid/transcript.pdf",
    }
    fields.update(overrides)
    return RawAnnouncement.model_validate(fields)


def make_discovered_filing(company_id: int, **overrides: object) -> DiscoveredFiling:
    fields: dict[str, object] = {
        **make_raw_announcement(company_id).model_dump(),
        "classification": Classification.TRANSCRIPT,
        "classification_reason": "test",
    }
    fields.update(overrides)
    return DiscoveredFiling.model_validate(fields)


def make_filing(**overrides: object) -> Filing:
    """An in-memory Filing (as if loaded from the DB) for pure-logic tests."""
    fields: dict[str, object] = {
        **make_discovered_filing(company_id=1).model_dump(),
        "id": 1,
        "status": FilingStatus.DOWNLOADED,
        "attempts": 0,
        "last_error": None,
        "canonical_id": None,
        "status_reason": None,
        "created_at": utcnow(),
        "updated_at": utcnow(),
    }
    fields.update(overrides)
    return Filing.model_validate(fields)


def make_transcript(filing_id: int | None = 1, **overrides: object) -> ExtractedTranscript:
    """A small but valid extraction result (Q2 FY27, a few turns)."""
    turns = [
        Turn(
            speaker="Moderator", role=SpeakerRole.MODERATOR, text="Ladies and gentlemen, welcome."
        ),
        Turn(speaker="Salil Parekh", role=SpeakerRole.MANAGEMENT, text="Thank you. Revenue grew."),
        Turn(
            speaker="Ankur Rudra",
            role=SpeakerRole.ANALYST,
            organization="JPMorgan",
            text="What about margins?",
        ),
    ]
    fields: dict[str, object] = {
        "filing_id": filing_id,
        "metadata": TranscriptMetadata(
            company_name="Infosys Ltd",
            call_date=date(2026, 10, 16),
            call_date_source=CallDateSource.TEXT,
            fiscal_year=2027,
            fiscal_quarter=2,
            quarter_source=QuarterSource.TEXT,
        ),
        "front_matter": "Infosys Limited Q2 FY27 Earnings Conference Call",
        "text": "Infosys Limited Q2 FY27 Earnings Conference Call\n\nModerator: Ladies and ...",
        "turns": turns,
        "page_count": 20,
        "char_count": 50_000,
        "method": ExtractionMethod.TEXT_LAYER,
    }
    fields.update(overrides)
    return ExtractedTranscript.model_validate(fields)


def make_summary(filing_id: int = 1, **overrides: object) -> ConcallSummary:
    """A small verified-looking summary (one item per section, a TL;DR line, tone)."""
    quote = Evidence(
        quote="Revenue for the quarter grew 8% year-on-year to ₹1,234 crore", speaker="Ravi Kumar"
    )
    fields: dict[str, object] = {
        "filing_id": filing_id,
        "company": "Acme Industries Limited",
        "scrip_code": "500209",
        "nse_symbol": "INFY",
        "quarter": "Q2 FY27",
        "call_date": date(2026, 10, 20),
        "source": "NSE",
        "source_url": "https://nsearchives.nseindia.in/corporate/ACME_transcript.pdf",
        "tldr": [TldrLine(text="Revenue grew 8% YoY to ₹1,234 crore.", based_on=["km1"])],
        "management_commentary": [
            SummaryPoint(id="mc1", text="Demand stayed strong in core markets.", evidence=[quote])
        ],
        "guidance": [
            SummaryPoint(id="g1", text="FY27 revenue growth of 10% to 12%.", evidence=[quote])
        ],
        "segment_performance": [
            SegmentNote(
                id="seg1", segment="Domestic", notes="Better operating leverage.", evidence=[quote]
            )
        ],
        "key_metrics": [
            KeyMetric(
                id="km1",
                metric="Revenue",
                value="₹1,234 crore",
                period="Q2 FY27",
                unit="₹ crore",
                context="up 8% YoY",
                evidence=[quote],
            )
        ],
        "notable_qa": [
            NotableQA(
                id="qa1",
                question="What drove margins?",
                answer="Lower input costs.",
                asked_by="Priya Shah (Example Securities)",
                evidence=[quote],
            )
        ],
        "risks": [
            SummaryPoint(id="r1", text="Export slowdown could weigh on volumes.", evidence=[quote])
        ],
        "sources": [
            SummarySource(
                kind="exchange_filing",
                exchange=Exchange.NSE,
                filing_id=filing_id,
                url="https://nsearchives.nseindia.in/corporate/ACME_transcript.pdf",
            ),
            SummarySource(
                kind="exchange_filing",
                exchange=Exchange.BSE,
                filing_id=filing_id + 1,
                url="https://www.bseindia.com/xml-data/corpfiling/AttachLive/x.pdf",
                note="duplicate",
            ),
        ],
        "tone": Tone(label="positive", score=0.4, rationale="Growth and margins improved."),
        "meta": SummaryMeta(
            model="fake-model",
            primary_model="fake-model",
            prompt_version="v1",
            chunk_count=2,
            llm_calls=3,
            generated_at=datetime(2026, 11, 26, 12, 0, tzinfo=IST),
            transcript_sha256="0" * 64,
            verification=VerificationStats(kept=8, dropped=1, flagged=0),
        ),
    }
    fields.update(overrides)
    return ConcallSummary.model_validate(fields)


class FakeSleep:
    """Records requested sleeps instead of waiting; optionally advances a FakeClock."""

    def __init__(self, clock: "FakeClock | None" = None) -> None:
        self.calls: list[float] = []
        self._clock = clock

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self._clock is not None:
            self._clock.now += seconds


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def make_http(
    *,
    max_attempts: int = 3,
    sleep: Callable[[float], Awaitable[None]] | None = None,
    breaker: CircuitBreaker | None = None,
) -> PoliteHttp:
    """A PoliteHttp with no rate-limit delay and no real sleeping (respx intercepts requests)."""
    return PoliteHttp(
        httpx.AsyncClient(),
        limiter=HostRateLimiter(0.0),
        breaker=breaker or CircuitBreaker(threshold=100, cooldown=1.0),
        max_attempts=max_attempts,
        sleep=sleep or FakeSleep(),
    )


class FakeExchangeClient:
    """Stands in for NseClient/BseClient in service tests: canned announcements and attachments."""

    def __init__(
        self,
        exchange: Exchange,
        announcements: list[RawAnnouncement] | None = None,
        attachments: dict[str, bytes | Exception] | None = None,
        fetch_error: Exception | None = None,
    ) -> None:
        self.exchange = exchange
        self.announcements = announcements or []
        self.attachments = attachments or {}
        self.fetch_error = fetch_error
        self.fetched_urls: list[str] = []

    async def fetch_announcements(
        self, start: date, end: date, company: Company
    ) -> list[RawAnnouncement]:
        if self.fetch_error is not None:
            raise self.fetch_error
        return [a for a in self.announcements if a.company_id == company.id]

    async def fetch_attachment(self, url: str) -> bytes:
        self.fetched_urls.append(url)
        value = self.attachments[url]
        if isinstance(value, Exception):
            raise value
        return value
