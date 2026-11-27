import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { MockWebSocket, summary } from "../test/fixtures";
import { retryDelay, useLiveFeed } from "./useLiveFeed";

describe("useLiveFeed", () => {
  beforeEach(() => MockWebSocket.install());

  it("dispatches each message type to its handler", () => {
    const handlers = { onHello: vi.fn(), onSummaryReady: vi.fn(), onSummaryUpdated: vi.fn(), onFilingEvent: vi.fn() };
    renderHook(() => useLiveFeed(handlers, "ws://test/ws/summaries"));
    const socket = MockWebSocket.last();

    act(() => {
      socket.open();
      socket.receive("hello", { server_time: "now", recent: [] });
      socket.receive("summary_ready", summary);
      socket.receive("summary_updated", { ...summary, update_reason: "redone" });
      socket.receive("filing_status_changed", { filing_id: 1, company: "X", new_status: "EXTRACTED" });
      socket.receive("ping", {});
    });

    expect(handlers.onHello).toHaveBeenCalledOnce();
    expect(handlers.onSummaryReady).toHaveBeenCalledWith(summary);
    expect(handlers.onSummaryUpdated.mock.calls[0][0].update_reason).toBe("redone");
    expect(handlers.onFilingEvent.mock.calls[0][0].type).toBe("filing_status_changed");
  });

  it("reconnects after the connection drops, waiting longer each time", () => {
    vi.useFakeTimers();
    const { result, unmount } = renderHook(() => useLiveFeed({}, "ws://test/ws/summaries"));
    expect(result.current).toBe("connecting");

    act(() => MockWebSocket.last().open());
    expect(result.current).toBe("live");

    act(() => MockWebSocket.last().drop());
    expect(result.current).toBe("reconnecting");
    act(() => vi.advanceTimersByTime(retryDelay(0) - 1));
    expect(MockWebSocket.instances).toHaveLength(1); // still waiting
    act(() => vi.advanceTimersByTime(1));
    expect(MockWebSocket.instances).toHaveLength(2); // second try after 1 s

    act(() => MockWebSocket.last().drop()); // fails again: now 2 s
    act(() => vi.advanceTimersByTime(retryDelay(1) - 1));
    expect(MockWebSocket.instances).toHaveLength(2);
    act(() => vi.advanceTimersByTime(1));
    expect(MockWebSocket.instances).toHaveLength(3);

    act(() => MockWebSocket.last().open());
    expect(result.current).toBe("live");
    unmount();
    expect(MockWebSocket.last().closed).toBe(true);
    act(() => vi.advanceTimersByTime(60_000));
    expect(MockWebSocket.instances).toHaveLength(3); // no reconnect after unmount
  });

  it("backs off 1 s, 2 s, 4 s ... up to 30 s", () => {
    expect([0, 1, 2, 3, 10].map(retryDelay)).toEqual([1000, 2000, 4000, 8000, 30000]);
  });
});
