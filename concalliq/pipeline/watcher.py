"""The watcher: polls NSE and BSE for the watchlist and hands new transcripts to the worker.

Every poll asks for the last `lookback_days` (IST calendar), not just "since the last poll":
re-seeing an announcement is free (storing is idempotent), and a window means nothing is missed
between polls or after the service was down. One exchange (or company) failing never stops the
others; its error is logged and published. Each cycle ends with one heartbeat log line.
"""

import asyncio
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from concalliq.ingest import IngestReport, IngestService
from concalliq.logging import get_logger
from concalliq.models import Company, Exchange, ExchangePollStatus, FilingStatus, utcnow
from concalliq.pipeline.events import EventBus, FilingDetected, PipelineError
from concalliq.pipeline.worker import Worker
from concalliq.timeutils import ist_today

log = get_logger(__name__)

# The longest date range asked for in one request. NSE and BSE answered 60-day ranges in full
# when checked live (Nov 2026); longer backfills are split into slices of this size.
MAX_WINDOW_DAYS = 60


@dataclass
class PollReport:
    seen: int = 0  # announcements fetched (new and already known)
    new: int = 0
    queued: int = 0  # new transcripts handed to the worker (via their company's job)
    errors: list[str] = field(default_factory=list)


class Watcher:
    def __init__(
        self,
        ingest: IngestService,
        worker: Worker,
        bus: EventBus,
        companies: Sequence[Company],
        *,
        interval_seconds: float = 120.0,
        jitter_fraction: float = 0.1,
        lookback_days: int = 3,
        today: Callable[[], date] = ist_today,
        uniform: Callable[[float, float], float] = random.uniform,
        exchanges: Sequence[Exchange] = (Exchange.NSE, Exchange.BSE),
    ) -> None:
        self._ingest = ingest
        self._worker = worker
        self._bus = bus
        self._companies = list(companies)
        self._interval = interval_seconds
        self._jitter = jitter_fraction
        self._lookback_days = lookback_days
        self._today = today
        self._uniform = uniform
        self.exchange_status = {e: ExchangePollStatus(exchange=e) for e in exchanges}
        # One poll at a time: a backfill started from the API must not store the same
        # announcement at the same moment as the regular poll.
        self._lock = asyncio.Lock()

    def next_wait(self) -> float:
        """Seconds until the next poll: the interval +/- the jitter fraction."""
        spread = self._interval * self._jitter
        return self._interval + self._uniform(-spread, spread)

    async def poll_once(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        companies: Sequence[Company] | None = None,
    ) -> PollReport:
        """One poll of both exchanges, by default over the lookback window ending today."""
        end = end or self._today()
        start = start or end - timedelta(days=self._lookback_days)
        poll = PollReport()
        async with self._lock:
            started = utcnow()
            errors: dict[Exchange, str] = {}
            for company in companies or self._companies:
                for slice_start, slice_end in date_slices(start, end, MAX_WINDOW_DAYS):
                    report = IngestReport()
                    await self._ingest.discover(company, slice_start, slice_end, report)
                    self._take(company, report, poll)
                    errors.update(dict(report.fetch_errors))
            self._record_exchanges(started, errors)
        log.info(
            "poll_cycle",
            seen=poll.seen,
            new=poll.new,
            queued=poll.queued,
            errors=len(poll.errors),
            window=f"{start}..{end}",
        )
        return poll

    def _record_exchanges(self, started: datetime, errors: dict[Exchange, str]) -> None:
        """Per exchange: when it was last polled, last fully worked, and the last error."""
        for exchange, status in self.exchange_status.items():
            error = errors.get(exchange)
            self.exchange_status[exchange] = status.model_copy(
                update={
                    "last_poll_at": started,
                    "last_success_at": status.last_success_at if error else started,
                    "last_error": error,
                }
            )

    def _take(self, company: Company, report: IngestReport, poll: PollReport) -> None:
        poll.seen += report.seen
        poll.new += len(report.new_filings)
        for filing in report.new_filings:
            self._bus.publish(
                FilingDetected(
                    filing_id=filing.id,
                    company_id=company.id,
                    company=company.name,
                    exchange=filing.exchange,
                    subject=filing.subject,
                    classification=filing.classification,
                    status=filing.status,
                    announced_at=filing.announced_at,
                )
            )
            if filing.status is FilingStatus.DISCOVERED:
                poll.queued += 1
                self._worker.enqueue(filing.company_id)  # its company's job picks it up
        for error in report.failures:  # e.g. "NSE Infosys Ltd: could not fetch ...: HTTP 503"
            poll.errors.append(error)
            self._bus.publish(
                PipelineError(
                    stage="watch", error=error, company_id=company.id, company=company.name
                )
            )


def date_slices(start: date, end: date, max_days: int) -> list[tuple[date, date]]:
    """[start, end] (inclusive) as consecutive ranges of at most `max_days` days."""
    slices = []
    cursor = start
    while cursor <= end:
        slice_end = min(cursor + timedelta(days=max_days - 1), end)
        slices.append((cursor, slice_end))
        cursor = slice_end + timedelta(days=1)
    return slices
