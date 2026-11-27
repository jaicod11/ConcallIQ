import { formatTime } from "../format";
import styles from "./LiveActivity.module.css";

export interface ActivityEvent {
  id: string;
  ts: string;
  company: string;
  text: string; // "detected", "downloaded", "summary ready", ...
  reason?: string | null;
}

/** Recent pipeline events from the WebSocket: detected -> downloaded -> ... -> summary ready. */
export function LiveActivity({ events }: { events: ActivityEvent[] }) {
  return (
    <section className={styles.activity} aria-label="Live activity">
      <h2>Live activity</h2>
      {events.length === 0 ? (
        <p className={styles.quiet}>Quiet so far. New filings show up here as they arrive.</p>
      ) : (
        <ol>
          {events.map((event) => (
            <li key={event.id} title={event.reason ?? undefined}>
              <time>{formatTime(event.ts)}</time> <strong>{event.company}</strong> {event.text}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}
