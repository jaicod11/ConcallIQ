// The REST API (GET /api/...). Errors come back as {"error": {"code", "message"}}.
import { API_BASE } from "./config";
import type { Company, Filing, Health, Summary, SummaryItem } from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

async function getJson<T>(path: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`);
  } catch {
    throw new ApiError(0, "unreachable", "Can't reach the ConcallIQ server. Is it running?");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(
      response.status,
      body?.error?.code ?? "http_error",
      body?.error?.message ?? `The server answered HTTP ${response.status}.`,
    );
  }
  return (await response.json()) as T;
}

export const api = {
  companies: () => getJson<Company[]>("/api/companies"),
  companySummaries: (companyId: number) =>
    getJson<SummaryItem[]>(`/api/companies/${companyId}/summaries`),
  summary: (id: number) => getJson<Summary>(`/api/summaries/${id}`),
  health: () => getJson<Health>("/api/health"),
  filings: (limit = 25) => getJson<Filing[]>(`/api/filings?limit=${limit}`),
};

export const markdownUrl = (id: number) => `${API_BASE}/api/summaries/${id}/markdown`;
