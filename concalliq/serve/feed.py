"""The summary feed behind /ws/summaries: one subscription to the pipeline's event bus, turned
into WebSocket envelopes once, then fanned out to every connected client.

Why a hub instead of one bus subscription per client: a summary_ready event carries only the
filing id; the full summary is read from the database once here, not once per client. Each
client still has its own bounded queue (oldest message dropped when full), so a slow or dead
client can never hold up the bus or the other clients.
"""

import asyncio
import contextlib
import uuid
from typing import Any

from concalliq.logging import get_logger
from concalliq.models import Classification, utcnow
from concalliq.pipeline.events import (
    Event,
    EventBus,
    EventType,
    FilingDetected,
    FilingStatusChanged,
    Subscription,
    SummaryReady,
    SummaryUpdated,
)
from concalliq.serve.schemas import Envelope, EnvelopeType
from concalliq.serve.views import full_summary, summary_response
from concalliq.storage import Repository

log = get_logger(__name__)


def envelope(kind: EnvelopeType, data: dict[str, Any] | None = None) -> Envelope:
    """A message the server makes up itself (hello, ping, error), with a fresh id."""
    return Envelope(type=kind, id=uuid.uuid4().hex, ts=utcnow(), data=data or {})


class FeedClient:
    """One connected WebSocket: its company filter and its own bounded queue."""

    def __init__(self, company_id: int | None, queue_size: int) -> None:
        self.company_id = company_id  # None: every company
        self.dropped = 0
        self._queue: asyncio.Queue[Envelope] = asyncio.Queue(maxsize=queue_size)

    def wants(self, company_id: int | None) -> bool:
        return self.company_id is None or company_id == self.company_id

    def offer(self, message: Envelope) -> None:
        if self._queue.full():
            self._queue.get_nowait()  # a slow client loses its oldest message, nobody waits
            self.dropped += 1
            log.warning("ws_message_dropped", dropped=self.dropped)
        self._queue.put_nowait(message)

    async def get(self) -> Envelope:
        return await self._queue.get()


class SummaryFeed:
    def __init__(
        self, bus: EventBus, repo: Repository, *, primary_model: str, queue_size: int = 100
    ) -> None:
        self._bus = bus
        self._repo = repo
        self._primary_model = primary_model
        self._queue_size = queue_size
        self._clients: set[FeedClient] = set()
        self._subscription: Subscription | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def connect(self, company_id: int | None = None) -> FeedClient:
        client = FeedClient(company_id, self._queue_size)
        self._clients.add(client)
        return client

    def disconnect(self, client: FeedClient) -> None:
        self._clients.discard(client)

    async def start(self) -> None:
        self._subscription = self._bus.subscribe("websocket-feed")
        self._task = asyncio.create_task(self._pump(), name="websocket-feed")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._subscription is not None:
            self._subscription.close()

    async def hello(self, company_id: int | None, recent: int) -> Envelope:
        """The first message: server time and the latest summaries (of that company)."""
        # list_summaries returns SUMMARIZED (canonical) filings only.
        summaries = await self._repo.list_summaries(company_id=company_id, limit=recent)
        upgrades = await self._repo.list_summary_upgrades()
        items = []
        for summary in summaries:
            filing = await self._repo.get_filing(summary.filing_id)
            if filing is not None:
                upgrade = upgrades.get(summary.filing_id)
                full = full_summary(summary, filing, upgrade, self._primary_model)
                items.append(full.model_dump(mode="json"))
        return envelope(
            "hello",
            {"server_time": utcnow().isoformat(), "company_id": company_id, "recent": items},
        )

    async def to_envelope(self, event: Event) -> tuple[Envelope, int | None] | None:
        """The message for a bus event and its company, or None if clients don't get it."""
        payload = event.payload
        if event.type in (EventType.SUMMARY_READY, EventType.SUMMARY_UPDATED):
            assert isinstance(payload, SummaryReady)
            summary = await summary_response(self._repo, payload.filing_id, self._primary_model)
            if summary is None:
                return None
            data = summary.model_dump(mode="json")
            if isinstance(payload, SummaryUpdated):
                data["update_reason"] = payload.reason
            return Envelope(type=event.type.value, id=event.id, ts=event.timestamp, data=data), (
                payload.company_id
            )
        if event.type is EventType.FILING_DETECTED:
            assert isinstance(payload, FilingDetected)
            if payload.classification is Classification.NOT_RELEVANT:
                return None  # hundreds of intimations and notices: not activity worth showing
            data = payload.model_dump(mode="json")
            return (
                Envelope(type="filing_detected", id=event.id, ts=event.timestamp, data=data),
                payload.company_id,
            )
        if event.type is EventType.FILING_STATUS_CHANGED:
            assert isinstance(payload, FilingStatusChanged)
            data = payload.model_dump(mode="json")
            return (
                Envelope(type="filing_status_changed", id=event.id, ts=event.timestamp, data=data),
                payload.company_id,
            )
        return None  # pipeline_error: not part of this feed

    async def _pump(self) -> None:
        assert self._subscription is not None
        while True:
            event = await self._subscription.get()
            try:
                message = await self.to_envelope(event)
            except Exception:  # one bad event must not stop the feed
                log.exception("ws_event_failed", event_type=event.type)
                continue
            if message is None:
                continue
            message_envelope, company_id = message
            for client in list(self._clients):
                if client.wants(company_id):
                    client.offer(message_envelope)
