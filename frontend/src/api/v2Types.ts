import type { FileRef, TurnCreate } from "./types.gen";

export type * from "./types.gen";
export type { ApiError as ApiErrorBody } from "./types.gen";

export type EffortLevel =
  | "none"
  | "minimal"
  | "low"
  | "medium"
  | "high"
  | "xhigh"
  | "max";

export type SpeedTier = "standard" | "fast" | "priority" | "flex";

export type IsolationLevel = "enforced" | "partial" | "none";

export type ProviderKind =
  | "anthropic"
  | "openai_responses"
  | "openai_chat"
  | "gemini"
  | "chatgpt_plan"
  | (string & {});

export interface HealthPayload {
  status: string;
  app: string;
  version: string;
  boot_id: string;
  nonce: string;
  schema: number;
  isolation: IsolationLevel | string;
}

export interface ReadyPayload {
  ready: boolean;
  boot_id: string;
  recovery: Record<string, unknown>;
  isolation: IsolationLevel | string;
}

export interface BootPayload {
  boot_id: string;
  version: string;
  schema: number;
  isolation: IsolationLevel | string;
  ready: boolean;
  recovery: Record<string, unknown>;
  settings: Record<string, unknown>;
  projects: ProjectRow[];
}

export interface ProviderSummary {
  name: string;
  kind: ProviderKind;
  base_url: string;
  configured: boolean;
  is_local: boolean;
  credential_name?: string | null;
  models: string[];
  default_model?: string | null;
  extra_headers?: Record<string, string>;
  source?: string;
  capabilities?: {
    effort?: EffortLevel[];
    thinking?: boolean;
    speed?: SpeedTier[];
  };
}

export interface ProvidersPayload {
  providers: ProviderSummary[];
  default_provider: string | null;
  default_model: string | null;
  reviewer_model: string | null;
}

export interface ProviderProbeRequest {
  name?: string | null;
  kind?: ProviderKind;
  base_url?: string | null;
  credential_name?: string | null;
  api_key?: string | null;
  model?: string | null;
  extra_headers?: Record<string, string>;
}

export interface ProviderProbeResponse {
  ok: boolean;
  provider?: string | null;
  models?: string[];
  latency_ms?: number;
  status?: number;
  error?: string | null;
  code?: string | null;
}

export interface ChatGPTPlanModel {
  slug: string;
  display_name: string;
  effort_levels?: EffortLevel[];
  default_effort?: EffortLevel | null;
  supports_thinking?: boolean;
  supports_speed?: boolean;
}

export type ChatGPTPlanState =
  | "ready"
  | "login_required"
  | "reauthorization_required"
  | "catalog_unavailable"
  | "team_disabled"
  | "dependency_missing"
  | "unsupported_installation"
  | "authorization_unavailable";

export interface ChatGPTPlanStatusPayload {
  state: ChatGPTPlanState;
  available: boolean;
  account_id?: string | null;
  models: ChatGPTPlanModel[];
  revocation_confirmed?: boolean;
  activated_profile_id?: string | null;
  error?: string | null;
}

export interface ProjectRow {
  id: string;
  name: string;
  root_path: string;
  data_class: "normal" | "restricted";
  created_at: number;
  archived_at: number | null;
}

export interface SessionRow {
  id: string;
  project_id: string;
  parent_id: string | null;
  fork_seq: number | null;
  kind: "chat" | "subagent";
  origin: "v1" | "v063";
  readonly: 0 | 1;
  title: string;
  last_seq: number;
  created_at: number;
  updated_at: number;
  deleted_at: number | null;
  memories_preserved?: number;
  artifacts_preserved?: number;
  plain_text?: boolean;
}

export interface TurnRow {
  id: string;
  session_id: string;
  ordinal: number;
  origin: "user" | "auto" | "subagent" | "review_fix";
  auto_run_id: string | null;
  step_no: number | null;
  status: "running" | "waiting" | "done" | "failed" | "cancelled" | "interrupted";
  stop_reason: string | null;
  model: string;
  client_key: string | null;
  tokens_in: number;
  tokens_out: number;
  tokens_cache: number;
  cost_uusd: number;
  started_at: number;
  ended_at: number | null;
  attachments?: FileRef[];
}

export interface AutoRunRow {
  id: string;
  session_id: string;
  goal: string;
  done_when: string;
  state: "running" | "waiting" | "paused" | "done" | "cancelled";
  reason: string | null;
  max_steps: number;
  max_tokens: number;
  max_active_ms: number;
  max_spend_uusd: number | null;
  max_same_error: number;
  max_no_progress: number;
  max_unverified: number;
  steps: number;
  tokens: number;
  active_ms: number;
  spent_uusd: number;
  reserved_uusd: number;
  same_error: number;
  last_error_sig: string | null;
  no_progress: number;
  unverified: number;
  over_unverified: number;
  heartbeat_at: number;
  created_at: number;
  ended_at: number | null;
}

