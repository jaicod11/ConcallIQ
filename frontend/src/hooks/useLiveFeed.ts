// Follow /ws/summaries: dispatch each message to a handler, reconnect with backoff when the
// connection drops, and report the connection's state for the "live / reconnecting" badge.
import { useEffect, useRef, useState } from "react";
import { wsUrl } from "../config";
import type { Envelope, FilingEvent, Hello, Summary, UpdatedSummary } from "../types";

export type LiveStatus = "connecting" | "live" | "reconnecting";

export interface LiveHandlers {
  onHello?: (hello: Hello) => void;
  onSummaryReady?: (summary: Summary) => void;
  onSummaryUpdated?: (summary: UpdatedSummary) => void;
  /** filing_detected and filing_status_changed, for the live activity panel. */
  onFilingEvent?: (event: Envelope<FilingEvent>) => void;
}

export const FIRST_RETRY_MS = 1_000;
export const MAX_RETRY_MS = 30_000;

/** 1 s, 2 s, 4 s, ... up to 30 s between reconnection attempts. */
export function retryDelay(attempt: number): number {
  return Math.min(FIRST_RETRY_MS * 2 ** attempt, MAX_RETRY_MS);
}

export function useLiveFeed(handlers: LiveHandlers, url: string = wsUrl()): LiveStatus {
  const [status, setStatus] = useState<LiveStatus>("connecting");
  // The latest handlers, so a re-render with new handlers doesn't reconnect.
  const handlersRef = useRef(handlers);
  useEffect(() => {
    handlersRef.current = handlers;
  });

  useEffect(() => {
    let socket: WebSocket | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    let unmounted = false;

    const dispatch = (raw: string) => {
      let envelope: Envelope;
      try {
        envelope = JSON.parse(raw) as Envelope;
      } catch {
        return; // not ours: ignore
      }
      const on = handlersRef.current;
      switch (envelope.type) {
        case "hello":
          on.onHello?.(envelope.data as Hello);
          break;
        case "summary_ready":
          on.onSummaryReady?.(envelope.data as Summary);
          break;
        case "summary_updated":
          on.onSummaryUpdated?.(envelope.data as UpdatedSummary);
          break;
        case "filing_detected":
        case "filing_status_changed":
          on.onFilingEvent?.(envelope as Envelope<FilingEvent>);
          break;
        default: // ping, error
      }
    };

    const connect = () => {
      socket = new WebSocket(url);
      socket.onopen = () => {
        attempt = 0;
        setStatus("live");
      };
      socket.onmessage = (message: MessageEvent<string>) => dispatch(message.data);
      socket.onclose = () => {
        if (unmounted) return;
        setStatus("reconnecting");
        retryTimer = setTimeout(connect, retryDelay(attempt));
        attempt += 1;
      };
    };

    connect();
    return () => {
      unmounted = true;
      clearTimeout(retryTimer);
      socket?.close();
    };
  }, [url]);

  return status;
}
