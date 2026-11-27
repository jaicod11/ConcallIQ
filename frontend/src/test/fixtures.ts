// Test data shaped like the API's answers, and small fakes for fetch and WebSocket.
import { vi } from "vitest";
import type { Company, Health, Summary, SummaryItem } from "../types";
import summaryJson from "./summary.json";

export const summary = summaryJson as Summary;

export function company(overrides: Partial<Company> = {}): Company {
  return {
    id: 1,
    name: "HDFC Bank Ltd",
    nse_symbol: "HDFCBANK",
    bse_scrip_code: "500180",
    sector: "Banking",
    summary_count: 1,
    latest_summary_id: 14,
    latest_quarter: "Q2 FY27",
    last_call_date: "2026-10-17",
    latest_tone: "positive",
    latest_fallback: false,
    latest_filing: null,
    ...overrides,
  };
}

export const maruti = company({
  id: 5,
  name: "Maruti Suzuki India Ltd",
  nse_symbol: "MARUTI",
  sector: "Automobiles",
  summary_count: 0,
  latest_summary_id: null,
  latest_quarter: null,
  last_call_date: null,
  latest_tone: null,
  latest_filing: {
    id: 255,
    status: "SKIPPED",
    status_reason: "transcript only on company website: https://www.marutisuzuki.com/corporate",
    postponed: false,
    announced_at: "2026-10-31T04:00:00Z",
  },
});

export function item(overrides: Partial<SummaryItem> = {}): SummaryItem {
  return {
    id: 14,
    company: "HDFC Bank Ltd",
    quarter: "Q2 FY27",
    call_date: "2026-10-17",
    tone: summary.tone,
    models_used: ["gemini-3.5-flash-lite"],
    fallback: true,
    upgrade_pending: true,
    verification: { kept: 30, dropped: 1, flagged: 5 },
    ...overrides,
  };
}

export const health: Health = {
  status: "ok",
  watcher_enabled: true,
  exchanges: [
    { exchange: "NSE", last_poll_at: "2026-11-27T06:00:00Z", last_success_at: null, last_error: null },
    { exchange: "BSE", last_poll_at: "2026-11-27T06:00:00Z", last_success_at: null, last_error: null },
  ],
  queue: { queued_companies: 0, running_companies: 0 },
  filings_by_status: { SUMMARIZED: 6 },
  postponed_summaries: 0,
  pending_upgrades: 6,
  llm_budget: [
    {
      model: "gemini-3.8-flash",
      limit: 20,
      used: 5,
      failed: 1,
      remaining: 15,
      plannable: 13,
      resets_at_ist: "13:30 IST on 27 Nov 2026",
    },
  ],
};

/** Answer fetch() from a table of paths (the query string is part of the path). */
export function mockApi(routes: Record<string, unknown>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input).replace(/^https?:\/\/[^/]+/, "");
    if (!(path in routes)) {
      const error = { error: { code: "not_found", message: `no route ${path}` } };
      return new Response(JSON.stringify(error), { status: 404 });
    }
    return new Response(JSON.stringify(routes[path]), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

/** A WebSocket the test drives: open it, deliver messages, drop the connection. */
export class MockWebSocket {
  static instances: MockWebSocket[] = [];
  readonly url: string;
  closed = false;
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    MockWebSocket.instances.push(this);
  }

  static install() {
    MockWebSocket.instances = [];
    vi.stubGlobal("WebSocket", MockWebSocket);
  }

  static last(): MockWebSocket {
    return MockWebSocket.instances[MockWebSocket.instances.length - 1];
  }

  open() {
    this.onopen?.();
  }

  receive(type: string, data: unknown) {
    const envelope = { type, id: `${type}-${Math.random()}`, ts: "2026-11-27T08:30:00Z", data };
    this.onmessage?.({ data: JSON.stringify(envelope) });
  }

  /** The server goes away. */
  drop() {
    this.closed = true;
    this.onclose?.();
  }

  close() {
    this.closed = true;
    this.onclose?.();
  }
}
