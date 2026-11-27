// The backend's API shapes (concalliq/serve/schemas.py and models.ConcallSummary).

export type FilingStatus =
  | "DISCOVERED"
  | "DOWNLOADED"
  | "EXTRACTED"
  | "SUMMARIZED"
  | "FAILED"
  | "SKIPPED"
  | "AUDIO_ONLY"
  | "DUPLICATE"
  | "SUPERSEDED";

export type Exchange = "NSE" | "BSE";

export interface Evidence {
  quote: string;
  speaker: string;
}

/** Every summary item: its verbatim evidence, and the grounding check's flags (⚠). */
export interface Grounded {
  id: string;
  evidence: Evidence[];
  flags: string[];
}

export interface SummaryPoint extends Grounded {
  text: string;
}

export interface SegmentNote extends Grounded {
  segment: string;
  notes: string;
}

export interface KeyMetric extends Grounded {
  metric: string;
  value: string;
  context: string;
  period: string;
  unit: string;
}

export interface NotableQA extends Grounded {
  question: string;
  answer: string;
  asked_by: string;
  session: "earnings_call" | "media_call" | "unknown";
}

export interface TldrLine {
  text: string;
  based_on: string[];
  flags: string[];
}

export interface Tone {
  label: "positive" | "neutral" | "cautious" | "negative";
  score: number;
  rationale: string;
}

export interface SummarySource {
  kind: "exchange_filing" | "company_website";
  exchange: Exchange | null;
  url: string | null;
  filing_id: number | null;
  note: string;
}

export interface VerificationIssue {
  section: string;
  item: string;
  reason: string;
}

export interface Verification {
  kept: number;
  dropped: number;
  flagged: number;
  dropped_items: VerificationIssue[];
  flagged_items: VerificationIssue[];
}

export interface SummaryMeta {
  model: string; // the model that wrote it (answered its last step)
  primary_model: string; // the configured primary model when it was written
  models_used: string[]; // every model that answered
  prompt_version: string;
  chunk_count: number;
  llm_calls: number;
  generated_at: string;
  verification: Verification;
}

export interface Upgrade {
  due_at: string;
  due_at_ist: string;
  reason: string;
}

export interface Summary {
  id: number;
  company_id: number;
  filing_id: number;
  company: string;
  scrip_code: string | null;
  nse_symbol: string | null;
  quarter: string | null;
  call_date: string | null;
  source: string;
  source_url: string | null;
  tldr: TldrLine[];
  management_commentary: SummaryPoint[];
  guidance: SummaryPoint[];
  segment_performance: SegmentNote[];
  key_metrics: KeyMetric[];
  notable_qa: NotableQA[];
  risks: SummaryPoint[];
  sources: SummarySource[];
  tone: Tone | null;
  meta: SummaryMeta;
  filing_status: FilingStatus;
  primary_model: string; // the model configured now
  /** Not (only) written by primary_model, or an upgrade is queued: show the fallback badge. */
  fallback: boolean;
  upgrade_pending: boolean;
  upgrade: Upgrade | null;
}

/** A summary in a list (quarter switcher). */
export interface SummaryItem {
  id: number;
  company: string;
  quarter: string | null;
  call_date: string | null;
  tone: Tone | null;
  models_used: string[];
  fallback: boolean;
  upgrade_pending: boolean;
  verification: { kept: number; dropped: number; flagged: number };
}

export interface LatestFiling {
  id: number;
  status: FilingStatus;
  status_reason: string | null;
  postponed: boolean;
  announced_at: string;
}

export interface Company {
  id: number;
  name: string;
  nse_symbol: string | null;
  bse_scrip_code: string | null;
  sector: string;
  summary_count: number;
  latest_summary_id: number | null;
  latest_quarter: string | null;
  last_call_date: string | null;
  latest_tone: Tone["label"] | null;
  latest_fallback: boolean; // its latest summary is a fallback model's
  latest_filing: LatestFiling | null;
}

export interface ExchangeStatus {
  exchange: Exchange;
  last_poll_at: string | null;
  last_success_at: string | null;
  last_error: string | null;
}

export interface Budget {
  model: string;
  limit: number;
  used: number;
  failed: number;
  remaining: number;
  plannable: number;
  resets_at_ist: string;
}

export interface Health {
  status: "ok" | "degraded";
  watcher_enabled: boolean;
  exchanges: ExchangeStatus[];
  queue: { queued_companies: number; running_companies: number };
  filings_by_status: Partial<Record<FilingStatus, number>>;
  postponed_summaries: number;
  pending_upgrades: number;
  llm_budget: Budget[];
}

export interface Filing {
  id: number;
  company: string;
  nse_symbol: string | null;
  exchange: Exchange;
  announced_at: string;
  subject: string;
  status: FilingStatus;
  status_reason: string | null;
  postponed: boolean;
  canonical_id: number | null;
  source_url: string | null;
}

// ---------------------------------------------------------------- WebSocket /ws/summaries

export type EnvelopeType =
  | "hello"
  | "summary_ready"
  | "summary_updated"
  | "filing_detected"
  | "filing_status_changed"
  | "ping"
  | "error";

/** Every WebSocket message: {"type", "id", "ts", "data"}. */
export interface Envelope<T = unknown> {
  type: EnvelopeType;
  id: string;
  ts: string;
  data: T;
}

export interface Hello {
  server_time: string;
  recent: Summary[];
}

export interface FilingEvent {
  filing_id: number;
  company_id: number | null;
  company: string;
  // filing_detected
  subject?: string;
  status?: FilingStatus;
  // filing_status_changed
  old_status?: FilingStatus | null;
  new_status?: FilingStatus;
  reason?: string | null;
}

export type UpdatedSummary = Summary & { update_reason?: string };
