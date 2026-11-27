import { formatDate, STATUS_LABEL } from "../format";
import type { Company } from "../types";
import styles from "./NoSummary.module.css";

const IN_PROGRESS = new Set(["DISCOVERED", "DOWNLOADED", "EXTRACTED"]);

/** A company without a summary: say why, from its latest transcript filing. */
export function NoSummary({ company }: { company: Company }) {
  const filing = company.latest_filing;
  return (
    <section className={styles.empty} aria-label="No summary">
      <h2>{company.name}</h2>
      {!filing && <p>No transcript has been filed yet. New filings appear here as they come.</p>}
      {filing && (
        <>
          <p>
            {IN_PROGRESS.has(filing.status) && !filing.postponed
              ? "Still processing: "
              : "No summary yet: "}
            its latest transcript filing ({formatDate(filing.announced_at)}) is{" "}
            <strong>{STATUS_LABEL[filing.status]}</strong>.
          </p>
          {filing.status_reason && <p className={styles.reason}>{filing.status_reason}</p>}
        </>
      )}
    </section>
  );
}
