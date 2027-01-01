import { ApiError as V2ApiError, osd as osdFetch, v2 } from "../../api/v2Client";
import type {
  ArtifactRow as V2ArtifactRow,
  ArtifactVersionRow as V2ArtifactVersionRow,
  EffortLevel,
  PagedList,
  ProviderKind,
  RunRow,
  SpeedTier,
} from "../../api/v2Types";
import { createAsideApi } from "../aside/api";

export type { EffortLevel, ProviderKind, SpeedTier, V2ArtifactRow, V2ArtifactVersionRow, RunRow };
export { V2ApiError };

type Query = Record<string, string | number | boolean | null | undefined>;
type JsonObject = Record<string, unknown>;
type Method = "POST" | "PUT" | "PATCH" | "DELETE";

export type Scope = { project_id?: string; session_id?: string };
export type ReviewMode = "off" | "review_only" | "auto_fix";
export type ModelProfile = {
  id: string;
  provider: string;
  model: string;
  base_url?: string;
  model_fingerprint?: string;
  is_fast_tier?: boolean;
  available?: boolean;
  display_name?: string;
  availability_reason?: string;
};
export type ProviderPreset = {
  id: string;
  label: string;
  kind: ProviderKind;
  base_url: string;
  default_credential_name: string | null;
  default_model: string;
  reviewer_model: string;
  is_local: boolean;
};
export type V2ProviderEntry = {
  name: string;
  kind: ProviderKind;
  base_url: string;
  models: string[];
  has_credential: boolean;
  credential_name: string | null;
  is_local: boolean;
};
export type V2ProvidersResponse = {
  providers: V2ProviderEntry[];
  presets: ProviderPreset[];
  default_provider: string | null;
  default_model: string | null;
  reviewer_model: string | null;
  chatgpt_plan: {
    state: string;
    available: boolean;
    account_id?: string | null;
    accounts?: unknown[];
  };
  effort_levels: EffortLevel[];
  speed_tiers: SpeedTier[];
};
export type V2ProbeRequest = {
  kind?: ProviderKind;
  base_url?: string;
  credential_name?: string;
  api_key?: string;
  provider?: string;
};
export type V2ProbeModel = {
  id: string;
  display_name?: string;
  [key: string]: unknown;
};
export type V2ProbeResponse = {
  ok: boolean;
  kind?: string;
  base_url?: string;
  models: V2ProbeModel[];
  model_ids: string[];
  latency_ms?: number;
  error?: string | null;
};
export type LlmPreferences = {
  default_model: string;
  reviewer_model: string;
  effort: EffortLevel | null;
  thinking: boolean | null;
  speed: SpeedTier | null;
};
export type SessionSpecialist = {
  name: string;
  description?: string;
  reason?: string;
  source?: "custom" | "builtin";
  enabled?: boolean;
};
export type SessionSpecialistPayload = {
  ok: boolean;
  session_id: string;
  active: SessionSpecialist | null;
  available: SessionSpecialist[];
};
export type ModelSlots = {
  author_profile_id: string;
  reviewer_profile_id: string;
  review_mode: ReviewMode;
  reviewer_token_ratio_cap: number;
  max_repair_rounds: number;
  short_turn_min_tokens?: number;
  effort?: EffortLevel | null;
  thinking?: boolean | null;
  speed?: SpeedTier | null;
};
export type SlotResponse = {
  slots: ModelSlots;
  author?: ModelProfile | null;
  reviewer?: ModelProfile | null;
  /** Informative: the reviewer the backend actually resolves for L2 runs. */
  effective_reviewer_profile_id?: string | null;
  /** Informative: how the effective reviewer was chosen (explicit / auto / none / off). */
  reviewer_selection?: string;
  plan_only?: boolean;
  effective_max_repair_rounds?: number;
  effort_levels?: EffortLevel[];
  speed_tiers?: SpeedTier[];
};
export type ChatGPTPlanModel = {
  slug: string;
  display_name: string;
  default_reasoning_level?: string | null;
  supported_reasoning_levels?: string[];
  service_tiers?: string[];
  effort_levels?: EffortLevel[];
  default_effort?: EffortLevel | null;
  supports_thinking?: boolean;
  supports_speed?: boolean;
};
export type ChatGPTPlanStatus = {
  state:
    | "connected"
    | "ready"
    | "login_required"
    | "reauthorization_required"
    | "catalog_unavailable"
    | "team_disabled"
    | "dependency_missing"
    | "unsupported_installation"
    | "authorization_unavailable";
  available: boolean;
  account_id?: string | null;
  accounts?: unknown[];
  models: ChatGPTPlanModel[];
  revocation_confirmed?: boolean;
  activated_profile_id?: string | null;
  message?: string | null;
  error?: string | null;
};
export type ChatGPTPlanLoginStart = {
  ok?: boolean;
  attempt_id: string;
  mode: "loopback" | "manual";
  state: "pending";
  start_url: string;
  authorization_url: string;
  redirect_uri: string;
  expires_in: number;
};
export type ChatGPTPlanLoginStatus = {
  ok?: boolean;
  active: boolean;
  attempt_id: string | null;
  mode: "loopback" | "manual" | null;
  state: "idle" | "pending" | "completing" | "completed" | "failed" | "cancelled" | "expired";
  error?: string | null;
  account_id?: string | null;
  activated_profile_id?: string | null;
  reloaded?: boolean;
};
type Vendor = { provider: string; protocol: string; base_url: string; models: string[] };
type ModelEndpoint = { provider: string; base_url: string; api_key?: string; kind?: ProviderKind; credential_name?: string };
export type ModelResult = {
  profile_id?: string;
  model?: string;
  ok: boolean;
  text?: string;
  output?: string;
  error?: string;
  latency_ms?: number;
};

