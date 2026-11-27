"""WebSocket /ws/summaries: new summaries as they are made, for the UI or any other service.

Connect to ws://<host>:<port>/ws/summaries (optionally ?company=INFY: NSE symbol, BSE scrip
code, ISIN or company id). Every message is one JSON object, the envelope:

    {"type": <message type>, "id": <unique id>, "ts": <UTC ISO time>, "data": {...}}

Message types:
  hello                  first message: data = {"server_time", "company_id", "recent": [the
                         latest summaries, newest first, each like GET /api/summaries/{id}]}
  summary_ready          a filing was summarised: data = the full summary (as the REST API)
  summary_updated        a summary was replaced (redone with the primary model, or a late
                         copy added to its sources): data = the full summary + "update_reason"
  filing_detected        a new transcript (or audio-only) announcement: data = {"filing_id",
                         "company_id", "company", "exchange", "subject", "classification",
                         "status", "announced_at"} (irrelevant announcements are not sent)
  filing_status_changed  data = {"filing_id", "company_id", "company", "old_status",
                         "new_status", "reason"} (lightweight: no summary)
  ping                   every WS_PING_SECONDS when nothing else was sent (data = {})
  error                  e.g. an unknown ?company=; the server then closes (code 4404)
`id` is the event's id: a client that reconnects can use it to skip what it already has.
Clients don't need to send anything; whatever they send is ignored.
"""

import asyncio
import contextlib

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from concalliq.logging import get_logger
from concalliq.serve.feed import FeedClient, SummaryFeed, envelope
from concalliq.serve.schemas import Envelope
from concalliq.serve.views import find_company

log = get_logger(__name__)

router = APIRouter()

UNKNOWN_COMPANY_CLOSE_CODE = 4404


@router.websocket("/ws/summaries")
async def summaries_feed(websocket: WebSocket, company: str | None = None) -> None:
    state = websocket.app.state
    await websocket.accept()
    company_id = None
    if company:
        found = await find_company(state.repo, company)
        if found is None:
            await _send(websocket, envelope("error", {"message": f"unknown company {company!r}"}))
            await websocket.close(code=UNKNOWN_COMPANY_CLOSE_CODE)
            return
        company_id = found.id
    feed: SummaryFeed = state.feed
    # Register first, then build hello: nothing published in between is missed.
    client = feed.connect(company_id)
    log.info("ws_connected", company_id=company_id, clients=feed.client_count)
    try:
        await _send(websocket, await feed.hello(company_id, state.settings.ws_recent_summaries))
        await _serve(websocket, client, state.settings.ws_ping_seconds)
    except WebSocketDisconnect:
        pass
    finally:
        feed.disconnect(client)
        log.info("ws_disconnected", company_id=company_id, clients=feed.client_count)


async def _serve(websocket: WebSocket, client: FeedClient, ping_seconds: float) -> None:
    """Send this client's messages (and pings) until it goes away. Reading runs alongside,
    because a closed connection is only noticed when receiving."""
    sender = asyncio.create_task(_send_messages(websocket, client, ping_seconds))
    receiver = asyncio.create_task(_receive_until_closed(websocket))
    done, pending = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    for task in pending:
        with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect):
            await task
    for task in done:  # a send to a dead client fails: that's just a disconnect
        error = task.exception()
        if error is not None and not isinstance(error, WebSocketDisconnect | RuntimeError):
            log.warning("ws_client_error", error=repr(error))


async def _send_messages(websocket: WebSocket, client: FeedClient, ping_seconds: float) -> None:
    while True:
        try:
            message = await asyncio.wait_for(client.get(), timeout=ping_seconds)
        except TimeoutError:
            message = envelope("ping")
        await _send(websocket, message)


async def _receive_until_closed(websocket: WebSocket) -> None:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return


async def _send(websocket: WebSocket, message: Envelope) -> None:
    await websocket.send_text(message.model_dump_json())
