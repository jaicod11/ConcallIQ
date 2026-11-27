// A collapsible footer: is the pipeline healthy, how much LLM budget is left today, and what
// happened to recent filings (with the reason, so DUPLICATE / SKIPPED / postponed make sense).
import { useEffect, useState } from "react";
import { api } from "../api";
import { formatTime, STATUS_LABEL } from "../format";
import type { Filing, Health } from "../types";
import styles from "./StatusPanel.module.css";

const REFRESH_MS = 60_000;

export function StatusPanel({ refreshKey }: { refreshKey: number }) {
  const [health, setHealth] = useState<Health | null>(null);
  const [filings, setFilings] = useState<Filing[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = () =>
      Promise.all([api.health(), api.filings(25)])
        .then(([nextHealth, nextFilings]) => {
          if (cancelled) return;
          setHealth(nextHealth);
          setFilings(nextFilings);
          setError(null);
        })
        .catch((reason: Error) => !cancelled && setError(reason.message));
    load();
    const timer = setInterval(load, REFRESH_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [refreshKey]); // refreshKey changes on live events: refresh then too

  return (
    <details className={styles.panel}>
      <summary>{error ? `Status unavailable: ${error}` : headline(health)}</summary>
      {health && (
        <div className={styles.body}>
          <section aria-label="Exchanges">
            <h3>Exchanges</h3>
            {!health.watcher_enabled && <p>Polling is off (WATCHER_ENABLED=false).</p>}
            <ul>
              {health.exchanges.map((exchange) => (
                <li key={exchange.exchange}>
                  {exchange.exchange}: last poll {formatTime(exchange.last_poll_at)}
                  {exchange.last_error && <span className={styles.bad}> — {exchange.last_error}</span>}
                </li>
              ))}
            </ul>
          </section>
          <section aria-label="LLM budget">
            <h3>LLM budget today</h3>
            <ul>
              {health.llm_budget.map((budget) => (
                <li key={budget.model}>
                  {budget.model}: {budget.used}/{budget.limit} used
                  {budget.failed > 0 && ` (${budget.failed} failed)`}, {budget.remaining} left
                </li>
              ))}
            </ul>
            {health.llm_budget[0] && <p>Resets at {health.llm_budget[0].resets_at_ist}.</p>}
            <p>
              {health.postponed_summaries} summaries postponed · {health.pending_upgrades} upgrades
              pending
            </p>
          </section>
          <section aria-label="Recent filings" className={styles.filings}>
            <h3>Recent filings</h3>
            <table>
              <tbody>
                {filings.map((filing) => (
                  <tr key={filing.id}>
                    <td>{formatTime(filing.announced_at)}</td>
                    <td>
                      {filing.nse_symbol ?? filing.company} · {filing.exchange}
                    </td>
                    <td>
                      {STATUS_LABEL[filing.status]}
                      {filing.canonical_id ? ` of #${filing.canonical_id}` : ""}
                    </td>
                    <td className={styles.reason}>{filing.status_reason ?? filing.subject}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        </div>
      )}
    </details>
  );
}

function headline(health: Health | null): string {
  if (!health) return "Pipeline status…";
  const primary = health.llm_budget[0];
  const budget = primary ? ` · ${primary.model} ${primary.used}/${primary.limit} today` : "";
  return (
    `Pipeline ${health.status}${budget} · ${health.postponed_summaries} postponed · ` +
    `${health.pending_upgrades} upgrades pending`
  );
}