export type Anchor = {
  kind: "docx_paragraph" | "pdf_page" | "markdown_line" | "csv_cell"
    | "image" | "figure" | "table" | "chart" | "matrix" | "mol" | (string & {});
  target: string;
  index: number;
  artifact_id?: string;
  version_id?: string;
  row?: number;
  column?: string | number;
};
export type Finding = {
  severity: string;
  category: string;
  message?: string;
  evidence?: string;
  claim_quote?: string;
  claim_ref?: string;
  suggested_fix?: string;
  anchor?: Anchor;
  anchors?: Anchor[];
};
export type GateReceipt = {
  passed: boolean;
  tokens_used: number;
  findings?: Finding[];
  citation_checks?: JsonObject[];
  table_summaries?: JsonObject[];
  docx_checks?: JsonObject[];
  style_violations?: StyleViolation[];
};
export type StyleViolation = {
  line?: number;
  phrase?: string;
  pattern?: string;
  suggestion?: string;
  message?: string;
};
export type ReviewReceipt = {
  status?: string;
  reviewer_same_identity?: boolean;
  session_id?: string;
  budget?: JsonObject | null;
  anchors?: Anchor[];
  frozen_plan_hash?: string;
  candidate_text?: string;
  reviewed_candidate_sha256?: string;
  repair_rounds?: number;
  gate_receipt?: GateReceipt | null;
  findings?: Finding[];
  audit?: { verdict?: string; reviewer_calls?: number; findings?: Finding[] } | null;
  reviewer?: { findings?: Finding[] };
  stop_reason?: string;
  /** Deliverable paths this receipt actually verified (the run/gate response). */
  reviewed_artifacts?: string[];
  audit_verdict?: string;
  revision_notice?: string;
  revision_round?: number;
  version?: string;
};
export type FrozenPlan = {
  project_id: string;
  session_id: string;
  sequence: number;
  prev_hash: string;
  plan_hash: string;
  plan: JsonObject;
};
export type ReviewRigourProfile = {
  id: "brutal_peer_review" | "standard" | "strict_submission" | string;
  label_zh: string;
  label_en: string;
  description_zh: string;
  description_en: string;
};
export type ReviewPromptConfig = {
  rigor_profile: string;
  custom_reviewer_prompt: string;
  project_redlines: string;
  enable_pushback_protocol: boolean;
};
export type ReviewPromptPayload = {
  ok: boolean;
  config: ReviewPromptConfig;
  profiles: ReviewRigourProfile[];
  active_domain_pack?: {
    id: string;
    name_zh?: string;
    name_en?: string;
    review_checklist?: string[];
    system_rules?: string[];
  };
  effective_system_prompt: string;
  effective_repair_prompt: string;
};
export type WritingProfile = {
  voice_rules: string;
  default_tone: string;
  default_surface: string;
  dont_use_words: string[];
  preferred_terms: string[];
};
export type WritingProfilePayload = {
  ok: boolean;
  profile: WritingProfile;
  tones: { id: string; label_zh: string; label_en: string }[];
  surfaces: { id: string; label_zh: string; label_en: string }[];
  rendered_prompt: string;
};

export type ReviewTier = "T0" | "T1" | "T2" | "T3";
export type AsyncReviewStatus =
  | "pending"
  | "reviewing"
  | "revising"
  | "verified"
  | "completed_with_issues"
  | "l0_only"
  | "skipped"
  | "cancelled_superseded";
export type AsyncReviewConfig = {
  ok: boolean;
  enabled: boolean;
  reviewer_model: string | null;
};
export type AsyncReviewRunInput = Scope & {
  turn_id?: string;
  message_id?: string;
  artifact_id?: string;
  version_id?: string;
  task_brief?: string;
  force_tier?: ReviewTier;
};
export type AsyncReviewRunResult = {
  ok: boolean;
  session_id: string;
  status: AsyncReviewStatus | string;
  tier: ReviewTier | string;
  version: "v1" | "v2";
  findings: Finding[];
  actionable: Finding[];
  needs_user_input: Finding[];
  revision_round: number;
  revision_notice: string;
  updated_message_id?: string;
  updated_text?: string;
  gate_receipt?: GateReceipt | null;
  reviewed_artifacts?: string[];
  audit_verdict?: string;
  stop_reason?: string;
};

export type Database = { id: string; label: string; description?: string; category: string; category_label_zh: string; category_label_en?: string; default_enabled: boolean; enabled: boolean };
export type ConnectorCategory = { id: string; label_zh: string; label_en: string; total: number; enabled: number };
export type ConnectorPreference = { id: string; enabled: boolean } | { category: string; enabled: boolean } | { enabled_ids: string[] } | { reset: true };
export type LiteratureRecord = { id?: string; title?: string; doi?: string; pmid?: string; url?: string; sources?: string[] };
export type LiteratureLedger = { count: number; records: LiteratureRecord[]; bibtex: string; ris: string };
export type WebProvider = { name: string; enabled: boolean; key_count: number; ready: boolean; priority?: number };
export type WebPool = { providers?: WebProvider[]; keyless_fallback?: boolean };
export type WebProviderInput = { name: string; enabled: boolean; keys?: string[]; preserve_keys?: boolean; priority?: number };
export type McpConfig = {
  command?: string | string[];
  args?: string[];
  env?: Record<string, string>;
  url?: string;
  headers?: Record<string, string>;
  type?: string;
  transport?: string;
};
export type McpServer = McpConfig & { id: string; name?: string; label?: string; status?: string; enabled?: boolean; enabled_tools?: string[] | null; tools?: { name: string; enabled?: boolean }[] };
export type McpExport = { mcpServers: Record<string, McpConfig> };
export type McpPresetRuntime = {
  status: "managed_venv" | "system" | "uvx" | "not_installed" | "unsupported" | string;
  ready: boolean;
  platform_supported: boolean;
  unsupported_reason?: string;
  executable?: string | null;
  managed_dir?: string | null;
  managed_installed?: boolean;
  uv_available?: boolean;
  estimated_size_mb?: number;
  mode?: string;
};
export type McpInstallStatus = {
  phase: "idle" | "installing" | "ready" | "error" | string;
  message?: string;
  started_at?: number | null;
  finished_at?: number | null;
  log_tail?: string[];
  error?: string;
};
export type McpPreset = {
  id: string;
  name: string;
  label?: string;
  description?: string;
  description_en?: string;
  repository?: string;
  license?: string;
  compact_mode?: boolean;
  tool_catalog_size?: number;
  estimated_size_mb?: number;
  optional_env_keys?: string[];
  runtime: McpPresetRuntime;
  install_status: McpInstallStatus;
  installed: boolean;
  enabled: boolean;
  server_id: string;
  server?: McpServer | null;
};

export type Scheduler = "ssh_detached" | "at" | "slurm" | "pbs";
export type Runbook = {
  provider: string;
  memory_md: string;
  memory_rev: number;
  environments: string[];
  data_roots: string[];
  scheduler: Scheduler;
  remote_residency_threshold_mb: number;
};
export type SshHost = {
  alias: string;
  provider?: string;
  hostname?: string;
  user?: string;
  port?: number;
  proxy_jump?: string;
  identity_file?: string;
  status?: string;
  managed?: boolean;
  registered?: boolean;
  gpus?: string | null;
  gpu_count?: number;
  runbook?: Runbook;
};
export type SshKeyInfo = {
  has_key: boolean;
  key_path?: string | null;
  public_key?: string | null;
  fingerprint?: string | null;
  install_command?: string | null;
  custom_identity_file?: string | null;
  missing_public_key?: boolean;
  ssh_available?: boolean;
  keygen_available?: boolean;
};
export type SshHostUpsertInput = {
  alias: string;
  hostname: string;
  user: string;
  port?: number;
  identity_file?: string;
  proxy_jump?: string;
  test?: boolean;
};
export type SshTestResult = {
  ok: boolean;
  alias: string;
  os?: string | null;
  cpus?: number;
  mem_mb?: number;
  gpus?: string | null;
  gpu_count?: number;
  environments?: string[];
  error_code?: string;
  error?: string;
  hint_zh?: string;
  hint_en?: string;
  hosts?: SshHost[];
  runbooks?: Runbook[];
};
export type NimModel = { id: string; label?: string; name?: string; description?: string; input_schema?: JsonObject };
export type NimStatus = { configured?: boolean; masked?: string; source?: string };
export type LocalHostInfo = {
  os_label: string;
  python_version: string;
  cpu: { cores: number; load_1m: number | null; load_5m: number | null; load_15m: number | null };
  memory: { total_gb: number | null; used_gb: number | null; available_gb: number | null; used_pct: number | null };
  disk: { total_gb: number; used_gb: number; free_gb: number; used_pct: number };
  gpu: { available: boolean; name: string | null; count: number };
  sandbox: { backend: string; available: boolean };
  active_kernels: number;
  environments: {
    name: string;
    language: string;
    version?: string;
    package_count?: number;
    runnable: boolean;
    is_conda?: boolean;
    builtin?: boolean;
  }[];
};
export type NimResult = {
  status?: string;
  request_id?: string;
  artifacts?: { filename?: string; path?: string; sha256?: string }[];
  result?: unknown;
  output?: unknown;
};

