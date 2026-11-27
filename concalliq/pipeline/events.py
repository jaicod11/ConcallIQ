"""In-process publish/subscribe for pipeline events (the WebSocket layer subscribes in Phase 5).

Every subscriber gets its own bounded asyncio queue. Publishing never waits: if a subscriber
is slow and its queue is full, its oldest event is dropped (with a warning), so one slow
client can never hold up the pipeline or the other subscribers.

Events are pydantic models with an `id`, a `type`, a UTC `timestamp` and a typed `payload`
(each payload carries `company_id`, so a subscriber can filter by company):
  filing_detected        a new announcement was stored (any classification)
  filing_status_changed  a filing moved to another status (with the reason, if any)
  summary_ready          a filing was summarised for the first time
  summary_updated        its summary was replaced (e.g. redone with the primary model)
  pipeline_error         a step failed (it is retried with backoff) or an exchange was down
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from concalliq.logging import get_logger
from concalliq.models import Classification, Exchange, FilingStatus, UtcTimestamp, utcnow

log = get_logger(__name__)


class EventType(StrEnum):
    FILING_DETECTED = "filing_detected"
    FILING_STATUS_CHANGED = "filing_status_changed"
    SUMMARY_READY = "summary_ready"
    SUMMARY_UPDATED = "summary_updated"
    PIPELINE_ERROR = "pipeline_error"


class FilingDetected(BaseModel):
    filing_id: int
    company_id: int | None = None
    company: str
    exchange: Exchange
    subject: str
    classification: Classification
    status: FilingStatus
    announced_at: datetime


class FilingStatusChanged(BaseModel):
    filing_id: int
    company_id: int | None = None
    company: str
    old_status: FilingStatus | None  # None: the filing was not there before this step
    new_status: FilingStatus
    reason: str | None = None


class SummaryReady(BaseModel):
    filing_id: int
    company_id: int | None = None
    company: str
    quarter: str | None
    models_used: list[str] = Field(default_factory=list)


class SummaryUpdated(SummaryReady):
    reason: str = ""


class PipelineError(BaseModel):
    stage: str  # watch / download / extract / summarize / upgrade
    error: str
    filing_id: int | None = None
    company_id: int | None = None
    company: str | None = None


Payload = FilingDetected | FilingStatusChanged | SummaryReady | SummaryUpdated | PipelineError

# SummaryUpdated before SummaryReady: it is a subclass, so isinstance() must test it first.
_TYPES: list[tuple[type[BaseModel], EventType]] = [
    (FilingDetected, EventType.FILING_DETECTED),
    (FilingStatusChanged, EventType.FILING_STATUS_CHANGED),
    (SummaryUpdated, EventType.SUMMARY_UPDATED),
    (SummaryReady, EventType.SUMMARY_READY),
    (PipelineError, EventType.PIPELINE_ERROR),
]


class Event(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)  # for clients to de-duplicate
    type: EventType
    timestamp: UtcTimestamp = Field(default_factory=utcnow)
    payload: Payload

    @classmethod
    def of(cls, payload: Payload) -> "Event":
        """An event of the type that matches the payload."""
        event_type = next(t for kind, t in _TYPES if isinstance(payload, kind))
        return cls(type=event_type, payload=payload)


class Subscription:
    """One subscriber's queue. Read with `await get()` or `async for event in subscription`."""

    def __init__(self, bus: "EventBus", name: str, max_size: int) -> None:
        self.name = name
        self.dropped = 0  # events lost because this subscriber fell behind
        self._bus = bus
        self._queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=max_size)

    async def get(self) -> Event:
        return await self._queue.get()

    def get_nowait(self) -> Event | None:
        """The next event if one is waiting, else None."""
        try:
            return self._queue.get_nowait()
        except asyncio.QueueEmpty:
            return None

    def pending(self) -> list[Event]:
        """Take every event that is waiting (handy in tests and for a final flush)."""
        events = []
        while (event := self.get_nowait()) is not None:
            events.append(event)
        return events

    def close(self) -> None:
        self._bus.unsubscribe(self)

    def _offer(self, event: Event) -> None:
        if self._queue.full():
            self._queue.get_nowait()  # drop the oldest: a slow reader loses history, not now
            self.dropped += 1
            log.warning("event_dropped", subscriber=self.name, dropped=self.dropped)
        self._queue.put_nowait(event)

    async def __aiter__(self) -> AsyncIterator[Event]:
        while True:
            yield await self.get()


class EventBus:
    def __init__(self, *, queue_size: int = 100) -> None:
        self._queue_size = queue_size
        self._subscribers: list[Subscription] = []

    def subscribe(self, name: str = "subscriber") -> Subscription:
        subscription = Subscription(self, name, self._queue_size)
        self._subscribers.append(subscription)
        return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        if subscription in self._subscribers:
            self._subscribers.remove(subscription)

    def publish(self, payload: Payload) -> Event:
        """Hand the event to every subscriber without waiting; returns it."""
        event = Event.of(payload)
        for subscription in list(self._subscribers):
            subscription._offer(event)
        log.debug("event_published", type=event.type)
        return event
