"""The event bus: fan-out to every subscriber, and a slow one never blocks the others."""

import asyncio
import json
from datetime import UTC, datetime

from structlog.testing import capture_logs

from concalliq.models import Classification, Exchange, FilingStatus
from concalliq.pipeline.events import (
    Event,
    EventBus,
    EventType,
    FilingDetected,
    FilingStatusChanged,
    PipelineError,
    SummaryReady,
    SummaryUpdated,
)


def status_change(filing_id: int) -> FilingStatusChanged:
    return FilingStatusChanged(
        filing_id=filing_id,
        company="Infosys Ltd",
        old_status=FilingStatus.DOWNLOADED,
        new_status=FilingStatus.EXTRACTED,
    )


async def test_every_subscriber_gets_every_event() -> None:
    bus = EventBus()
    first, second = bus.subscribe("ws-1"), bus.subscribe("ws-2")

    bus.publish(status_change(1))
    bus.publish(SummaryReady(filing_id=1, company="Infosys Ltd", quarter="Q2 FY27"))

    for subscription in (first, second):
        assert [e.type for e in subscription.pending()] == [
            EventType.FILING_STATUS_CHANGED,
            EventType.SUMMARY_READY,
        ]


async def test_a_slow_subscriber_loses_its_oldest_events_and_blocks_nobody() -> None:
    bus = EventBus(queue_size=2)
    slow, fast = bus.subscribe("slow"), bus.subscribe("fast")
    received: list[int] = []

    async def read_fast() -> None:
        while len(received) < 5:
            event = await fast.get()
            received.append(event.payload.filing_id)

    reader = asyncio.create_task(read_fast())
    with capture_logs() as logs:
        for filing_id in range(1, 6):
            bus.publish(status_change(filing_id))  # never waits, even with "slow" full
            await asyncio.sleep(0)  # let the fast reader keep up
    await asyncio.wait_for(reader, timeout=1)

    assert received == [1, 2, 3, 4, 5]
    assert [e.payload.filing_id for e in slow.pending()] == [4, 5]  # newest kept
    assert slow.dropped == 3
    assert [entry["subscriber"] for entry in logs if entry["event"] == "event_dropped"] == [
        "slow"
    ] * 3


async def test_a_closed_subscription_gets_nothing_more() -> None:
    bus = EventBus()
    subscription = bus.subscribe()
    subscription.close()
    bus.publish(status_change(1))
    assert subscription.pending() == []


async def test_subscriptions_can_be_iterated() -> None:
    bus = EventBus()
    subscription = bus.subscribe()
    bus.publish(status_change(7))
    async for event in subscription:
        assert event.payload.filing_id == 7
        break


def test_event_types_follow_the_payload() -> None:
    detected = FilingDetected(
        filing_id=1,
        company="Infosys Ltd",
        exchange=Exchange.NSE,
        subject="Earnings Call Transcript",
        classification=Classification.TRANSCRIPT,
        status=FilingStatus.DISCOVERED,
        announced_at=datetime(2026, 10, 28, 12, 8, tzinfo=UTC),
    )
    assert Event.of(detected).type is EventType.FILING_DETECTED
    assert Event.of(SummaryUpdated(filing_id=1, company="X", quarter=None)).type is (
        EventType.SUMMARY_UPDATED  # a subclass of SummaryReady, still its own type
    )
    assert Event.of(PipelineError(stage="watch", error="NSE: HTTP 503")).type is (
        EventType.PIPELINE_ERROR
    )


def test_events_serialise_to_json_for_the_websocket() -> None:
    event = Event.of(status_change(3))
    data = json.loads(event.model_dump_json())
    assert data["type"] == "filing_status_changed"
    assert data["payload"]["new_status"] == "EXTRACTED"
    assert data["timestamp"].endswith("Z") or "+00:00" in data["timestamp"]