export type DocumentInput = { path: string } & Scope & { artifact_id?: string; version_id?: string };
export type OsdCapabilities = {
  ok?: boolean;
  local_project_folders?: boolean;
  local_project_folders_enabled?: boolean;
  sandbox_mode?: string;
  async_review_enabled?: boolean;
  tex_compile_available?: boolean;
  pdf_render_available?: boolean;
  [key: string]: unknown;
};
export type LatexCompileResult = {
  ok: boolean;
  log?: string;
  pdf_artifact?: { id?: string; artifact_id?: string; version_id?: string; filename?: string };
  error?: string;
};
export type Paragraph = { index: number; style?: string; text: string; citation_count?: number; citations?: unknown[] };
export type PdfPage = { page_number: number; text: string; char_count?: number };
export type PdfMatch = { page_number: number; start?: number; end?: number; text?: string; quote?: string };
export type ScienceExportInclude = Record<"notebook" | "artifacts" | "provenance" | "frozen_plan" | "review_receipt" | "aside", boolean>;
export type ScienceExport = { path?: string; filename?: string; sha256?: string; download_url?: string; artifact?: { url?: string } };

export type Tier = "stated" | "observed" | "inferred" | "hypothesis";
export type MemoryScope = "profile" | "project" | "artifact" | "frame";
export type EvidenceMemory = {
  id: number | string;
  body: string;
  evidence_tier: Tier;
  scope?: MemoryScope;
  project_id?: string;
  subject_project_id?: string;
  origin?: string;
  superseded_by?: number | string | null;
};
type ArchiveFilterKind = "project" | "memory" | "message" | "compaction" | "artifact";
export type ArchiveKind = ArchiveFilterKind | (string & {});
export type ArchiveHit = {
  id?: string | number;
  ref_id?: string;
  kind: ArchiveKind;
  snippet: string;
  project_id?: string;
  frame_id?: string;
  artifact_id?: string;
  title?: string;
};
type MigrationCounts = Partial<Record<"projects" | "memories" | "frames" | "compaction_slices" | "artifacts", number>>;
type ImportCounts = Partial<Record<`${keyof MigrationCounts}_imported`, number>>;

export type DomainPack = {
  id: string;
  title?: string;
  name?: string;
  name_zh?: string;
  name_en?: string;
  description?: string;
  system_rules?: string[];
  review_checklist?: string[];
  banned_phrases?: string[];
  default_connectors?: string[];
  recommended_skill_ids?: string[];
  require_frozen_plan?: boolean;
};
export type ImportedSkill = { name: string; description?: string; enabled?: boolean };
export type GitHubPreviewSkill = {
  name: string;
  description?: string;
  license?: string;
  source_entry?: string;
  permitted: boolean;
  blocked_reason?: string | null;
  already_installed?: boolean;
  update_available?: boolean;
};
export type GitHubBundle = {
  repo: string;
  ref: string;
  imported_at?: string;
  update_available?: boolean;
  skills: {
    name: string;
    license?: string;
    imported_sha256?: string;
    enabled?: boolean;
    update_available?: boolean;
  }[];
};

function buildSuffix(query?: Query): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value != null && value !== "") params.set(key, String(value));
  }
  return params.size ? `?${params}` : "";
}

