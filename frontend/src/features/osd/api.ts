import { ApiError } from "../artifacts/api";
import { createAsideApi } from "../aside/api";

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
};
export type ChatGPTPlanStatus = {
  state: "ready" | "login_required" | "reauthorization_required" | "catalog_unavailable"
    | "team_disabled" | "dependency_missing" | "unsupported_installation" | "authorization_unavailable";
  available: boolean;
  account_id?: string | null;
  models: { slug: string; display_name: string }[];
  revocation_confirmed?: boolean;
  activated_profile_id?: string | null;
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
};
type Vendor = { provider: string; protocol: string; base_url: string; models: string[] };
type ModelEndpoint = { provider: string; base_url: string; api_key?: string };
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
/**
 * Async (non-blocking) review lifecycle. `pending`/`reviewing` are in flight,
 * `revising` is producing the `v2` replacement, and the rest are settled —
 * `l0_only`/`skipped`/`cancelled_superseded` explicitly never claim Verified.
 */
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
  /** The sync run also settles the deterministic gate when a fast slot exists. */
  gate_receipt?: GateReceipt | null;
  /** Deliverable paths the run verified; shown as audited-deliverable pills. */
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
/** Where a memory record lives; `profile` is the user's own cross-project dossier. */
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
/** The server can return kinds beyond the labels in older Archive selectors, including cells. */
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

async function request<T>(path: string, options: { method?: Method; body?: object; query?: Query; signal?: AbortSignal } = {}): Promise<T> {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(options.query ?? {})) {
    if (value != null && value !== "") params.set(key, String(value));
  }
  const suffix = params.size ? `?${params}` : "";
  const response = await fetch(`/api/v1/osd${path}${suffix}`, {
    method: options.method ?? "GET",
    credentials: "same-origin",
    signal: options.signal,
    headers: options.body ? { "Content-Type": "application/json" } : undefined,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) throw new ApiError(payload, response.status);
  if (payload === null) throw new Error("服务器未返回有效的 JSON");
  return payload as T;
}

function get<T>(path: string, signal?: AbortSignal, query?: Query) {
  return request<T>(path, { signal, query });
}
function send<T>(path: string, body: object, method: Method = "POST", query?: Query) {
  return request<T>(path, { method, body, query });
}

