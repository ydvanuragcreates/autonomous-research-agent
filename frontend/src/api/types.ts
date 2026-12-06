// Shapes of the backend API (backend/app/api/v1). Keep in step with the Pydantic models there.

export type Phase = "queued" | "running" | "awaiting_input" | "completed" | "failed" | "cancelled";
export const TERMINAL: ReadonlySet<Phase> = new Set(["completed", "failed", "cancelled"]);

export interface AwaitingApproval {
  id: string;
  action_id: string;
  tool: string;
  permission: string;
  arguments: Record<string, unknown>;
  summary: string;
  reason: string;
}

export type Awaiting =
  | { type: "clarification"; questions: string[]; interrupt_id?: string }
  | { type: "approval"; approvals: AwaitingApproval[]; interrupt_id?: string };

export interface RunSummary {
  id: string;
  session_id: string | null;
  parent_run_id: string | null;
  objective: string;
  phase: Phase;
  awaiting: Awaiting | null;
  error: string | null;
  created_at: string;
  finished_at: string | null;
}

export interface PlanTask {
  id: string;
  title: string;
  /** What the task must find out (the planner's wording). */
  question: string;
  kind: "discover" | "research" | "analyze";
  status: "pending" | "done" | "failed" | "blocked";
  depends_on: string[];
  round: number;
  evidence: "pages" | "snippets_only" | "none" | null;
  error: string | null;
  entity: string | null;
  attribute: string | null;
  attempts: number;
}

export interface Source {
  id: string;
  url: string;
  title: string | null;
  kind: string;
  source_type: SourceType;
  /** Reliability from the kind of site (0–1). Not a relevance score. */
  score: number;
  /** The tasks that found this source. */
  task_ids: string[];
}

export type SourceType = "primary" | "reference" | "secondary" | "community" | "unknown";

export interface Finding {
  id: string;
  task_id: string;
  source_id: string;
  url: string;
  subject: string;
  attribute: string;
  value: string;
  claim: string;
  quote: string;
  quote_score: number;
  quote_verified: boolean;
  value_grounded: boolean;
  subject_grounded: boolean | null;
  verified: boolean;
  /** Why verification failed, when it did. */
  reason?: string | null;
  source_type?: SourceType;
  source_score?: number;
}

export interface CoverageCell {
  subject: string;
  attribute: string;
  status: "covered" | "weak" | "conflict" | "missing";
  finding_ids: string[];
  values: string[];
  unverified: number;
}

export interface Coverage {
  subjects: string[];
  attributes: string[];
  cells: CoverageCell[];
}

export interface Usage {
  llm_calls: number;
  input_tokens: number;
  output_tokens: number;
  cost_usd: number;
  cost_complete: boolean;
  tool_calls: number;
}

export interface ReportMetrics {
  findings: number;
  verified_findings: number;
  verification_rate: number | null;
  cited_findings: number;
  citations: number;
  uncited_paragraphs: number;
  coverage_ratio: number | null;
  conflicts: number;
}

export interface Report {
  markdown: string;
  cited_source_ids: string[];
  is_partial: boolean;
  warnings: string[];
  metrics: ReportMetrics;
}

export interface ActionProposal {
  id: string;
  approval_id: string;
  tool: string;
  permission: string;
  arguments: Record<string, unknown>;
  request: string;
  status: "proposed" | "approved" | "rejected" | "succeeded" | "failed" | "outcome_unknown" | "skipped";
  reason: string | null;
  result_preview: string;
}

export interface RunLimits {
  max_rounds: number;
  max_tool_calls: number;
  max_parallel_tasks: number;
  max_cost_usd: number | null;
  max_wall_time_s: number;
  allow_clarification: boolean;
  [key: string]: unknown;
}

export interface RunDetail extends RunSummary {
  profile: string | null;
  limits: RunLimits;
  task_spec: { goal?: string; entities?: string[]; attributes?: string[]; actions?: string[] } | null;
  round: number;
  tasks: PlanTask[];
  sources: Source[];
  findings: Finding[];
  coverage: Coverage | null;
  usage: Usage;
  stop_reason: string | null;
  report: Report | null;
  actions: ActionProposal[];
}

export interface RunEvent {
  seq: number;
  type: string;
  ts: string;
  data: Record<string, unknown>;
}

export interface ToolCall {
  id: string;
  tool: string;
  status: string;
  args_hash: string;
  attempts: number;
  duration_ms: number;
  error: string | null;
  started_at: string;
}

export type ApprovalStatus = "pending" | "approved" | "rejected" | "expired";

export interface Approval {
  id: string;
  run_id: string;
  action_id: string;
  tool: string;
  permission: string;
  arguments: Record<string, unknown>;
  summary: string;
  reason: string;
  status: ApprovalStatus;
  decided_by: string | null;
  decision_reason: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface Session {
  id: string;
  title: string;
  created_at: string;
}

export interface SessionDetail extends Session {
  runs: RunSummary[];
}

export interface ModelProfile {
  name: string;
  provider: string;
  model: string;
  available: boolean;
  is_default: boolean;
  capabilities?: Record<string, unknown>;
}

export interface RunOptions {
  max_rounds?: number;
  max_tool_calls?: number;
  max_parallel_tasks?: number;
  max_cost_usd?: number;
  allow_clarification?: boolean;
}

export type ReportFormat = "md" | "html" | "pdf";

export interface Ready {
  status?: string;
  default_profile?: string;
  provider?: string;
  checks?: Record<string, boolean>;
}

export interface ToolInfo {
  qualified_name: string;
  server: string;
  source: string;
  description: string;
  permission: string;
  enabled: boolean;
  available: boolean;
  input_schema: Record<string, unknown>;
}

export interface McpServer {
  name: string;
  transport: string;
  state: "disabled" | "connecting" | "connected" | "failed" | "stopped";
  tool_count: number;
  enabled_tool_count: number;
  protocol_version: string | null;
  last_refreshed_at: string | null;
  last_error: string | null;
}

export interface AuditEntry {
  id: number | null;
  ts: string;
  actor: string;
  event: string;
  run_id: string | null;
  details: Record<string, unknown>;
}