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
  // Not "summarising": it may be queued, postponed (daily budget) or waiting for a Gemini key.
  EXTRACTED: "extracted, waiting for its summary",
  SUMMARIZED: "summary ready",
  FAILED: "failed",
  SKIPPED: "skipped",
  AUDIO_ONLY: "audio only",
  DUPLICATE: "duplicate",
  SUPERSEDED: "superseded",
};

// Spellings of the same unit, so "44 basis points" already says "bps" and "Rs 90,000 crores"
// already says "₹ crore". The same table as concalliq/summarize/markdown.py.
const UNIT_PHRASES: [string, string][] = [
  ["basis points", "bps"],
  ["basis point", "bps"],
  ["per cent", "%"],
];
const UNIT_ALIASES: Record<string, string> = {
  bp: "bps",
  percent: "%",
  pct: "%",
  crores: "crore",
  cr: "crore",
  lakhs: "lakh",
  lac: "lakh",
  lacs: "lakh",
  mn: "million",
  millions: "million",
  bn: "billion",
  billions: "billion",
  rs: "₹",
  inr: "₹",
  rupee: "₹",
  rupees: "₹",
  usd: "$",
  us: "$",
};

function unitTokens(text: string): Set<string> {
  let lower = text.toLowerCase();
  for (const [phrase, token] of UNIT_PHRASES) lower = lower.split(phrase).join(` ${token} `);
  const tokens = lower.match(/[a-z]+|[%₹$]/g) ?? [];
  return new Set(tokens.map((token) => UNIT_ALIASES[token] ?? token));
}

const isSubset = (part: Set<string>, whole: Set<string>) => [...part].every((t) => whole.has(t));

/**
 * The value followed by whatever part of the unit it doesn't already say: "44 basis points" +
 * "bps" -> "44 basis points"; "1.74" + "%" -> "1.74%" (never a space before %);
 * "INR8.3" + "INR per share" -> "INR8.3 per share"; "5.2" + "$ bn" -> "5.2 $ bn".
 */
export function valueWithUnit(value: string, unit: string): string {
  const said = unitTokens(value);
  if (isSubset(unitTokens(unit), said)) return value;
  const missing = unit.split(/\s+/).filter((word) => word && !isSubset(unitTokens(word), said));
  if (missing.length === 0) return value;
  const suffix = missing.join(" ");
  return suffix === "%" ? `${value}%` : `${value} ${suffix}`;
}

/** One line for a company without a summary: where its latest transcript filing stands. */
export function noSummaryNote(company: Company): string {
  const filing = company.latest_filing;
  if (!filing) return "No transcript filed yet";
  if (filing.postponed) return "Summary postponed";
  return `No summary: ${STATUS_LABEL[filing.status]}`;
}