export const osd = {
  aside: createAsideApi(request),
  health: (signal?: AbortSignal) => get<{ ok: boolean; product: string; version: string }>("/health", signal),
  capabilities: (signal?: AbortSignal) => get<OsdCapabilities>("/capabilities", signal),
  models: {
    catalog: (signal?: AbortSignal) => get<{ catalog: Vendor[] }>("/models/catalog", signal),
    chatgptPlan: (signal?: AbortSignal) => get<ChatGPTPlanStatus>("/models/chatgpt-plan", signal),
    startChatGPTPlanLogin: (body: { mode?: "loopback" | "manual"; reconsent?: boolean; add?: boolean } = {}) =>
      send<ChatGPTPlanLoginStart>("/models/chatgpt-plan/login/start", body),
    chatGPTPlanLoginStatus: (signal?: AbortSignal) =>
      get<ChatGPTPlanLoginStatus>("/models/chatgpt-plan/login/status", signal),
    completeChatGPTPlanLogin: (attempt_id: string, callback_url: string) =>
      send<ChatGPTPlanStatus>("/models/chatgpt-plan/login/complete", { attempt_id, callback_url }),
    cancelChatGPTPlanLogin: () =>
      send<ChatGPTPlanLoginStatus>("/models/chatgpt-plan/login/cancel", {}),
    disconnectChatGPTPlan: () => send<ChatGPTPlanStatus>("/models/chatgpt-plan/disconnect", {}),
    profiles: (signal?: AbortSignal) => get<{ profiles: ModelProfile[] }>("/models/profiles", signal),
    slots: (signal?: AbortSignal) => get<SlotResponse>("/models/slots", signal),
    setSlots: (slots: Partial<ModelSlots>) => send<SlotResponse>("/models/slots", slots, "PUT"),
    discover: (body: ModelEndpoint) => send<{ models: string[] }>("/models/discover", body),
    probe: (body: { profile_id: string } | (ModelEndpoint & { model: string })) => send<ModelResult>("/models/probe", body),
    compare: (profileIds: [string, string], prompt: string) => send<{ results: ModelResult[] }>("/models/compare", { profile_ids: profileIds, prompt }),
  },
  review: {
    sessionLatest: (sessionId: string, signal?: AbortSignal) =>
      get<ReviewReceipt>("/review/session-latest", signal, { session_id: sessionId }),
    check: (body: Scope & { candidate_text: string; declared_artifacts: string[]; domain_pack?: string; user_prompt?: string; author_tokens?: number }) =>
      send<ReviewReceipt>("/review/check", body),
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
    run: (body: AsyncReviewRunInput) => send<AsyncReviewRunResult>("/review/run", body),
  },
  connectors: {
    catalog: (signal?: AbortSignal) => get<{ count: number; enabled_count: number; categories: ConnectorCategory[]; databases: Database[] }>("/connectors/catalog", signal),
    setPreference: (preference: ConnectorPreference) => send<{ databases: Database[] }>("/connectors/preferences", preference, "PUT"),
    search: (database: string, query: string) => send<{ count: number; results: LiteratureRecord[] }>("/connectors/search", { database, query }),
    verifyCitation: (body: { doi: string } | { pmid: string }) => send<JsonObject>("/connectors/verify-citation", body),
    literatureReview: (query: string, scope: Scope) => send<LiteratureLedger>("/connectors/literature-review", { query, ...scope }),
    webPool: (signal?: AbortSignal) => get<{ web_pool: WebPool | WebProvider[] }>("/connectors/web-pool", signal),
    setWebPool: (webPool: { providers: WebProviderInput[]; keyless_fallback: boolean }) => send<{ web_pool: WebPool }>("/connectors/web-pool", { web_pool: webPool }, "PUT"),
    testWebPool: (query: string, limit = 5) => send<{ count?: number; results: LiteratureRecord[] }>("/connectors/web-pool/test", { query, limit }),
  },
  mcp: {
    servers: (signal?: AbortSignal) => get<{ servers: McpServer[] }>("/mcp/servers", signal),
    addServer: (server: McpServer | { preset: string; id: string }) => send<{ server: McpServer }>("/mcp/servers", server),
    updateServer: (id: string, patch: Partial<McpServer>) => send<{ server: McpServer }>(`/mcp/servers/${encodeURIComponent(id)}`, patch, "PATCH"),
    deleteServer: (id: string) => request<{ deleted: boolean }>(`/mcp/servers/${encodeURIComponent(id)}`, { method: "DELETE" }),
    toggleTool: (server: McpServer, name: string, enabled: boolean) => {
      const current = server.enabled_tools ?? (server.tools ?? []).map((tool) => tool.name);
      const enabled_tools = enabled ? Array.from(new Set([...current, name])) : current.filter((tool) => tool !== name);
      return send<{ server: McpServer }>(`/mcp/servers/${encodeURIComponent(server.id)}`, { enabled_tools }, "PATCH");
    },
    importJson: (config: McpExport) => send<{ imported?: unknown; servers?: McpServer[] }>("/mcp/import-json", config),
    exportJson: () => get<McpExport>("/mcp/export-json"),
    probe: (id: string) => send<{ ok?: boolean; status?: string; error?: string; tools?: { name: string }[] }>(`/mcp/servers/${encodeURIComponent(id)}/probe`, {}),
  },
  compute: {
    localHost: (signal?: AbortSignal) => get<LocalHostInfo>("/compute/local-host", signal),
    sshKey: (signal?: AbortSignal, identityFile?: string) =>
      get<SshKeyInfo>("/compute/ssh-key", signal, identityFile ? { identity_file: identityFile } : undefined),
    createSshKey: () => send<SshKeyInfo>("/compute/ssh-key", {}),
    sshHosts: (signal?: AbortSignal) => get<{ hosts: SshHost[]; runbooks?: Runbook[] }>("/compute/ssh-hosts", signal),
    addSshHost: (body: SshHostUpsertInput) =>
      send<{ ok: boolean; host: SshHost; test?: SshTestResult | null; hosts: SshHost[]; runbooks?: Runbook[] }>("/compute/ssh-hosts", body),
    testSshHost: (alias: string) => send<SshTestResult>("/compute/ssh-hosts/test", { alias }),
    deleteSshHost: (alias: string) =>
      request<{ ok: boolean; alias: string; hosts?: SshHost[]; runbooks?: Runbook[] }>("/compute/ssh-hosts", {
        method: "DELETE",
        query: { alias },
      }),
    runbook: (provider: string, signal?: AbortSignal) => get<{ runbook?: Runbook } & Partial<Runbook>>("/compute/runbook", signal, { provider }),
    saveRunbook: (book: Omit<Runbook, "memory_rev">) => send<{ runbook?: Runbook } & Partial<Runbook>>("/compute/runbook", { ...book, mode: "update" }, "PUT", { provider: book.provider }),
    nimCatalog: (signal?: AbortSignal) => get<{ models?: NimModel[]; catalog?: NimModel[]; key_status?: NimStatus }>("/compute/bionemo/catalog", signal),
    nimKey: (apiKey: string) => send<NimStatus & { key_status?: NimStatus }>("/compute/bionemo/key", { api_key: apiKey }, "PUT"),
    nimInvoke: (body: Scope & { model: string; inputs?: JsonObject; request_id?: string }) => send<NimResult>("/compute/bionemo/invoke", body),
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
      send<{ ok?: boolean; path?: string; output_path?: string; version_id?: string }>("/docs/docx/edit", body),
    compileLatex: (body: DocumentInput & { source?: string }) =>
      send<LatexCompileResult>("/docs/latex/compile", body),
    pdfPageImageUrl: (doc: DocumentInput, page: number, scale?: number): string => {
      const params = new URLSearchParams();
      params.set("path", doc.path);
      params.set("page", String(page));
      if (doc.artifact_id != null && doc.artifact_id !== "") params.set("artifact_id", doc.artifact_id);
      if (doc.version_id != null && doc.version_id !== "") params.set("version_id", doc.version_id);
      if (doc.session_id != null && doc.session_id !== "") params.set("session_id", doc.session_id);
      if (doc.project_id != null && doc.project_id !== "") params.set("project_id", doc.project_id);
      if (scale != null) params.set("scale", String(scale));
      return `/api/v1/osd/docs/pdf/page-image?${params.toString()}`;
    },
    pdfPages: (body: DocumentInput) => send<{ pages: PdfPage[] }>("/docs/pdf/pages", body),
    findPdfQuote: (body: DocumentInput & { quote: string }) =>
      send<{ matches?: PdfMatch[]; found?: boolean; page_number?: number }>("/docs/pdf/find-quote", body),
    exportScience: (body: Scope & JsonObject & { include?: ScienceExportInclude }) => send<ScienceExport>("/docs/export-rocrate", body),
  },
  migration: {
    importOperon: (dbPath: string) => send<{ result: ImportCounts }>("/migration/import-operon", { db_path: dbPath }),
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
    importGithub: (repo: string) => send<{ imported: ImportedSkill[] }>("/packs/skills/import-github", { repo }),
  },
  skills: {
    bundles: (signal?: AbortSignal) => get<{ ok: boolean; bundles: GitHubBundle[] }>("/skills/github/bundles", signal),
    previewGithub: (repo: string, ref?: string) =>
      send<{ ok: boolean; repo: string; ref: string; skills: GitHubPreviewSkill[] }>("/skills/github/preview", { repo, ...(ref ? { ref } : {}) }),
    installGithub: (body: { repo: string; ref?: string; skill_names: string[]; overwrite?: boolean }) =>
      send<{ ok: boolean; installed: ImportedSkill[] }>("/skills/github/install", body),
    checkUpdates: (repo?: string) =>
      send<{ ok: boolean; bundles: GitHubBundle[]; updates_count: number }>("/skills/github/check-updates", repo ? { repo } : {}),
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
};

/**
 * Capabilities are stable for a page load, so viewers share one request.
 * Keyed by the fetch function as well so a test that stubs global fetch per
 * case cannot inherit an earlier answer; failures are not cached.
 */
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
