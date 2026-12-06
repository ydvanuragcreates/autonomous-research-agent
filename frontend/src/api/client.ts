// Thin fetch wrapper. Same-origin only: the dev server and nginx proxy /api to the backend.
// The optional bearer token lives in sessionStorage (cleared when the tab closes) and is only ever
// sent to this origin.
import type {
  Approval,
  AuditEntry,
  McpServer,
  ModelProfile,
  Ready,
  ReportFormat,
  RunDetail,
  RunEvent,
  RunOptions,
  RunSummary,
  Session,
  SessionDetail,
  ToolCall,
  ToolInfo,
} from "./types";

const TOKEN_KEY = "research-agent.token";

export function getToken(): string {
  return sessionStorage.getItem(TOKEN_KEY) ?? "";
}

export function setToken(token: string): void {
  if (token) sessionStorage.setItem(TOKEN_KEY, token);
  else sessionStorage.removeItem(TOKEN_KEY);
  window.dispatchEvent(new Event(TOKEN_CHANGED));
}

export function authHeaders(): Record<string, string> {
  const token = getToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
}

/** Fired on window when the API refuses the token (401), and when the token changes. */
export const AUTH_REQUIRED = "ri:auth-required";
export const TOKEN_CHANGED = "ri:token-changed";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { ...authHeaders() };
  if (init.body) headers["Content-Type"] = "application/json";
  const resp = await fetch(path, { ...init, headers: { ...headers, ...(init.headers ?? {}) } });
  if (!resp.ok) {
    if (resp.status === 401) window.dispatchEvent(new Event(AUTH_REQUIRED));
    let detail = resp.statusText;
    try {
      const body = (await resp.json()) as { detail?: unknown };
      if (typeof body.detail === "string") detail = body.detail;
      else if (Array.isArray(body.detail)) detail = body.detail.map((d) => d?.msg ?? String(d)).join("; ");
    } catch {
      /* not JSON */
    }
    throw new ApiError(resp.status, detail || `HTTP ${resp.status}`);
  }
  return (await resp.json()) as T;
}

const post = <T>(path: string, body: unknown) => request<T>(path, { method: "POST", body: JSON.stringify(body) });

export const api = {
  /** 503 still carries the checks, so read the body either way. */
  ready: async (): Promise<Ready> => {
    const resp = await fetch("/ready");
    const body = (await resp.json().catch(() => ({}))) as Ready & { detail?: Ready };
    return resp.ok ? body : { status: "not_ready", ...(body.detail ?? {}) };
  },
  models: () => request<ModelProfile[]>("/api/v1/models"),
  tools: () => request<ToolInfo[]>("/api/v1/tools"),
  mcpServers: () => request<McpServer[]>("/api/v1/mcp/servers"),
  audit: (runId: string, limit = 200) => request<AuditEntry[]>(`/api/v1/audit?run_id=${runId}&limit=${limit}`),
  sessions: () => request<Session[]>("/api/v1/sessions"),
  session: (id: string) => request<SessionDetail>(`/api/v1/sessions/${id}`),
  runs: () => request<RunSummary[]>("/api/v1/runs"),
  run: (id: string) => request<RunDetail>(`/api/v1/runs/${id}`),
  events: (id: string, after = 0) => request<RunEvent[]>(`/api/v1/runs/${id}/events?after=${after}`),
  toolCalls: (id: string) => request<ToolCall[]>(`/api/v1/runs/${id}/tool-calls`),
  startRun: (objective: string, profile: string | null, options: RunOptions) =>
    post<RunSummary>("/api/v1/runs", { objective, profile, options }),
  followUp: (sessionId: string, objective: string, parentRunId: string, profile: string | null) =>
    post<RunSummary>(`/api/v1/sessions/${sessionId}/runs`, {
      objective,
      profile,
      parent_run_id: parentRunId,
    }),
  cancel: (id: string) => post<RunSummary>(`/api/v1/runs/${id}/cancel`, {}),
  clarify: (id: string, answer: string) => post<RunSummary>(`/api/v1/runs/${id}/clarification`, { answer }),
  approvals: (params: { status?: string; run_id?: string }) => {
    const q = new URLSearchParams(Object.entries(params).filter(([, v]) => v) as [string, string][]);
    return request<Approval[]>(`/api/v1/approvals?${q}`);
  },
  decide: (id: string, decision: "approve" | "reject", reason?: string) =>
    post<Approval>(`/api/v1/approvals/${id}/decision`, { decision, reason: reason || null }),
};

/** Fetches the report with the auth header and hands it to the browser as a download. */
export async function downloadReport(runId: string, format: ReportFormat): Promise<void> {
  const resp = await fetch(`/api/v1/runs/${runId}/report?format=${format}`, { headers: authHeaders() });
  if (resp.status === 401) window.dispatchEvent(new Event(AUTH_REQUIRED));
  if (!resp.ok) throw new ApiError(resp.status, `Download failed (HTTP ${resp.status})`);
  const blob = await resp.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `research-${runId.slice(0, 8)}.${format}`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function errorText(exc: unknown): string {
  return exc instanceof Error ? exc.message : String(exc);
}