export interface ApprovalRow {
  id: string;
  project_id: string;
  session_id: string | null;
  turn_id: string | null;
  trigger:
    | "file_delete"
    | "remote_job"
    | "network"
    | "upload"
    | "install"
    | "outside_workspace"
    | "question"
    | "tool";
  rule: string;
  summary: string;
  action: Record<string, unknown> | string;
  action_sha256: string;
  status: "pending" | "approved" | "denied" | "expired";
  scope: "once" | "session" | "project";
  answer?: string | null;
  created_at?: number;
  decided_at?: number | null;
}

export interface ReviewGateSummary {
  gate: string;
  severity: "blocker" | "major_methodological" | "advisory" | (string & {});
  quote: string;
}

export interface FindingRow {
  id: string;
  review_id: string;
  source: "gate" | "model";
  rule: string;
  severity: "blocker" | "major_methodological" | "advisory";
  item_id: number | null;
  run_id: string | null;
  artifact_version_id: string | null;
  quote: string;
  evidence: unknown[];
  problem: string;
  fix: string;
  fingerprint: string;
  status: "open" | "fixed" | "dismissed";
}

export interface ReviewPayload {
  id: string;
  session_id: string;
  turn_id: string | null;
  subject_sha256: string;
  cause: "auto" | "click" | "export" | "auto_finish";
  attempt: number;
  gate_status: "pass" | "fail";
  gates: ReviewGateSummary[];
  llm_status: "running" | "done" | "timeout" | "error" | "off";
  model: string | null;
  latency_ms: number | null;
  cost_uusd: number;
  dropped: string[];
  created_at: number;
  findings: FindingRow[];
  badge: "checks_passed" | "needs_attention" | "not_checked";
  badge_note: string;
}

export interface ReportedValueRow {
  id: number;
  run_id: string;
  name: string;
  raw: string;
  value: number | null;
  unit: string | null;
  n: number | null;
  ci_low: number | null;
  ci_high: number | null;
  ci_level: number | null;
  p: number | null;
  method: string | null;
}

export interface RunRow {
  id: string;
  project_id: string;
  ledger_no: number;
  session_id: string | null;
  turn_id: string | null;
  title: string;
  lang: "python" | "r" | "bash";
  target: string;
  remote_ref: string | null;
  kernel_id: string | null;
  kernel_epoch: number;
  code_sha256: string;
  env_sha256: string | null;
  inputs: string | FileRef[];
  status: "queued" | "running" | "ok" | "error" | "interrupted" | "lost";
  error_name: string | null;
  error_sig: string | null;
  output_sha256: string | null;
  result_digest: string | null;
  cost_uusd: number;
  created_at: number;
  ended_at: number | null;
  redacted_at: number | null;
  code?: string;
  output?: string;
  reported_values?: ReportedValueRow[];
}

export interface ArtifactVersionRow {
  id: string;
  artifact_id: string;
  version_no: number;
  sha256: string;
  mime: string;
  run_id: string | null;
  meta: string | Record<string, unknown>;
  created_at: number;
}

export interface ArtifactRow {
  id: string;
  project_id: string;
  path: string;
  kind: "figure" | "table" | "document" | "code" | "data" | "other";
  title: string;
  pinned: 0 | 1;
  created_at: number;
  deleted_at: number | null;
  latest_version_id?: string | null;
  latest_version_no?: number | null;
  latest_sha256?: string | null;
  latest_mime?: string | null;
  latest_run_id?: string | null;
  version?: ArtifactVersionRow;
  versions?: ArtifactVersionRow[];
}

export interface MemoryRow {
  id: string;
  project_id: string;
  text: string;
  source: "user" | "assistant" | "v063";
  created_at: number;
  updated_at: number;
  deleted_at: number | null;
}

export interface ExportManifestEntry {
  path?: string;
  sha256?: string;
  size?: number;
  ref?: string;
}

export interface ExportRow {
  id: string;
  project_id: string;
  session_id: string | null;
  format: "html" | "zip" | "py" | "r" | "ipynb" | "qmd";
  through_seq: number | null;
  manifest: ExportManifestEntry[];
  redaction: Record<string, unknown>;
  file_sha256: string;
  size: number;
  app_version: string;
  created_at: number;
}

export interface PagedList<T> {
  items: T[];
  next: string | number | null;
}

export interface LiveBuf {
  off: number;
  text: string;
  gap: boolean;
}

export interface TurnCreateExtended extends TurnCreate {
  effort?: EffortLevel | null;
  thinking?: boolean | null;
  speed?: SpeedTier | null;
}
