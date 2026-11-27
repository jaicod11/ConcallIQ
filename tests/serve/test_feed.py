"""The feed hub on its own: a slow client never blocks the bus or the other clients."""

import asyncio

from concalliq.models import FilingStatus
from concalliq.pipeline.events import EventBus, FilingStatusChanged
from concalliq.serve.feed import SummaryFeed
from concalliq.storage import Repository


def change(filing_id: int, company_id: int = 1) -> FilingStatusChanged:
    return FilingStatusChanged(
        filing_id=filing_id,
        company_id=company_id,
        company="Infosys Ltd",
        old_status=FilingStatus.DOWNLOADED,
        new_status=FilingStatus.EXTRACTED,
    )


async def test_a_slow_client_loses_its_oldest_messages_and_nobody_waits(repo: Repository) -> None:
    bus = EventBus()
    feed = SummaryFeed(bus, repo, primary_model="gemini-3.8-flash", queue_size=2)
    await feed.start()
    slow, fast = feed.connect(), feed.connect()
    received: list[int] = []

    async def read_fast() -> None:
        while len(received) < 5:
            received.append((await fast.get()).data["filing_id"])

    reader = asyncio.create_task(read_fast())
    for filing_id in range(1, 6):
        bus.publish(change(filing_id))  # never blocks, though "slow" never reads
        await asyncio.sleep(0.01)
    await asyncio.wait_for(reader, timeout=1)
    await feed.stop()

    assert received == [1, 2, 3, 4, 5]
    assert slow.dropped == 3
    assert [(await slow.get()).data["filing_id"] for _ in range(2)] == [4, 5]


async def test_clients_only_get_their_company(repo: Repository) -> None:
    bus = EventBus()
    feed = SummaryFeed(bus, repo, primary_model="gemini-3.8-flash")
    await feed.start()
    infy, tcs, everyone = feed.connect(company_id=1), feed.connect(company_id=2), feed.connect()

    bus.publish(change(7, company_id=1))
    await asyncio.sleep(0.01)
    await feed.stop()

    assert (await infy.get()).data["filing_id"] == 7
    assert (await everyone.get()).data["filing_id"] == 7
    assert tcs._queue.empty()
