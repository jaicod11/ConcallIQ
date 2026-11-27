// Where the backend is. Defaults to the page's own origin: the Vite dev server proxies /api and
// /ws to the backend, and in production the backend serves this app itself.

export const API_BASE = (import.meta.env.VITE_API_BASE ?? "").replace(/\/$/, "");

export function wsUrl(): string {
  if (import.meta.env.VITE_WS_URL) return import.meta.env.VITE_WS_URL;
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}/ws/summaries`;
}
