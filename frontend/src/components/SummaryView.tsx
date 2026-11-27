// One summary, rendered from the API's JSON. Every item expands to the verbatim quotes it is
// built on (the grounding check verified them against the transcript); items the check could
// only partly back carry a ⚠ with the reason.
import type { ReactNode } from "react";
import { markdownUrl } from "../api";
import { byFallback, formatDate } from "../format";
import type { Grounded, KeyMetric, NotableQA, SegmentNote, Summary, SummaryItem, SummaryPoint } from "../types";
import styles from "./SummaryView.module.css";
import { ToneBadge } from "./ToneBadge";

interface Props {
  summary: Summary;
  quarters: SummaryItem[]; // the company's summaries, newest first
  onSelectQuarter: (summaryId: number) => void;
  updateNote: string | null; // shown after a summary_updated replaced this one
}

export function SummaryView({ summary, quarters, onSelectQuarter, updateNote }: Props) {
  return (
    <article className={styles.summary}>
      <Header summary={summary} quarters={quarters} onSelectQuarter={onSelectQuarter} />
      {updateNote && (
        <p className={styles.updated} role="status">
          Updated: {updateNote}
        </p>
      )}
      {summary.tldr.length > 0 && (
        <section className={styles.tldr} aria-label="TL;DR">
          <h3>TL;DR</h3>
          <ul>
            {summary.tldr.map((line) => (
              <li key={line.text}>
                {line.text}
                <Flag reasons={line.flags} />
              </li>
            ))}
          </ul>
        </section>
      )}
      <Points title="Management commentary" items={summary.management_commentary} />
      <Points title="Guidance" items={summary.guidance} />
      <Segments items={summary.segment_performance} />
      <Metrics items={summary.key_metrics} />
      <QuestionsAndAnswers items={summary.notable_qa} />
      <Points title="Risks" items={summary.risks} />
      {summary.tone && (
        <section aria-label="Tone">
          <h3>Tone</h3>
          <p>
            <ToneBadge label={summary.tone.label} /> {summary.tone.score.toFixed(1)} on a −1 to +1
            scale. {summary.tone.rationale}
          </p>
        </section>
      )}
    </article>
  );
}

function Header({ summary, quarters, onSelectQuarter }: Omit<Props, "updateNote">) {
  const { meta } = summary;
  const models = meta.models_used.length > 0 ? meta.models_used : [meta.model];
  const fallback = byFallback(models, meta.model);
  return (
    <header className={styles.header}>
      <div className={styles.titleRow}>
        <h2>
          {summary.company} — {summary.quarter ?? "earnings call"}
        </h2>
        {quarters.length > 1 && (
          <label className={styles.quarters}>
            Quarter{" "}
            <select value={summary.id} onChange={(e) => onSelectQuarter(Number(e.target.value))}>
              {quarters.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.quarter ?? `summary ${item.id}`}
                </option>
              ))}
            </select>
          </label>
        )}
      </div>
      <p className={styles.facts}>
        Call {formatDate(summary.call_date)}
        {summary.sources.map((source) =>
          source.url ? (
            <a key={`${source.filing_id}-${source.url}`} href={source.url} target="_blank" rel="noreferrer">
              {source.exchange ?? "Company website"}
              {source.note ? ` (${source.note})` : ""}
            </a>
          ) : null,
        )}
      </p>
      <p className={styles.provenance}>
        <span>Model: {models.join(", ")}</span>
        {fallback && (
          <span className={styles.fallback}>
            fallback model
            {summary.upgrade ? ` — upgrade pending until ${summary.upgrade.due_at_ist}` : ""}
          </span>
        )}
        <span
          className={styles.grounding}
          title="Every item is backed by verbatim quotes a program checked against the transcript. Flagged: kept, but only partly backed (⚠). Dropped: removed."
        >
          Grounding: {meta.verification.kept} kept · {meta.verification.flagged} flagged ·{" "}
          {meta.verification.dropped} dropped
        </span>
      </p>
      <p className={styles.actions}>
        <a href={markdownUrl(summary.id)} target="_blank" rel="noreferrer">
          View Markdown
        </a>
        <button type="button" onClick={() => downloadJson(summary)}>
          Download JSON
        </button>
      </p>
    </header>
  );
}

