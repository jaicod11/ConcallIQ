// Small display helpers. Times are shown in IST: the exchanges and the calls are Indian.
import type { Company, FilingStatus } from "./types";

const IST = "Asia/Kolkata";

export function formatDate(value: string | null): string {
  if (!value) return "—";
  // A plain date ("2026-10-20") has no time zone: show it as is, not shifted by one.
  const date = value.length === 10 ? new Date(`${value}T12:00:00Z`) : new Date(value);
  return date.toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
}

export function formatTime(value: string | null): string {
  if (!value) return "never";
  return (
    new Date(value).toLocaleString("en-IN", {
      timeZone: IST,
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }) + " IST"
  );
}

/** What a status means for a reader, in the words of the live activity panel. */
export const STATUS_LABEL: Record<FilingStatus, string> = {
  DISCOVERED: "detected",
  DOWNLOADED: "downloaded",
  EXTRACTED: "extracted, summarising",
  SUMMARIZED: "summary ready",
  FAILED: "failed",
  SKIPPED: "skipped",
  AUDIO_ONLY: "audio only",
  DUPLICATE: "duplicate",
  SUPERSEDED: "superseded",
};

/** Was the summary written (partly) by a model other than the configured primary one? */
export function byFallback(models: string[], primary: string): boolean {
  return models.some((model) => model !== primary);
}

/** One line for a company without a summary: where its latest transcript filing stands. */
export function noSummaryNote(company: Company): string {
  const filing = company.latest_filing;
  if (!filing) return "No transcript filed yet";
  if (filing.postponed) return "Summary postponed";
  return `No summary: ${STATUS_LABEL[filing.status]}`;
}
