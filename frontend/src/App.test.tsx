import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { company, health, item, maruti, mockApi, MockWebSocket, summary } from "./test/fixtures";

const tcs = company({ id: 2, name: "Tata Consultancy Services Ltd", nse_symbol: "TCS", sector: "IT Services" });

function routes(overrides: Record<string, unknown> = {}) {
  return {
    "/api/companies": [company(), tcs, maruti],
    "/api/companies/1/summaries": [item()],
    "/api/summaries/14": summary,
    "/api/health": health,
    "/api/filings?limit=25": [],
    ...overrides,
  };
}

describe("App", () => {
  beforeEach(() => MockWebSocket.install());

  it("loads the companies and opens the latest summary of the first one", async () => {
    mockApi(routes());
    render(<App />);

    expect(await screen.findByRole("heading", { name: "HDFC Bank Ltd — Q2 FY27" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Maruti/ })).toHaveTextContent("No summary: skipped");
  });

  it("goes live, and a summary_ready updates the list and shows a toast without a reload", async () => {
    const api = routes();
    mockApi(api);
    render(<App />);
    await screen.findByRole("heading", { name: "HDFC Bank Ltd — Q2 FY27" });
    const socket = MockWebSocket.last();

    act(() => socket.open());
    expect(screen.getByLabelText("Connection")).toHaveTextContent("Live");
    act(() => socket.receive("hello", { server_time: "now", recent: [summary] }));

    // TCS gets its first summary while we watch HDFC.
    api["/api/companies"] = [company(), { ...tcs, latest_quarter: "Q3 FY27", latest_tone: "neutral" }, maruti];
    act(() => socket.receive("summary_ready", { ...summary, id: 21, company_id: 2, company: tcs.name, quarter: "Q3 FY27" }));

    expect(await screen.findByText("New summary: Tata Consultancy Services Ltd Q3 FY27")).toBeInTheDocument();
    const list = screen.getByRole("navigation", { name: "Companies" });
    const tcsButton = within(list).getByRole("button", { name: /Tata Consultancy/ });
    expect(await within(tcsButton).findByText(/Q3 FY27/)).toBeInTheDocument();
    expect(within(tcsButton).getByLabelText("new summary")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Live activity" })).toHaveTextContent("summary ready");
    expect(screen.getByRole("heading", { name: "HDFC Bank Ltd — Q2 FY27" })).toBeInTheDocument(); // still open
  });

  it("replaces the open summary in place on summary_updated", async () => {
    mockApi(routes());
    render(<App />);
    await screen.findByRole("heading", { name: "HDFC Bank Ltd — Q2 FY27" });
    expect(screen.getByText("Model: gemini-3.5-flash-lite")).toBeInTheDocument();

    const upgraded = {
      ...summary,
      meta: { ...summary.meta, models_used: ["gemini-3.8-flash"] },
      fallback: false,
      upgrade_pending: false,
      upgrade: null,
      update_reason: "redone with gemini-3.8-flash",
    };
    act(() => {
      MockWebSocket.last().open();
      MockWebSocket.last().receive("summary_updated", upgraded);
    });

    expect(await screen.findByText("Updated: redone with gemini-3.8-flash")).toBeInTheDocument();
    expect(screen.getByText("Model: gemini-3.8-flash")).toBeInTheDocument();
    expect(screen.queryByText(/fallback model/)).not.toBeInTheDocument();
  });

  it("explains a company without a summary", async () => {
    mockApi(routes());
    render(<App />);
    await screen.findByRole("heading", { name: "HDFC Bank Ltd — Q2 FY27" });

    await userEvent.click(screen.getByRole("button", { name: /Maruti/ }));

    const empty = screen.getByRole("region", { name: "No summary" });
    expect(empty).toHaveTextContent("skipped");
    expect(empty).toHaveTextContent("transcript only on company website");
  });

  it("shows when the server can't be reached, and recovers on retry", async () => {
    const fetchMock = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    expect(await screen.findAllByText("Can't reach the ConcallIQ server. Is it running?")).not.toHaveLength(0);
    expect(screen.getByText(/Summaries can't be shown/)).toBeInTheDocument();

    mockApi(routes()); // the server is back
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "HDFC Bank Ltd — Q2 FY27" })).toBeInTheDocument();
  });
});
