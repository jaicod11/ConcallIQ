// The page: companies on the left (live "new" dots), the selected summary in the middle, a
// status footer, and toasts when summaries arrive over the WebSocket. No reload needed.
import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import { api } from "./api";
import styles from "./App.module.css";
import { CompanyList } from "./components/CompanyList";
import { ErrorBox } from "./components/ErrorBox";
import { type ActivityEvent, LiveActivity } from "./components/LiveActivity";
import { NoSummary } from "./components/NoSummary";
import { StatusPanel } from "./components/StatusPanel";
import { SummaryView } from "./components/SummaryView";
import { type Toast, Toasts } from "./components/Toasts";
import { STATUS_LABEL } from "./format";
import { type LiveStatus, useLiveFeed } from "./hooks/useLiveFeed";
import type { Company, Summary, SummaryItem } from "./types";

const MAX_ACTIVITY = 20;
export const TOAST_MS = 6_000;

const LIVE_LABEL: Record<LiveStatus, string> = {
  connecting: "Connecting…",
  live: "● Live",
  reconnecting: "Reconnecting…",
};

export default function App() {
  const [companies, setCompanies] = useState<Company[] | null>(null);
  const [companiesError, setCompaniesError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [quarters, setQuarters] = useState<SummaryItem[]>([]);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [summaryError, setSummaryError] = useState<string | null>(null);
  const [updateNote, setUpdateNote] = useState<string | null>(null);
  const [newIds, setNewIds] = useState<Set<number>>(() => new Set());
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [activity, setActivity] = useState<ActivityEvent[]>([]);
  const [refreshKey, setRefreshKey] = useState(0); // bumped by live events: status panel reloads
  const counter = useRef(0);
  const nextId = () => `local-${(counter.current += 1)}`;
  // Bumping a version re-runs the effect that loads that data (retry, or a live event).
  const [companiesVersion, reloadCompanies] = useReducer((n: number) => n + 1, 0);
  const [quartersVersion, reloadQuarters] = useReducer((n: number) => n + 1, 0);
  const openLatest = useRef(true); // when the quarters arrive, open the newest summary

  const openSummary = useCallback((summaryId: number) => {
    api
      .summary(summaryId)
      .then((loaded) => {
        setSummary(loaded);
        setSummaryError(null);
        setUpdateNote(null);
      })
      .catch((error: Error) => setSummaryError(error.message));
  }, []);

  useEffect(() => {
    let cancelled = false; // a newer load replaces this one: ignore its answer
    api
      .companies()
      .then((list) => {
        if (cancelled) return;
        setCompanies(list);
        setCompaniesError(null);
        setSelectedId((current) => current ?? firstWithSummary(list));
      })
      .catch((error: Error) => !cancelled && setCompaniesError(error.message));
    return () => {
      cancelled = true;
    };
  }, [companiesVersion]);

  useEffect(() => {
    if (selectedId === null) return;
    let cancelled = false;
    api
      .companySummaries(selectedId)
      .then((items) => {
        if (cancelled) return;
        setQuarters(items);
        if (openLatest.current && items[0]) {
          openLatest.current = false;
          openSummary(items[0].id);
        }
      })
      .catch((error: Error) => !cancelled && setSummaryError(error.message));
    return () => {
      cancelled = true;
    };
  }, [selectedId, quartersVersion, openSummary]);

  const selectCompany = (companyId: number) => {
    if (companyId === selectedId) return;
    openLatest.current = true;
    setSelectedId(companyId);
    setSummary(null);
    setQuarters([]);
    setSummaryError(null);
    setNewIds((ids) => {
      const next = new Set(ids);
      next.delete(companyId);
      return next;
    });
  };

  const dismissToast = (id: string) => setToasts((list) => list.filter((t) => t.id !== id));
  const addToast = (text: string) => {
    const id = nextId();
    setToasts((list) => [...list, { id, text }]);
    setTimeout(() => dismissToast(id), TOAST_MS);
  };
  const addActivity = (event: Omit<ActivityEvent, "id">) =>
    setActivity((list) => [{ ...event, id: nextId() }, ...list].slice(0, MAX_ACTIVITY));
  const now = () => new Date().toISOString();

  const live = useLiveFeed({
    onSummaryReady: (ready) => {
      addToast(`New summary: ${ready.company} ${ready.quarter ?? ""}`.trim());
      addActivity({ ts: now(), company: ready.company, text: STATUS_LABEL.SUMMARIZED });
      if (ready.company_id !== selectedId) {
        setNewIds((ids) => new Set(ids).add(ready.company_id));
      } else {
        openLatest.current = summary === null; // open it if nothing is open yet
        reloadQuarters();
      }
      reloadCompanies();
      setRefreshKey((key) => key + 1);
    },
    onSummaryUpdated: (updated) => {
      const reason = updated.update_reason ?? "the summary was replaced";
      if (summary?.id === updated.id) {
        setSummary(updated); // in place: no reload, no lost scroll position
        setUpdateNote(reason);
      }
      if (updated.company_id === selectedId) reloadQuarters();
      addActivity({ ts: now(), company: updated.company, text: "summary updated", reason });
      reloadCompanies();
      setRefreshKey((key) => key + 1);
    },
    onFilingEvent: ({ type, ts, data }) => {
      const status = type === "filing_detected" ? "DISCOVERED" : data.new_status;
      addActivity({ ts, company: data.company, text: status ? STATUS_LABEL[status] : type, reason: data.reason });
      setRefreshKey((key) => key + 1);
    },
  });

  const selected = companies?.find((company) => company.id === selectedId) ?? null;

  return (
    <div className={styles.app}>
      <header className={styles.top}>
        <h1>ConcallIQ</h1>
        <span className={`${styles.live} ${styles[live]}`} aria-label="Connection">
          {LIVE_LABEL[live]}
        </span>
      </header>
      <aside className={styles.sidebar}>
        {companiesError && <ErrorBox message={companiesError} onRetry={reloadCompanies} />}
        {companies === null && !companiesError && <p className={styles.note}>Loading companies…</p>}
        {companies?.length === 0 && <p className={styles.note}>No companies in the watchlist.</p>}
        {companies && (
          <CompanyList companies={companies} selectedId={selectedId} newIds={newIds} onSelect={selectCompany} />
        )}
        <LiveActivity events={activity} />
      </aside>
      <main className={styles.main}>
        <Main
          companiesError={companiesError}
          selected={selected}
          summary={summary}
          summaryError={summaryError}
          quarters={quarters}
          updateNote={updateNote}
          onSelectQuarter={openSummary}
          onRetry={() => {
            openLatest.current = true;
            reloadQuarters();
          }}
        />
      </main>
      <footer className={styles.footer}>
        <StatusPanel refreshKey={refreshKey} />
      </footer>
      <Toasts toasts={toasts} onDismiss={dismissToast} />
    </div>
  );
}

interface MainProps {
  companiesError: string | null;
  selected: Company | null;
  summary: Summary | null;
  summaryError: string | null;
  quarters: SummaryItem[];
  updateNote: string | null;
  onSelectQuarter: (summaryId: number) => void;
  onRetry: () => void;
}

/** The middle panel: the summary, or why there isn't one (yet). */
function Main({ companiesError, selected, summary, summaryError, quarters, updateNote, onSelectQuarter, onRetry }: MainProps) {
  if (companiesError) return <p className={styles.note}>Summaries can't be shown until the server answers.</p>;
  if (!selected) return <p className={styles.note}>Select a company.</p>;
  if (selected.summary_count === 0) return <NoSummary company={selected} />;
  if (summaryError) return <ErrorBox message={summaryError} onRetry={onRetry} />;
  if (!summary) return <p className={styles.note}>Loading summary…</p>;
  return <SummaryView summary={summary} quarters={quarters} onSelectQuarter={onSelectQuarter} updateNote={updateNote} />;
}

function firstWithSummary(companies: Company[]): number | null {
  return (companies.find((company) => company.summary_count > 0) ?? companies[0])?.id ?? null;
}
