import type { Tone } from "../types";
import styles from "./ToneBadge.module.css";

export function ToneBadge({ label }: { label: Tone["label"] | null }) {
  if (!label) return null;
  return <span className={`${styles.badge} ${styles[label]}`}>{label}</span>;
}