/** ⚠ after an item the grounding check flagged; the reason on hover (and when expanded). */
function Flag({ reasons }: { reasons: string[] }) {
  if (reasons.length === 0) return null;
  const text = reasons.join("; ");
  return (
    <span className={styles.flag} title={text} aria-label={`Check: ${text}`}>
      ⚠
    </span>
  );
}

/** An item that expands to its evidence quotes (and its flags, if any). */
function Item({ item, children }: { item: Grounded; children: ReactNode }) {
  return (
    <details className={styles.item}>
      <summary>
        {children}
        <Flag reasons={item.flags} />
      </summary>
      <div className={styles.evidence}>
        {item.flags.length > 0 && (
          <p className={styles.flagReasons}>⚠ Check: {item.flags.join("; ")}</p>
        )}
        {item.evidence.map((quote) => (
          <blockquote key={quote.quote}>
            “{quote.quote}”{quote.speaker && <cite> — {quote.speaker}</cite>}
          </blockquote>
        ))}
      </div>
    </details>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title}>
      <h3>{title}</h3>
      {children}
    </section>
  );
}

function Points({ title, items }: { title: string; items: SummaryPoint[] }) {
  if (items.length === 0) return null;
  return (
    <Section title={title}>
      {items.map((item) => (
        <Item key={item.id || item.text} item={item}>
          {item.text}
        </Item>
      ))}
    </Section>
  );
}

function Segments({ items }: { items: SegmentNote[] }) {
  if (items.length === 0) return null;
  return (
    <Section title="Segment performance">
      {items.map((item) => (
        <Item key={item.id || item.segment} item={item}>
          <strong>{item.segment}:</strong> {item.notes}
        </Item>
      ))}
    </Section>
  );
}

function Metrics({ items }: { items: KeyMetric[] }) {
  if (items.length === 0) return null;
  return (
    <Section title="Key metrics">
      <table className={styles.metrics}>
        <thead>
          <tr>
            <th>Metric</th>
            <th>Value</th>
            <th>Period</th>
            <th>Context</th>
          </tr>
        </thead>
        <tbody>
          {items.map((item) => (
            <tr key={item.id || item.metric}>
              <td>
                <Item item={item}>{item.metric}</Item>
              </td>
              <td>{withUnit(item)}</td>
              <td>{item.period || "—"}</td>
              <td>{item.context || "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </Section>
  );
}

function QuestionsAndAnswers({ items }: { items: NotableQA[] }) {
  if (items.length === 0) return null;
  return (
    <Section title="Notable Q&A">
      {items.map((item) => (
        <Item key={item.id || item.question} item={item}>
          <span className={styles.qa}>
            <span>
              <strong>Q</strong>
              {item.asked_by && ` — ${item.asked_by}`}
              {item.session === "media_call" && " (media call)"}: {item.question}
            </span>
            <span>
              <strong>A:</strong> {item.answer}
            </span>
          </span>
        </Item>
      ))}
    </Section>
  );
}

/** "5.2" with unit "$ bn" -> "5.2 $ bn"; "21%" stays "21%" (as the Markdown renderer does). */
function withUnit(metric: KeyMetric): string {
  const value = metric.value.toLowerCase();
  const said = metric.unit
    .toLowerCase()
    .split(/\s+/)
    .every((part) => !part || value.includes(part));
  return said ? metric.value : `${metric.value} ${metric.unit}`;
}

function downloadJson(summary: Summary) {
  const blob = new Blob([JSON.stringify(summary, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${summary.nse_symbol ?? summary.company}-${summary.quarter ?? summary.id}.json`.replace(
    /\s+/g,
    "-",
  );
  link.click();
  URL.revokeObjectURL(url);
}
