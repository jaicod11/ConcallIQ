import { noSummaryNote } from "../format";
import type { Company } from "../types";
import styles from "./CompanyList.module.css";
import { ToneBadge } from "./ToneBadge";

interface Props {
  companies: Company[];
  selectedId: number | null;
  newIds: ReadonlySet<number>; // companies with a summary that arrived while watching
  onSelect: (companyId: number) => void;
}

export function CompanyList({ companies, selectedId, newIds, onSelect }: Props) {
  return (
    <nav aria-label="Companies">
      <ul className={styles.list}>
        {companies.map((company) => (
          <li key={company.id}>
            <button
              type="button"
              className={styles.company}
              aria-current={company.id === selectedId ? "true" : undefined}
              onClick={() => onSelect(company.id)}
            >
              <span className={styles.name}>
                {company.name}
                {newIds.has(company.id) && (
                  <span className={styles.newDot} title="New summary" aria-label="new summary" />
                )}
                {company.latest_fallback && (
                  <span className={styles.fallback} title="Written by a fallback model; it will be redone with the primary model">
                    fallback
                  </span>
                )}
              </span>
              <span className={styles.sector}>{company.sector}</span>
              {company.latest_quarter ? (
                <span className={styles.latest}>
                  {company.latest_quarter} <ToneBadge label={company.latest_tone} />
                </span>
              ) : (
                <span className={styles.none}>{noSummaryNote(company)}</span>
              )}
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