async function request<T>(
  path: string,
  options: { method?: Method; body?: object; query?: Query; signal?: AbortSignal; timeoutMs?: number } = {},
): Promise<T> {
  const suffix = buildSuffix(options.query);
  const fullPath = `/osd${path}${suffix}` as `/osd/${string}`;
  const res = await osdFetch<T>(fullPath, {
    method: options.method ?? "GET",
    body: options.body,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
  if (res.data === undefined || res.data === null) {
    throw new Error("服务器未返回有效的 JSON");
  }
  return res.data;
}

function get<T>(path: string, signal?: AbortSignal, query?: Query, timeoutMs?: number) {
  return request<T>(path, { signal, query, timeoutMs });
}
function send<T>(path: string, body: object, method: Method = "POST", query?: Query, timeoutMs?: number) {
  return request<T>(path, { method, body, query, timeoutMs });
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function coerceProviderKind(raw?: string): ProviderKind {
  const val = String(raw || "").trim().toLowerCase();
  if (val === "anthropic" || val === "claude") return "anthropic";
  if (val === "openai_responses") return "openai_responses";
  if (val === "gemini") return "gemini";
  if (val === "chatgpt_plan" || val === "codex_oauth") return "chatgpt_plan";
  return "openai_chat";
}

function buildProfilesFromV2(resp: V2ProvidersResponse): ModelProfile[] {
  const list: ModelProfile[] = [];
  const seen = new Set<string>();
  const add = (profile: ModelProfile) => {
    if (!profile.id || seen.has(profile.id)) return;
    seen.add(profile.id);
    list.push(profile);
  };
  const presetsById = new Map((resp.presets ?? []).map((p) => [p.id, p]));
  const planReady = Boolean(
    resp.chatgpt_plan &&
      (resp.chatgpt_plan.available ||
        resp.chatgpt_plan.state === "connected" ||
        resp.chatgpt_plan.state === "ready"),
  );
  for (const prov of resp.providers ?? []) {
    const isPlan = prov.kind === "chatgpt_plan";
    const available = isPlan ? planReady || prov.has_credential : prov.has_credential || prov.is_local;
    const preset = presetsById.get(prov.name);
    const modelIds = prov.models?.length
      ? prov.models
      : [preset?.default_model, preset?.reviewer_model].filter((m): m is string => Boolean(m));
    for (const modelId of modelIds) {
      const qualified = modelId.includes("/") ? modelId : `${prov.name}/${modelId}`;
      add({
        id: qualified,
        provider: prov.name,
        model: modelId,
        base_url: prov.base_url,
        available,
        availability_reason: isPlan && !available ? "reauthorization_required" : undefined,
        is_fast_tier: Boolean(preset?.reviewer_model && modelId === preset.reviewer_model) || /flash|mini|fast|haiku|luna/i.test(modelId),
        display_name: modelId,
      });
    }
  }
  for (const extra of [resp.default_model, resp.reviewer_model]) {
    if (extra && extra !== "default" && !seen.has(extra)) {
      const [provPart, ...rest] = extra.split("/");
      const hasSlash = rest.length > 0;
      const provName = (hasSlash ? provPart : null) || resp.default_provider || "default";
      const matched = (resp.providers ?? []).find((p) => p.name === provName);
      add({
        id: extra,
        provider: provName,
        model: hasSlash ? rest.join("/") : extra,
        base_url: matched?.base_url,
        available: matched ? matched.has_credential || matched.is_local : true,
        display_name: hasSlash ? rest.join("/") : extra,
      });
    }
  }
  return list;
}

function readLlmPrefsFromSettings(
  settings: Record<string, unknown>,
  prov: V2ProvidersResponse | null,
): LlmPreferences {
  const llm = asRecord(settings.llm) ?? {};
  const defaultModel = String(
    settings["llm.default_model"] ??
      settings.default_model ??
      llm.default_model ??
      prov?.default_model ??
      "",
  );
  const reviewerModel = String(
    settings["llm.reviewer_model"] ??
      settings.reviewer_model ??
      llm.reviewer_model ??
      prov?.reviewer_model ??
      "",
  );
  const rawEffort = settings["llm.effort"] ?? llm.effort;
  const effort = typeof rawEffort === "string" && rawEffort.trim()
    ? (rawEffort.trim() as EffortLevel)
    : null;
  const rawThinking = settings["llm.thinking"] ?? llm.thinking;
  const thinking = typeof rawThinking === "boolean" ? rawThinking : null;
  const rawSpeed = settings["llm.speed"] ?? llm.speed;
  const speed = typeof rawSpeed === "string" && rawSpeed.trim()
    ? (rawSpeed.trim() as SpeedTier)
    : null;
  return { default_model: defaultModel, reviewer_model: reviewerModel, effort, thinking, speed };
}

function buildSlotResponse(
  prov: V2ProvidersResponse,
  settings: Record<string, unknown>,
): SlotResponse {
  const prefs = readLlmPrefsFromSettings(settings, prov);
  const profiles = buildProfilesFromV2(prov);
  const reviewObj = asRecord(settings.review) ?? {};
  const reviewModeRaw = settings["review.mode"] ?? reviewObj.mode;
  const reviewMode: ReviewMode =
    reviewModeRaw === "off" || reviewModeRaw === "review_only" || reviewModeRaw === "auto_fix"
      ? reviewModeRaw
      : "auto_fix";
  const ratioRaw = Number(settings["review.reviewer_token_ratio_cap"] ?? reviewObj.reviewer_token_ratio_cap);
  const roundsRaw = Number(settings["review.max_repair_rounds"] ?? reviewObj.max_repair_rounds);
  const shortMinRaw = Number(settings["review.short_turn_min_tokens"] ?? reviewObj.short_turn_min_tokens);

  const author =
    profiles.find((p) => p.id === prefs.default_model || p.model === prefs.default_model) ??
    (prefs.default_model
      ? {
          id: prefs.default_model,
          provider: prov.default_provider || "default",
          model: prefs.default_model,
          available: true,
          display_name: prefs.default_model,
        }
      : null);
  const reviewer =
    profiles.find((p) => p.id === prefs.reviewer_model || p.model === prefs.reviewer_model) ?? null;

  const planReady = Boolean(
    prov.chatgpt_plan &&
      (prov.chatgpt_plan.available ||
        prov.chatgpt_plan.state === "connected" ||
        prov.chatgpt_plan.state === "ready"),
  );
  const hasOtherProvider = (prov.providers ?? []).some(
    (p) => p.kind !== "chatgpt_plan" && (p.has_credential || p.is_local),
  );
  const planOnly = planReady && !hasOtherProvider;
  const maxRounds = Number.isFinite(roundsRaw) && roundsRaw >= 0 ? roundsRaw : 5;
  const autoReviewer =
    reviewMode !== "off" && !prefs.reviewer_model
      ? (profiles.find((p) => p.available !== false && p.id !== author?.id && p.is_fast_tier) ??
        profiles.find((p) => p.available !== false && p.id !== author?.id) ??
        null)
      : null;

  return {
    slots: {
      author_profile_id: author?.id ?? prefs.default_model,
      reviewer_profile_id: reviewer?.id ?? prefs.reviewer_model,
      review_mode: reviewMode,
      reviewer_token_ratio_cap: Number.isFinite(ratioRaw) && ratioRaw > 0 ? ratioRaw : 0.15,
      max_repair_rounds: maxRounds,
      short_turn_min_tokens: Number.isFinite(shortMinRaw) && shortMinRaw >= 0 ? shortMinRaw : 0,
      effort: prefs.effort,
      thinking: prefs.thinking,
      speed: prefs.speed,
    },
    author,
    reviewer,
    effective_reviewer_profile_id:
      reviewMode === "off" ? null : (reviewer?.id ?? autoReviewer?.id ?? null),
    reviewer_selection:
      reviewMode === "off"
        ? "off"
        : prefs.reviewer_model
          ? "explicit"
          : autoReviewer
            ? "auto"
            : "none",
    plan_only: planOnly,
    effective_max_repair_rounds: planOnly ? Math.min(maxRounds, 2) : maxRounds,
    effort_levels: prov.effort_levels,
    speed_tiers: prov.speed_tiers,
  };
}

export function isPlanConnected(status?: Pick<ChatGPTPlanStatus, "state" | "available"> | null): boolean {
  if (!status) return false;
  return status.available === true || status.state === "connected" || status.state === "ready";
}

export const osd = {
  aside: createAsideApi(request),
  health: (signal?: AbortSignal) => get<{ ok: boolean; product: string; version: string }>("/health", signal),
  capabilities: (signal?: AbortSignal) => get<OsdCapabilities>("/capabilities", signal),
  providers: {
    list: async (signal?: AbortSignal): Promise<V2ProvidersResponse> => {
      const { data } = await v2<V2ProvidersResponse>("/v2/providers", { signal });
      return data;
    },
    probe: async (body: V2ProbeRequest, signal?: AbortSignal): Promise<V2ProbeResponse> => {
      // Strictly send only fields accepted by ProviderProbeBody (forbid_unknown_fields=True).
      const payload: V2ProbeRequest = {};
      if (body.kind) payload.kind = body.kind;
      if (body.base_url !== undefined && body.base_url !== "") payload.base_url = body.base_url;
      if (body.credential_name !== undefined && body.credential_name !== "") {
        payload.credential_name = body.credential_name;
      }
      if (body.api_key !== undefined && body.api_key !== "") payload.api_key = body.api_key;
      if (body.provider !== undefined && body.provider !== "") payload.provider = body.provider;
      const { data } = await v2<V2ProbeResponse>("/v2/providers/probe", {
        method: "POST",
        body: payload,
        signal,
        timeoutMs: 90_000,
      });
      return data;
    },
  },
  credentials: {
    list: async (signal?: AbortSignal): Promise<{ names: string[] }> => {
      const { data } = await v2<{ names: string[] }>("/v2/credentials", { signal });
      return data;
    },
    put: async (name: string, value: string): Promise<{ name: string; stored: boolean }> => {
      const { data } = await v2<{ name: string; stored: boolean }>(
        `/v2/credentials/${encodeURIComponent(name)}`,
        { method: "PUT", body: { value } },
      );
      return data;
    },
    delete: async (name: string): Promise<{ name: string; deleted: boolean }> => {
      const { data } = await v2<{ name: string; deleted: boolean }>(
        `/v2/credentials/${encodeURIComponent(name)}`,
        { method: "DELETE" },
      );
      return data;
    },
  },
  settings: {
    get: async (signal?: AbortSignal): Promise<{ settings: Record<string, unknown> }> => {
      const { data } = await v2<{ settings: Record<string, unknown> }>("/v2/settings", { signal });
      return data;
    },
    patch: async (updates: Record<string, unknown>): Promise<{ settings: Record<string, unknown> }> => {
      const { data } = await v2<{ settings: Record<string, unknown> }>("/v2/settings", {
        method: "PATCH",
        body: updates,
      });
      return data;
    },
  },
  artifacts: {
    listProject: async (pid: string, signal?: AbortSignal): Promise<PagedList<V2ArtifactRow>> => {
      const { data } = await v2<PagedList<V2ArtifactRow>>(
        `/v2/projects/${encodeURIComponent(pid)}/artifacts`,
        { signal },
      );
      return data;
    },
    get: async (aid: string, signal?: AbortSignal): Promise<V2ArtifactRow> => {
      const { data } = await v2<V2ArtifactRow>(`/v2/artifacts/${encodeURIComponent(aid)}`, { signal });
      return data;
    },
    versions: async (aid: string, signal?: AbortSignal): Promise<PagedList<V2ArtifactVersionRow>> => {
      const { data } = await v2<PagedList<V2ArtifactVersionRow>>(
        `/v2/artifacts/${encodeURIComponent(aid)}/versions`,
        { signal },
      );
      return data;
    },
    restore: async (aid: string, versionNo: number): Promise<V2ArtifactVersionRow> => {
      const { data } = await v2<V2ArtifactVersionRow>(
        `/v2/artifacts/${encodeURIComponent(aid)}/restore`,
        { method: "POST", body: { version_no: versionNo } },
      );
      return data;
    },
    blobUrl: (sha: string): string => `/v2/blobs/${encodeURIComponent(sha.toLowerCase())}`,
    getFile: async (pid: string, path: string, signal?: AbortSignal) =>
      v2<string>(`/v2/projects/${encodeURIComponent(pid)}/file?path=${encodeURIComponent(path)}`, { signal }),
    putFile: async (pid: string, path: string, content: string, ifMatch?: string) =>
      v2<{ path: string; size: number; sha256: string }>(
        `/v2/projects/${encodeURIComponent(pid)}/file?path=${encodeURIComponent(path)}`,
        { method: "PUT", raw: content, ifMatch },
      ),
  },
  runs: {
    listSession: async (sid: string, signal?: AbortSignal): Promise<PagedList<RunRow>> => {
      const { data } = await v2<PagedList<RunRow>>(
        `/v2/sessions/${encodeURIComponent(sid)}/runs`,
        { signal },
      );
      return data;
    },
    createSessionRun: async (
      sid: string,
      body: { lang: "python" | "r" | "bash"; code: string; title?: string },
    ): Promise<RunRow> => {
      const { data } = await v2<RunRow>(
        `/v2/sessions/${encodeURIComponent(sid)}/runs`,
        { method: "POST", body },
      );
      return data;
    },
    get: async (rid: string, signal?: AbortSignal): Promise<RunRow> => {
      const { data } = await v2<RunRow>(`/v2/runs/${encodeURIComponent(rid)}`, { signal });
      return data;
    },
    restartKernel: async (sid: string, lang: "python" | "r" = "python") => {
      const { data } = await v2<{ kernel_id: string; lang: string; kernel_epoch: number; restarted: boolean }>(
        `/v2/sessions/${encodeURIComponent(sid)}/kernel/restart`,
        { method: "POST", body: { lang } },
      );
      return data;
    },
    interruptKernel: async (sid: string, lang: "python" | "r" = "python") => {
      const { data } = await v2<{ kernel_id: string; lang: string; interrupted: boolean }>(
        `/v2/sessions/${encodeURIComponent(sid)}/kernel/interrupt`,
        { method: "POST", body: { lang } },
      );
      return data;
    },
  },
  models: {
    catalog: async (signal?: AbortSignal): Promise<{ catalog: Vendor[] }> => {
      const prov = await osd.providers.list(signal);
      return {
        catalog: (prov.presets ?? []).map((p) => ({
          provider: p.id,
          protocol: p.kind,
          base_url: p.base_url,
          models: [p.default_model, p.reviewer_model].filter(Boolean),
        })),
      };
    },
    chatgptPlan: async (signal?: AbortSignal, refresh = false): Promise<ChatGPTPlanStatus> => {
      const path = refresh ? "/v2/auth/chatgpt-plan?refresh=1" : "/v2/auth/chatgpt-plan";
      const { data } = await v2<ChatGPTPlanStatus>(path, { signal });
      return data;
    },
    startChatGPTPlanLogin: async (
      body: { mode?: "loopback" | "manual"; reconsent?: boolean; add?: boolean; account?: string; timeout?: number } = {},
    ): Promise<ChatGPTPlanLoginStart> => {
      const { data } = await v2<ChatGPTPlanLoginStart>("/v2/auth/chatgpt-plan/login/start", {
        method: "POST",
        body,
      });
      return data;
    },
    chatGPTPlanLoginStatus: async (signal?: AbortSignal): Promise<ChatGPTPlanLoginStatus> => {
      const { data } = await v2<ChatGPTPlanLoginStatus>("/v2/auth/chatgpt-plan/login/status", { signal });
      return data;
    },
    completeChatGPTPlanLogin: async (attempt_id: string, callback_url: string): Promise<ChatGPTPlanStatus> => {
      const { data } = await v2<ChatGPTPlanStatus>("/v2/auth/chatgpt-plan/login/complete", {
        method: "POST",
        body: { attempt_id, callback_url },
      });
      return data;
    },
    cancelChatGPTPlanLogin: async (): Promise<ChatGPTPlanLoginStatus> => {
      const { data } = await v2<ChatGPTPlanLoginStatus>("/v2/auth/chatgpt-plan/login/cancel", {
        method: "POST",
        body: {},
      });
      return data;
    },
    disconnectChatGPTPlan: async (account?: string): Promise<ChatGPTPlanStatus> => {
      const { data } = await v2<ChatGPTPlanStatus>("/v2/auth/chatgpt-plan/disconnect", {
        method: "POST",
        body: account ? { account } : {},
      });
      return data;
    },
    profiles: async (signal?: AbortSignal): Promise<{ profiles: ModelProfile[] }> => {
      const prov = await osd.providers.list(signal);
      return { profiles: buildProfilesFromV2(prov) };
    },
    slots: async (signal?: AbortSignal): Promise<SlotResponse> => {
      const [prov, settingsRes] = await Promise.all([
        osd.providers.list(signal),
        osd.settings.get(signal).catch(() => ({ settings: {} })),
      ]);
      return buildSlotResponse(prov, settingsRes.settings ?? {});
    },
    setSlots: async (slots: Partial<ModelSlots>): Promise<SlotResponse> => {
      const patch: Record<string, unknown> = {};
      if (slots.author_profile_id !== undefined) {
        patch["llm.default_model"] = slots.author_profile_id;
        patch.default_model = slots.author_profile_id;
      }
      if (slots.reviewer_profile_id !== undefined) {
        patch["llm.reviewer_model"] = slots.reviewer_profile_id;
        patch.reviewer_model = slots.reviewer_profile_id;
      }
      if (slots.effort !== undefined) patch["llm.effort"] = slots.effort;
      if (slots.thinking !== undefined) patch["llm.thinking"] = slots.thinking;
      if (slots.speed !== undefined) patch["llm.speed"] = slots.speed;
      if (slots.review_mode !== undefined) patch["review.mode"] = slots.review_mode;
      if (slots.reviewer_token_ratio_cap !== undefined) {
        patch["review.reviewer_token_ratio_cap"] = slots.reviewer_token_ratio_cap;
      }
      if (slots.max_repair_rounds !== undefined) {
        patch["review.max_repair_rounds"] = slots.max_repair_rounds;
      }
      if (slots.short_turn_min_tokens !== undefined) {
        patch["review.short_turn_min_tokens"] = slots.short_turn_min_tokens;
      }
      const { settings } = await osd.settings.patch(patch);
      const prov = await osd.providers.list();
      return buildSlotResponse(prov, settings ?? {});
    },
    discover: async (body: ModelEndpoint): Promise<{ models: string[] }> => {
      const res = await osd.providers.probe({
        kind: body.kind ?? coerceProviderKind(body.provider),
        base_url: body.base_url,
        api_key: body.api_key,
        credential_name: body.credential_name,
      });
      if (!res.ok) throw new Error(res.error || "Model discovery failed");
      return { models: res.model_ids ?? res.models.map((m) => m.id) };
    },
    probe: async (body: { profile_id: string } | (ModelEndpoint & { model: string })): Promise<ModelResult> => {
      const req: V2ProbeRequest =
        "profile_id" in body
          ? { provider: body.profile_id.split("/", 1)[0] }
          : {
              kind: body.kind ?? coerceProviderKind(body.provider),
              base_url: body.base_url,
              api_key: body.api_key,
              credential_name: body.credential_name,
            };
      const res = await osd.providers.probe(req);
      return {
        profile_id: "profile_id" in body ? body.profile_id : undefined,
        model: "model" in body ? body.model : res.model_ids?.[0],
        ok: res.ok,
        error: res.error ?? undefined,
        latency_ms: res.latency_ms,
      };
    },
    compare: (profileIds: [string, string], prompt: string) =>
      send<{ results: ModelResult[] }>("/models/compare", { profile_ids: profileIds, prompt }, "POST", undefined, 180_000),
  },
  review: {
    sessionLatest: (sessionId: string, signal?: AbortSignal) =>
      get<ReviewReceipt>("/review/session-latest", signal, { session_id: sessionId }),
    check: (body: Scope & { candidate_text: string; declared_artifacts: string[]; domain_pack?: string; user_prompt?: string; author_tokens?: number }) =>
      send<ReviewReceipt>("/review/check", body, "POST", undefined, 180_000),
    lintStyle: (text: string) => send<{ violations: StyleViolation[]; passed?: boolean }>("/review/lint-style", { text }),
    freezePlan: (scope: Scope, plan: JsonObject) => send<{ record?: FrozenPlan; plan?: FrozenPlan }>("/review/freeze-plan", { ...scope, plan }),
    plans: (scope: Scope, signal?: AbortSignal) => get<{ plans: FrozenPlan[]; valid?: boolean; verified?: boolean }>("/review/plans", signal, scope),
    getPrompt: (domainPack?: string, signal?: AbortSignal) =>
      get<ReviewPromptPayload>("/review/prompt", signal, domainPack ? { domain_pack: domainPack } : undefined),
    setPrompt: (patch: Partial<ReviewPromptConfig> & { domain_pack?: string }) =>
      send<ReviewPromptPayload>("/review/prompt", patch, "PUT"),
    getWritingProfile: (signal?: AbortSignal) =>
      get<WritingProfilePayload>("/review/writing-profile", signal),
    saveWritingProfile: (patch: Partial<WritingProfile> & { learn_dont_use?: string[] }) =>
      send<WritingProfilePayload>("/review/writing-profile", patch, "PUT"),
    getAsyncConfig: (signal?: AbortSignal) =>
      get<AsyncReviewConfig>("/review/async-config", signal),
    setAsyncConfig: (patch: { enabled?: boolean; reviewer_model?: string | null }) =>
      send<AsyncReviewConfig>("/review/async-config", patch, "PUT"),
    run: (body: AsyncReviewRunInput) => send<AsyncReviewRunResult>("/review/run", body, "POST", undefined, 240_000),
  },
  connectors: {
    catalog: (signal?: AbortSignal) => get<{ count: number; enabled_count: number; categories: ConnectorCategory[]; databases: Database[] }>("/connectors/catalog", signal),
    setPreference: (preference: ConnectorPreference) => send<{ databases: Database[] }>("/connectors/preferences", preference, "PUT"),
    search: (database: string, query: string) => send<{ count: number; results: LiteratureRecord[] }>("/connectors/search", { database, query }, "POST", undefined, 60_000),
    verifyCitation: (body: { doi: string } | { pmid: string }) => send<JsonObject>("/connectors/verify-citation", body, "POST", undefined, 60_000),
    literatureReview: (query: string, scope: Scope) => send<LiteratureLedger>("/connectors/literature-review", { query, ...scope }, "POST", undefined, 120_000),
    webPool: (signal?: AbortSignal) => get<{ web_pool: WebPool | WebProvider[] }>("/connectors/web-pool", signal),
    setWebPool: (webPool: { providers: WebProviderInput[]; keyless_fallback: boolean }) => send<{ web_pool: WebPool }>("/connectors/web-pool", { web_pool: webPool }, "PUT"),
    testWebPool: (query: string, limit = 5) => send<{ count?: number; results: LiteratureRecord[] }>("/connectors/web-pool/test", { query, limit }, "POST", undefined, 60_000),
  },
  mcp: {
    presets: (signal?: AbortSignal) => get<{ presets: McpPreset[]; templates?: McpPreset[]; count?: number }>("/mcp/presets", signal),
    presetStatus: (id: string, signal?: AbortSignal) =>
      get<{ preset: McpPreset | null; runtime: McpPresetRuntime; install_status: McpInstallStatus; server: McpServer | null }>(
        `/mcp/presets/${encodeURIComponent(id)}/status`,
        signal,
      ),
    installPreset: (id: string) =>
      send<{ ok: boolean; preset_id: string; runtime: McpPresetRuntime; install_status: McpInstallStatus; server: McpServer | null }>(
        `/mcp/presets/${encodeURIComponent(id)}/install`,
        {},
      ),
    uninstallPresetRuntime: (id: string) =>
      request<{ ok: boolean; removed: boolean; runtime: McpPresetRuntime; install_status: McpInstallStatus; server: McpServer | null }>(
        `/mcp/presets/${encodeURIComponent(id)}/runtime`,
        { method: "DELETE" },
      ),
    servers: (signal?: AbortSignal) => get<{ servers: McpServer[] }>("/mcp/servers", signal),
    addServer: (server: McpServer | { preset: string; id?: string; enabled?: boolean }) => send<{ server: McpServer }>("/mcp/servers", server),
    updateServer: (id: string, patch: Partial<McpServer>) => send<{ server: McpServer }>(`/mcp/servers/${encodeURIComponent(id)}`, patch, "PATCH"),
    deleteServer: (id: string) => request<{ deleted: boolean }>(`/mcp/servers/${encodeURIComponent(id)}`, { method: "DELETE" }),
    toggleTool: (server: McpServer, name: string, enabled: boolean) => {
      const current = server.enabled_tools ?? (server.tools ?? []).map((tool) => tool.name);
      const enabled_tools = enabled ? Array.from(new Set([...current, name])) : current.filter((tool) => tool !== name);
      return send<{ server: McpServer }>(`/mcp/servers/${encodeURIComponent(server.id)}`, { enabled_tools }, "PATCH");
    },
    importJson: (config: McpExport) => send<{ imported?: unknown; servers?: McpServer[] }>("/mcp/import-json", config),
    exportJson: () => get<McpExport>("/mcp/export-json"),
    probe: (id: string) => send<{ ok?: boolean; status?: string; error?: string; tools?: { name: string }[] }>(`/mcp/servers/${encodeURIComponent(id)}/probe`, {}, "POST", undefined, 260_000),
  },
  compute: {
    localHost: (signal?: AbortSignal) => get<LocalHostInfo>("/compute/local-host", signal),
    sshKey: (signal?: AbortSignal, identityFile?: string) =>
      get<SshKeyInfo>("/compute/ssh-key", signal, identityFile ? { identity_file: identityFile } : undefined),
    createSshKey: () => send<SshKeyInfo>("/compute/ssh-key", {}),
    sshHosts: (signal?: AbortSignal) => get<{ hosts: SshHost[]; runbooks?: Runbook[] }>("/compute/ssh-hosts", signal),
    addSshHost: (body: SshHostUpsertInput) =>
      send<{ ok: boolean; host: SshHost; test?: SshTestResult | null; hosts: SshHost[]; runbooks?: Runbook[] }>("/compute/ssh-hosts", body, "POST", undefined, 60_000),
    testSshHost: (alias: string) => send<SshTestResult>("/compute/ssh-hosts/test", { alias }, "POST", undefined, 60_000),
    deleteSshHost: (alias: string) =>
      request<{ ok: boolean; alias: string; hosts?: SshHost[]; runbooks?: Runbook[] }>("/compute/ssh-hosts", {
        method: "DELETE",
        query: { alias },
      }),
    runbook: (provider: string, signal?: AbortSignal) => get<{ runbook?: Runbook } & Partial<Runbook>>("/compute/runbook", signal, { provider }),
    saveRunbook: (book: Omit<Runbook, "memory_rev">) => send<{ runbook?: Runbook } & Partial<Runbook>>("/compute/runbook", { ...book, mode: "update" }, "PUT", { provider: book.provider }),
    nimCatalog: (signal?: AbortSignal) => get<{ models?: NimModel[]; catalog?: NimModel[]; key_status?: NimStatus }>("/compute/bionemo/catalog", signal),
    nimKey: (apiKey: string) => send<NimStatus & { key_status?: NimStatus }>("/compute/bionemo/key", { api_key: apiKey }, "PUT"),
    nimInvoke: (body: Scope & { model: string; inputs?: JsonObject; request_id?: string }) => send<NimResult>("/compute/bionemo/invoke", body, "POST", undefined, 180_000),
  },
  docs: {
    inspectDocx: (body: DocumentInput) => send<{ paragraphs: Paragraph[] }>("/docs/docx/inspect", body),
    previewDocx: (body: DocumentInput) => send<{ html: string }>("/docs/docx/preview-html", body),
    editDocx: (body: DocumentInput & {
      edits: Record<number, string>;
      dst_path?: string;
      allow_heavy_rewrite?: boolean;
      expected_version_id?: string;
      in_place?: boolean;
    }) =>
      send<{ ok?: boolean; path?: string; output_path?: string; version_id?: string }>("/docs/docx/edit", body, "POST", undefined, 90_000),
    compileLatex: (body: DocumentInput & { source?: string }) =>
      send<LatexCompileResult>("/docs/latex/compile", body, "POST", undefined, 180_000),
    pdfPageImageUrl: (doc: DocumentInput, page: number, scale?: number): string => {
      const params = new URLSearchParams();
      params.set("path", doc.path);
      params.set("page", String(page));
      if (doc.artifact_id != null && doc.artifact_id !== "") params.set("artifact_id", doc.artifact_id);
      if (doc.version_id != null && doc.version_id !== "") params.set("version_id", doc.version_id);
      if (doc.session_id != null && doc.session_id !== "") params.set("session_id", doc.session_id);
      if (doc.project_id != null && doc.project_id !== "") params.set("project_id", doc.project_id);
      if (scale != null) params.set("scale", String(scale));
      return `/osd/docs/pdf/page-image?${params.toString()}`;
    },
    pdfPages: (body: DocumentInput) => send<{ pages: PdfPage[] }>("/docs/pdf/pages", body),
    findPdfQuote: (body: DocumentInput & { quote: string }) =>
      send<{ matches?: PdfMatch[]; found?: boolean; page_number?: number }>("/docs/pdf/find-quote", body),
    exportScience: (body: Scope & JsonObject & { include?: ScienceExportInclude }) => send<ScienceExport>("/docs/export-rocrate", body, "POST", undefined, 120_000),
  },
  migration: {
    importOperon: (dbPath: string) => send<{ result: ImportCounts }>("/migration/import-operon", { db_path: dbPath }, "POST", undefined, 120_000),
    stats: (signal?: AbortSignal) => get<{ exists: boolean; counts?: MigrationCounts }>("/migration/stats", signal),
    memories: (query: { tier?: Tier; project_id?: string; include_superseded?: boolean; scope?: MemoryScope }, signal?: AbortSignal) =>
      get<{ memories: EvidenceMemory[] }>("/migration/memories", signal, query),
    addMemory: (body: { body: string; evidence_tier: Tier; project_id?: string; origin?: string; scope?: MemoryScope }) =>
      send<{ memory: EvidenceMemory }>("/migration/memories", body),
    supersedeMemory: (body: { old_id: EvidenceMemory["id"]; new_body: string; evidence_tier: Tier; scope?: MemoryScope }) =>
      send<{ memory: EvidenceMemory }>("/migration/memories/supersede", body),
    search: (query: { q: string; kind?: ArchiveKind; project_id?: string; limit?: number }) =>
      get<{ results: ArchiveHit[] }>("/migration/search", undefined, query),
  },
  packs: {
    list: (signal?: AbortSignal) => get<{ packs: DomainPack[]; active?: DomainPack }>("/packs/list", signal),
    create: (pack: DomainPack) => send<{ pack: DomainPack }>("/packs/custom", pack),
    update: (pack: DomainPack) => send<{ pack: DomainPack }>(
      `/packs/custom/${encodeURIComponent(pack.id)}`, pack, "PUT",
    ),
    activate: (packId: string, scope: Scope = {}) => send<{ binding: { pack_id: string; scope: string } }>("/packs/active", { pack_id: packId, ...scope }, "PUT"),
    skills: (signal?: AbortSignal) => get<{ skills: ImportedSkill[] }>("/packs/skills", signal),
    importGithub: (repo: string) => send<{ imported: ImportedSkill[] }>("/packs/skills/import-github", { repo }, "POST", undefined, 90_000),
  },
  skills: {
    bundles: (signal?: AbortSignal) => get<{ ok: boolean; bundles: GitHubBundle[] }>("/skills/github/bundles", signal),
    previewGithub: (repo: string, ref?: string) =>
      send<{ ok: boolean; repo: string; ref: string; skills: GitHubPreviewSkill[] }>("/skills/github/preview", { repo, ...(ref ? { ref } : {}) }, "POST", undefined, 90_000),
    installGithub: (body: { repo: string; ref?: string; skill_names: string[]; overwrite?: boolean }) =>
      send<{ ok: boolean; installed: ImportedSkill[] }>("/skills/github/install", body, "POST", undefined, 120_000),
    checkUpdates: (repo?: string) =>
      send<{ ok: boolean; bundles: GitHubBundle[]; updates_count: number }>("/skills/github/check-updates", repo ? { repo } : {}, "POST", undefined, 90_000),
  },
  specialists: {
    session: (sessionId: string, signal?: AbortSignal) =>
      get<SessionSpecialistPayload>("/specialists/session", signal, { session_id: sessionId }),
    setSession: (sessionId: string, name: string, reason?: string) =>
      send<SessionSpecialistPayload>(
        "/specialists/session",
        { session_id: sessionId, name, ...(reason ? { reason } : {}) },
        "PUT",
      ),
  },
  usage: {
    summary: (window: "day" | "week" | "month" | "all" = "month", signal?: AbortSignal) =>
      get<import("./UsagePanel").UsageSummaryPayload>("/usage/summary", signal, { window }),
    session: (sessionId: string, signal?: AbortSignal) =>
      get<import("./UsagePanel").SessionUsagePayload>("/usage/session", signal, { session_id: sessionId }),
    pricing: (signal?: AbortSignal) =>
      get<import("./UsagePanel").PricingPayload>("/usage/pricing", signal),
    setPricing: (custom_pricing: import("./UsagePanel").PricingMap) =>
      send<import("./UsagePanel").PricingPayload>("/usage/pricing", { custom_pricing }, "PUT"),
  },
  labProfile: {
    exportProfile: () => get<import("./LabProfileCard").LabProfileBundle>("/lab-profile/export"),
    importProfile: (payload: Record<string, unknown>) =>
      send<import("./LabProfileCard").LabProfileImportResult>("/lab-profile/import", payload),
    systemPrompt: (signal?: AbortSignal) =>
      get<{ ok: boolean; custom_system_prompt: string }>("/lab-profile/system-prompt", signal),
    removeSystemPrompt: () =>
      send<{ ok: boolean; removed: boolean }>("/lab-profile/system-prompt/remove", {}),
    writingPreset: (signal?: AbortSignal) =>
      get<{ ok: boolean; default_profile: WritingProfile; current_profile: WritingProfile; bundled_skill: import("./LabProfileCard").WritingPresetStatus }>("/lab-profile/writing-preset", signal),
    applyWritingPreset: (force = false) =>
      send<{ ok: boolean; profile: WritingProfile; seeded: boolean }>("/lab-profile/writing-preset/apply", { force }),
  },
  doctor: {
    status: (signal?: AbortSignal) => get<{ ok: boolean } & import("./EnvDoctorBar").DoctorReport>("/doctor", signal),
    translateError: (error: string, lang: "zh" | "en" = "zh") =>
      send<{ ok: boolean } & import("./EnvDoctorBar").TranslatedError>("/doctor/translate-error", { error, lang }),
  },
  preview: {
    dataHealth: (query: Scope & { path?: string; artifact_id?: string; version_id?: string }, signal?: AbortSignal) =>
      get<{ ok: boolean } & import("./DataHealthModal").DataHealthReport>("/preview/data-health", signal, query),
    anonymize: (body: { session_id: string; path: string; out_filename?: string; columns?: string[] }) =>
      send<{ ok: boolean; out_path: string; mapping_sha256: string; anonymized_columns: string[]; row_count: number; unique_values_mapped: number }>("/preview/anonymize", body),
    listPiiMappings: (session_id: string, signal?: AbortSignal) =>
      get<{ ok: boolean; mappings: Array<{ mapping_filename: string; source_name: string; columns: string[]; mapping_sha256: string }> }>("/preview/pii-mappings", signal, { session_id }),
    deanonymize: (body: { session_id: string; path: string; mapping_filename?: string; out_filename?: string; overwrite?: boolean }) =>
      send<{ ok: boolean; out_path: string; row_count: number; restored_values: number; restored_columns: string[] }>("/preview/deanonymize", body),
  },
  computeExtra: {
    sshBootstrap: (body: import("./SshBootstrapWizard").SshDeployInput) =>
      send<import("./SshBootstrapWizard").SshDeployResult>("/compute/ssh-bootstrap", body, "POST", undefined, 60_000),
    sshProbe: (alias: string) =>
      send<import("./SshBootstrapWizard").RemoteEnvProbe>("/compute/ssh-probe", { alias }, "POST", undefined, 60_000),
    envPresets: (mirror: import("./SshBootstrapWizard").MirrorId = "tsinghua", signal?: AbortSignal) =>
      get<{ mirror: string } & import("./SshBootstrapWizard").EnvCatalog>("/compute/env-presets", signal, { mirror }),
    envPresetPlan: (body: { preset_id: string; mirror?: import("./SshBootstrapWizard").MirrorId; include_r?: boolean }) =>
      send<Record<string, unknown>>("/compute/env-presets/plan", body),
  },
  deliverables: {
    exportBundle: (body: Scope & { title?: string; bundle_name?: string; files?: string[]; table_csv_paths?: string[]; make_zip?: boolean; include_figures?: boolean; include_tables?: boolean; include_methods?: boolean }) =>
      send<{ ok: boolean } & import("./DeliverableExportModal").DeliverableExportResult>("/docs/export-deliverable", body, "POST", undefined, 120_000),
  },
};

const CAPABILITIES_TTL_MS = 60_000;
let capabilitiesCache: {
  fetchRef: typeof fetch | undefined;
  at: number;
  promise: Promise<OsdCapabilities>;
} | null = null;

export function cachedCapabilities(): Promise<OsdCapabilities> {
  const fetchRef = typeof fetch === "function" ? fetch : undefined;
  const now = Date.now();
  if (capabilitiesCache && capabilitiesCache.fetchRef === fetchRef
    && now - capabilitiesCache.at < CAPABILITIES_TTL_MS) {
    return capabilitiesCache.promise;
  }
  const promise = osd.capabilities().catch((error: unknown) => {
    if (capabilitiesCache?.promise === promise) capabilitiesCache = null;
    throw error;
  });
  capabilitiesCache = { fetchRef, at: now, promise };
  return promise;
}

export function resetCapabilitiesCache(): void {
  capabilitiesCache = null;
}
