"""WebSocket /ws/summaries: hello, pushes to several clients, company filter, disconnects."""

import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from concalliq.models import Classification, Exchange, FilingStatus
from concalliq.pipeline.events import (
    FilingDetected,
    FilingStatusChanged,
    SummaryReady,
    SummaryUpdated,
)
from tests.serve.helpers import Seed, seeded_app, settings_for


@pytest.fixture
def seed() -> Seed:
    return Seed()


@pytest.fixture
def client(tmp_path: Path, seed: Seed) -> Iterator[TestClient]:
    with TestClient(seeded_app(settings_for(tmp_path, ws_ping_seconds=60), seed)) as test_client:
        yield test_client


def publish(client: TestClient, payload: object) -> None:
    """Publish on the app's event bus, in the app's own event loop (as the worker would)."""
    client.portal.call(client.app.state.pipeline.bus.publish, payload)  # type: ignore[union-attr]


def ready(seed: Seed, key: str) -> SummaryReady:
    company = seed.infy if key == "nse" else seed.tcs
    assert company is not None
    return SummaryReady(
        filing_id=seed.ids[key], company_id=company.id, company=company.name, quarter="Q2 FY27"
    )


def test_hello_has_server_time_and_recent_summaries(client: TestClient, seed: Seed) -> None:
    with client.websocket_connect("/ws/summaries") as ws:
        hello = ws.receive_json()

    assert set(hello) == {"type", "id", "ts", "data"}
    assert hello["type"] == "hello" and hello["data"]["server_time"]
    recent = hello["data"]["recent"]
    assert [s["id"] for s in recent] == [seed.ids["nse"], seed.ids["tcs"]]  # newest first
    assert recent[0]["upgrade_pending"] is True  # same shape as GET /api/summaries/{id}


def test_a_new_summary_reaches_every_connected_client(client: TestClient, seed: Seed) -> None:
    with (
        client.websocket_connect("/ws/summaries") as first,
        client.websocket_connect("/ws/summaries") as second,
    ):
        first.receive_json(), second.receive_json()  # hello
        publish(client, ready(seed, "tcs"))
        messages = [first.receive_json(), second.receive_json()]

    for message in messages:
        assert message["type"] == "summary_ready"
        assert message["data"]["id"] == seed.ids["tcs"]
        assert message["data"]["company"] == "Tata Consultancy Services Ltd"
        assert message["data"]["tldr"] and message["data"]["meta"]["models_used"]
    assert messages[0]["id"] == messages[1]["id"]  # the same event


def test_summary_updated_is_told_apart_from_summary_ready(client: TestClient, seed: Seed) -> None:
    assert seed.infy is not None
    with client.websocket_connect("/ws/summaries") as ws:
        ws.receive_json()
        publish(
            client,
            SummaryUpdated(
                filing_id=seed.ids["nse"],
                company_id=seed.infy.id,
                company=seed.infy.name,
                quarter="Q2 FY27",
                reason="redone with gemini-3.8-flash",
            ),
        )
        message = ws.receive_json()

    assert message["type"] == "summary_updated"
    assert message["data"]["id"] == seed.ids["nse"]
    assert message["data"]["update_reason"] == "redone with gemini-3.8-flash"


def test_company_filter(client: TestClient, seed: Seed) -> None:
    with client.websocket_connect("/ws/summaries?company=TCS") as ws:
        hello = ws.receive_json()
        assert [s["id"] for s in hello["data"]["recent"]] == [seed.ids["tcs"]]
        publish(client, ready(seed, "nse"))  # Infosys: not for this client
        publish(client, ready(seed, "tcs"))
        message = ws.receive_json()

    assert message["data"]["id"] == seed.ids["tcs"]  # the Infosys one never arrived


def test_status_changes_are_pushed_lightweight(client: TestClient, seed: Seed) -> None:
    assert seed.infy is not None
    with client.websocket_connect("/ws/summaries") as ws:
        ws.receive_json()
        publish(
            client,
            FilingStatusChanged(
                filing_id=seed.ids["new"],
                company_id=seed.infy.id,
                company=seed.infy.name,
                old_status=FilingStatus.DOWNLOADED,
                new_status=FilingStatus.EXTRACTED,
            ),
        )
        message = ws.receive_json()

    assert message["type"] == "filing_status_changed"
    assert message["data"]["new_status"] == "EXTRACTED" and "tldr" not in message["data"]


def test_quiet_connections_get_pings(tmp_path: Path, seed: Seed) -> None:
    app = seeded_app(settings_for(tmp_path, ws_ping_seconds=0.05), seed)
    with TestClient(app) as client, client.websocket_connect("/ws/summaries") as ws:
        ws.receive_json()
        assert ws.receive_json()["type"] == "ping"


def test_unknown_company_gets_an_error_and_is_closed(client: TestClient) -> None:
    with client.websocket_connect("/ws/summaries?company=NOPE") as ws:
        message = ws.receive_json()
        assert message["type"] == "error" and "NOPE" in message["data"]["message"]
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
    assert closed.value.code == 4404


def test_a_disconnected_client_is_dropped_and_the_others_carry_on(
    client: TestClient, seed: Seed
) -> None:
    feed = client.app.state.feed  # type: ignore[union-attr]
    with client.websocket_connect("/ws/summaries") as staying:
        staying.receive_json()
        with client.websocket_connect("/ws/summaries") as leaving:
            leaving.receive_json()
            assert client.portal.call(lambda: feed.client_count) == 2  # type: ignore[union-attr]
        for _ in range(50):  # the server notices the close
            if client.portal.call(lambda: feed.client_count) == 1:  # type: ignore[union-attr]
                break
            time.sleep(0.02)
        assert client.portal.call(lambda: feed.client_count) == 1  # type: ignore[union-attr]

        publish(client, ready(seed, "tcs"))
        assert staying.receive_json()["type"] == "summary_ready"


def test_new_transcript_announcements_are_pushed_but_not_irrelevant_ones(
    client: TestClient, seed: Seed
) -> None:
    assert seed.tcs is not None
    with client.websocket_connect("/ws/summaries") as ws:
        ws.receive_json()
        for classification in (Classification.NOT_RELEVANT, Classification.TRANSCRIPT):
            publish(
                client,
                FilingDetected(
                    filing_id=99,
                    company_id=seed.tcs.id,
                    company=seed.tcs.name,
                    exchange=Exchange.NSE,
                    subject=f"{classification} announcement",
                    classification=classification,
                    status=FilingStatus.DISCOVERED,
                    announced_at=datetime(2026, 11, 27, 9, 0, tzinfo=UTC),
                ),
            )
        message = ws.receive_json()

    assert message["type"] == "filing_detected"
    assert message["data"]["classification"] == "TRANSCRIPT"  # the notice was never sent
