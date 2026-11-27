/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Base URL of the REST API; empty = same origin (Vite proxy in dev, the backend in production). */
  readonly VITE_API_BASE?: string;
  /** WebSocket URL; empty = ws(s)://<current host>/ws/summaries. */
  readonly VITE_WS_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
