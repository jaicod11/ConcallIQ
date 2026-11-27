import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { item, summary } from "../test/fixtures";
import type { Summary } from "../types";
import { SummaryView } from "./SummaryView";

function show(data: Summary = summary, quarters = [item()]) {
  const onSelectQuarter = vi.fn();
  render(<SummaryView summary={data} quarters={quarters} onSelectQuarter={onSelectQuarter} updateNote={null} />);
  return { onSelectQuarter };
}

describe("SummaryView", () => {
  it("renders every section from the summary JSON", () => {
    show();

    expect(screen.getByRole("heading", { name: "HDFC Bank Ltd — Q2 FY27" })).toBeInTheDocument();
    for (const section of [
      "TL;DR",
      "Management commentary",
      "Guidance",
      "Segment performance",
      "Key metrics",
      "Notable Q&A",
      "Risks",
      "Tone",
    ]) {
      expect(screen.getByRole("region", { name: section })).toBeInTheDocument();
    }
    expect(screen.getByText("Deposits grew 18.8% year-on-year.")).toBeInTheDocument();
    expect(screen.getByText("The credit environment continues to stay benign.")).toBeInTheDocument();
    expect(screen.getByText("Retail assets ex agri:")).toBeInTheDocument();
    const metrics = within(screen.getByRole("table"));
    expect(metrics.getByText("18.8%")).toBeInTheDocument();
    expect(metrics.getByText("5.2 $ bn")).toBeInTheDocument(); // unit shown when the value lacks it
    expect(screen.getByText(/Parag Thakkar \(Fort Capital\)/)).toBeInTheDocument();
    expect(screen.getByText("Priority sector assets for small farmers are scarce.")).toBeInTheDocument();
    expect(screen.getByText(/Asset quality stayed pristine/)).toBeInTheDocument();
  });

  it("links every source filing", () => {
    show();
    expect(screen.getByRole("link", { name: "NSE" })).toHaveAttribute("href", summary.sources[0].url);
    expect(screen.getByRole("link", { name: "BSE (duplicate)" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View Markdown" })).toHaveAttribute(
      "href",
      "/api/summaries/14/markdown",
    );
    expect(screen.getByRole("button", { name: "Download JSON" })).toBeInTheDocument();
  });

  it("shows provenance: the model, a fallback badge and the grounding stats", () => {
    show();
    expect(screen.getByText("Model: gemini-3.5-flash-lite")).toBeInTheDocument();
    expect(
      screen.getByText("fallback model — upgrade pending until 13:30 IST on 27 Nov 2026"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Grounding: 30 kept · 5 flagged · 1 dropped/)).toBeInTheDocument();
  });

  it("marks flagged items with ⚠ and the reason, and expands an item to its quote", async () => {
    show();
    const flag = screen.getByLabelText("Check: term(s) LCR not in its evidence");
    expect(flag).toHaveAttribute("title", "term(s) LCR not in its evidence"); // on hover

    const quote = screen.getByText(/we would like to operate between 110 and 120/);
    expect(quote).not.toBeVisible(); // folded until asked for
    await userEvent.click(screen.getByText("The bank targets an LCR between 110% and 120%."));
    expect(quote).toBeVisible();
    expect(screen.getByText("⚠ Check: term(s) LCR not in its evidence")).toBeVisible();
  });

  it("leaves out empty sections", () => {
    show({ ...summary, guidance: [], segment_performance: [], risks: [], notable_qa: [], tone: null });
    for (const section of ["Guidance", "Segment performance", "Risks", "Notable Q&A", "Tone"]) {
      expect(screen.queryByRole("region", { name: section })).not.toBeInTheDocument();
    }
    expect(screen.getByRole("region", { name: "Key metrics" })).toBeInTheDocument();
  });

  it("a fallback model's summary with no upgrade queued: its model, no 'upgrade pending'", () => {
    // The six samples of 27 Nov: written by gemini-3.6-flash, their upgrade queue cleared.
    show({
      ...summary,
      meta: { ...summary.meta, model: "gemini-3.6-flash", models_used: ["gemini-3.6-flash"] },
      fallback: true,
      upgrade_pending: false,
      upgrade: null,
    });
    expect(screen.getByText("Model: gemini-3.6-flash")).toBeInTheDocument();
    expect(screen.getByText("fallback model")).toBeInTheDocument();
    expect(screen.queryByText(/upgrade pending/)).not.toBeInTheDocument();
  });

  it("no fallback badge for a summary by the primary model", () => {
    show({
      ...summary,
      meta: { ...summary.meta, model: "gemini-3.8-flash", models_used: ["gemini-3.8-flash"] },
      fallback: false,
      upgrade_pending: false,
      upgrade: null,
    });
    expect(screen.getByText("Model: gemini-3.8-flash")).toBeInTheDocument();
    expect(screen.queryByText(/fallback model/)).not.toBeInTheDocument();
  });

  it("switches quarters when the company has several summaries", async () => {
    const { onSelectQuarter } = show(summary, [item(), item({ id: 9, quarter: "Q1 FY27" })]);
    await userEvent.selectOptions(screen.getByLabelText(/Quarter/), "9");
    expect(onSelectQuarter).toHaveBeenCalledWith(9);
  });

  it("has no quarter switcher for a single summary", () => {
    show();
    expect(screen.queryByLabelText(/Quarter/)).not.toBeInTheDocument();
  });

  it("shows the badge for a summary made while another model was configured", () => {
    // The six lite summaries of 26 Nov: lite was GEMINI_MODEL then, so primary_model is lite too.
    show({
      ...summary,
      meta: {
        ...summary.meta,
        model: "gemini-3.5-flash-lite",
        primary_model: "gemini-3.5-flash-lite",
        models_used: ["gemini-3.5-flash-lite"],
      },
      fallback: true,
    });
    expect(
      screen.getByText("fallback model — upgrade pending until 13:30 IST on 27 Nov 2026"),
    ).toBeInTheDocument();
  });

  it("shows units once, and never a space before %", () => {
    show();
    const metrics = within(screen.getByRole("table"));
    expect(metrics.getByText("44 basis points")).toBeInTheDocument(); // not "44 basis points bps"
    expect(metrics.getByText("1.74%")).toBeInTheDocument(); // not "1.74 %"
  });

  it("puts a Q&A item's ⚠ at the end of the answer, with the reason on hover", () => {
    show();
    const answer = screen.getByText(/The trajectory will be upward from the next quarter\./);
    const flag = screen.getByLabelText("Check: term(s) tailwind not in its evidence");
    expect(answer).toContainElement(flag); // inline, not on a line of its own
    expect(flag).toHaveAttribute("title", "term(s) tailwind not in its evidence");
  });
});
