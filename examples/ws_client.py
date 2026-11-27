"""Subscribe to ConcallIQ's WebSocket feed and print each new summary as it arrives.

Shows that any downstream service can follow new concall summaries in real time:

    uv run python examples/ws_client.py                      # every company
    uv run python examples/ws_client.py --company INFY       # one company
    uv run python examples/ws_client.py --url ws://host:8000/ws/summaries

Needs the server running (`uv run python -m concalliq run`). Uses only `websockets`, which
uvicorn[standard] already installs. Reconnects with a short pause if the server goes away.
"""

import argparse
import asyncio
import contextlib
import json
import sys
from typing import Any

import websockets
from websockets.asyncio.client import connect


def show(summary: dict[str, Any], label: str) -> None:
    models = ", ".join(summary.get("meta", {}).get("models_used") or [])
    print(f"\n[{label}] {summary['company']} {summary.get('quarter') or ''}  ({models})")
    for line in summary.get("tldr", []):
        marker = " ⚠" if line.get("flags") else ""
        print(f"  - {line['text']}{marker}")


async def follow(url: str, company: str | None) -> None:
    if company:
        url = f"{url}?company={company}"
    while True:
        try:
            async with connect(url) as socket:
                print(f"connected to {url}")
                async for raw in socket:
                    message = json.loads(raw)
                    kind, data = message["type"], message["data"]
                    if kind == "hello":
                        print(f"server time {data['server_time']}, {len(data['recent'])} recent:")
                        for summary in data["recent"]:
                            show(summary, "recent")
                    elif kind == "summary_ready":
                        show(data, "NEW")
                    elif kind == "summary_updated":
                        show(data, f"UPDATED: {data.get('update_reason', '')}")
                    elif kind == "error":
                        print(f"error: {data.get('message')}")
                        return
                    # filing_status_changed and ping: nothing to print
        except (OSError, websockets.ConnectionClosed) as exc:
            print(f"disconnected ({exc}); retrying in 5 s")
            await asyncio.sleep(5)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/summaries")
    parser.add_argument("--company", help="NSE symbol, BSE scrip code, ISIN or company id")
    args = parser.parse_args()
    # Print each line as it comes, even when the output goes to a pipe or a log file.
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    with contextlib.suppress(KeyboardInterrupt):  # Ctrl-C just ends it
        asyncio.run(follow(args.url, args.company))


if __name__ == "__main__":
    main()
