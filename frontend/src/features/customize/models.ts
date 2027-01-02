/**
 * Local-model discovery sanitizer and protocol catalogue.
 * Port of app.js:12064-12150. Probe/readiness stay on the existing routes
 * (`GET /model-profiles` readiness is local-only; `POST .../probe` spends
 * quota). Capability-receipt badges read the B-04 additive field when present.
 */
import { effect } from "@preact/signals";
import { consumeBootSettings, fetchProvidersShared } from "../../api/session";
import { v2 } from "../../api/v2Client";
import type { ChatGPTPlanStatus, V2ProvidersResponse } from "../osd/api";
import { llmEffort, llmSpeed, llmThinking } from "../osd/DualSlotBar";
import { publicText } from "../scrub/scrub";
import { t, tOptional } from "../../i18n";
import { copyLookup, type CopyTable } from "../../i18n/copy";
import { isReady } from "../../compat/stub";
import { defaultModel, defaultModelName, models } from "../../stores/customize";
import { currentId } from "../../stores/session";
import { field } from "../../stores/signal-field";
import { running } from "../../stores/stream";
import { apiErrorText } from "./api";

export const LOCAL_MODEL_KINDS = new Set([
  "ollama",
  "lm_studio",
  "vllm",
  "llama_cpp",
]);

export function loopbackModelBase(value: unknown): string {
  const text = publicText(value, 600);
  try {
    const parsed = new URL(text);
    const host = parsed.hostname.toLowerCase();
    const safeHost = host === "127.0.0.1" || host === "::1" || host === "[::1]";
    return ["http:", "https:"].includes(parsed.protocol) &&
      safeHost &&
      !parsed.username &&
      !parsed.password &&
      !parsed.search &&
      !parsed.hash
      ? parsed.toString().replace(/\/$/, "")
      : "";
  } catch {
    return "";
  }
}

export type LocalEndpoint = {
  kind: string;
  label: string;
  provider: "chatgpt" | "ollama";
  base_url: string;
  models: string[];
  default_model: string;
  requires_api_key: false;
};

export type LocalDiscovery = {
  endpoints: LocalEndpoint[];
  probed: number;
  mutated_settings: false;
};

export function sanitizeLocalModelDiscovery(payload: unknown): LocalDiscovery {
  const source =
    payload && typeof payload === "object" ? (payload as Record<string, unknown>) : {};
  const endpoints: LocalEndpoint[] = [];
  const rawList = Array.isArray(source.endpoints) ? source.endpoints : [];
  rawList.slice(0, 20).forEach((raw) => {
    if (!raw || typeof raw !== "object") return;
    const row = raw as Record<string, unknown>;
    const kind = publicText(row.kind, 32);
    const provider = kind === "ollama" ? "ollama" : "chatgpt";
    const baseUrl = loopbackModelBase(row.base_url);
    if (
      !LOCAL_MODEL_KINDS.has(kind) ||
      !baseUrl ||
      row.local !== true ||
      (row.provider !== provider && row.provider !== "chatgpt")
    ) {
      return;
    }
    const models: string[] = [];
    (Array.isArray(row.models) ? row.models : []).slice(0, 500).forEach((value) => {
      if (typeof value !== "string") return;
      const model = publicText(value, 512);
      if (model && !models.includes(model)) models.push(model);
    });
    endpoints.push({
      kind,
      label: publicText(row.label, 80) || kind,
      provider,
      base_url: baseUrl,
      models,
      default_model: models.includes(String(row.default_model || ""))
        ? String(row.default_model)
        : models[0] || "",
      requires_api_key: false,
    });
  });
  return {
    endpoints,
    probed: Math.max(0, Math.min(20, Number(source.probed) || 0)),
    mutated_settings: false,
  };
}

const PROTOCOL_LABEL_KEYS: Record<string, string> = {
  chatgpt: "cust.models.protocol.openai",
  claude: "cust.models.protocol.anthropic",
  gemini: "cust.models.protocol.gemini",
  openai_responses: "cust.models.protocol.openaiResponses",
};

export type ProtocolOption = { value: string; label: string };

export function modelProtocolOptions(served: unknown): ProtocolOption[] {
  const ids: string[] = [];
  (Array.isArray(served) ? served : []).forEach((value) => {
    const id = typeof value === "string" ? value.trim().slice(0, 64) : "";
    if (id && !ids.includes(id)) ids.push(id);
  });
  const list = ids.length ? ids : ["chatgpt", "openai_responses", "claude", "ollama"];
  return list.map((id) => ({
    value: id,
    label: id === "ollama"
      ? modelT("model.ollama")
      : id === "chatgpt_plan"
      ? "ChatGPT Plan"
      : tOptional(PROTOCOL_LABEL_KEYS[id] || "") || id,
  }));
}

export type Evidence = "true" | "false" | "unknown";

export type CapabilityReceipt = {
  native_tool_call: Evidence;
  streaming: Evidence;
  stale: boolean;
  native_completion: boolean;
  reachable: boolean;
  detail?: string;
  /** When the probe behind this receipt ran, ms since epoch; 0/absent when unknown. */
  observed_at?: number;
};

/** Where the next request's effective decision comes from (M1 additive field). */
export const CAPABILITY_SOURCES = [
  "catalog",
  "explicit_override",
  "probe",
] as const;
export type CapabilitySource = (typeof CAPABILITY_SOURCES)[number];

export type EffectiveCapability = {
  /** What the next request will actually use. */
  value: boolean;
  source: CapabilitySource;
};

/**
 * Appendix B.3: the projection reports exactly the two fields probe evidence
 * can change, each as `{value: boolean, source: "catalog" | "explicit_override"
 * | "probe"}`. Any other shape is ignored as a whole — a half-read projection
 * would let the UI describe a request the daemon will not send.
 */
export const EFFECTIVE_CAPABILITY_FIELDS = [
  "tool_calling",
  "streaming",
] as const;
export type EffectiveCapabilityField =
  (typeof EFFECTIVE_CAPABILITY_FIELDS)[number];

export type EffectiveCapabilities = Partial<
  Record<EffectiveCapabilityField, EffectiveCapability>
>;

function projectionRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

/**
 * The server's read-only next-request projection, or `null` when the service
 * does not send the B.3 shape. `effective_capabilities: null` (a protocol this
 * build cannot dispatch) and a missing field both degrade to the observation
 * display. Malformed entries, unknown sources and extra keys reject the whole
 * projection instead of publishing a partially believed decision.
 */
export function readEffectiveCapabilities(
  raw: unknown,
): EffectiveCapabilities | null {
  const row = projectionRecord(raw);
  if (!row || !("effective_capabilities" in row)) return null;
  const projection = projectionRecord(row.effective_capabilities);
  if (!projection) return null;
  const keys = Object.keys(projection).sort();
  const contract = [...EFFECTIVE_CAPABILITY_FIELDS].sort();
  if (keys.length !== contract.length || keys.some((key, index) => key !== contract[index])) {
    return null;
  }
  const out: EffectiveCapabilities = {};
  for (const field of EFFECTIVE_CAPABILITY_FIELDS) {
    const entry = projectionRecord(projection[field]);
    if (!entry) return null;
    const entryKeys = Object.keys(entry).sort();
    if (entryKeys.length !== 2 || entryKeys[0] !== "source" || entryKeys[1] !== "value") {
      return null;
    }
    const { value, source } = entry;
    if (typeof value !== "boolean") return null;
    if (
      typeof source !== "string" ||
      !(CAPABILITY_SOURCES as readonly string[]).includes(source)
    ) {
      return null;
    }
    out[field] = { value, source: source as CapabilitySource };
  }
  return out;
}

function asEvidence(value: unknown): Evidence {
  if (value === true || value === "true") return "true";
  if (value === false || value === "false") return "false";
  return "unknown";
}

export function readCapabilityReceipt(raw: unknown): CapabilityReceipt | null {
  if (!raw || typeof raw !== "object") return null;
  const row = raw as Record<string, unknown>;
  if (row.native_tool_call == null && row.streaming == null) return null;
  const observedAt = Math.max(0, Math.floor(Number(row.observed_at) || 0));
  return {
    native_tool_call: asEvidence(row.native_tool_call),
    streaming: asEvidence(row.streaming),
    stale: row.stale === true,
    native_completion: row.native_completion === true,
    reachable: row.reachable === true,
    observed_at: observedAt || undefined,
  };
}

export function protocolLabelOf(
  protocols: ProtocolOption[],
  provider: unknown,
): string {
  const id = typeof provider === "string" ? provider : "";
  const match = protocols.find((item) => item.value === id);
  return match ? match.label : id;
}

/** One `#model-select` entry, as `GET /models` lists it. */
export type EffortLevel = string;

export const EFFORT_LEVELS: readonly string[] = [
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
];

const LEGACY_EFFORT_ALIASES: Record<string, string> = {
  quick: "low",
  standard: "medium",
  deep: "high",
};

const OFFICIAL_EFFORT_LABELS: Record<string, string> = {
  none: "None",
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "XHigh",
  max: "Max",
  ultra: "Ultra",
};

export function formatEffortLabel(level: string | null | undefined): string {
  const key = String(level || "").trim().toLowerCase();
  if (!key) return "";
  if (OFFICIAL_EFFORT_LABELS[key]) return OFFICIAL_EFFORT_LABELS[key]!;
  return key.charAt(0).toUpperCase() + key.slice(1);
}

/** The catalogue's effort offer for one entry. */
export type EffortCapability = {
  supported: boolean;
  levels: EffortLevel[];
  default: EffortLevel | null;
  vendor_effort: Record<string, string>;
  descriptions?: Record<string, string>;
};

const UNSUPPORTED_EFFORT: EffortCapability = {
  supported: false,
  levels: [],
  default: null,
  vendor_effort: {},
  descriptions: {},
};

/** The composer's service-tier ("speed") offer for one entry. */
export type SpeedLevel = "standard" | "fast" | "priority" | "flex";

export const SPEED_LEVELS: readonly SpeedLevel[] = ["standard", "fast", "priority", "flex"];

export type SpeedCapability = {
  supported: boolean;
  levels: SpeedLevel[];
  default: SpeedLevel;
  vendor_tier: Record<string, string>;
  tierName?: string;
  tierDescription?: string;
};

const UNSUPPORTED_SPEED: SpeedCapability = {
  supported: false,
  levels: [],
  default: "standard",
  vendor_tier: {},
  tierName: "",
  tierDescription: "",
};

export type ComposerModel = {
  id: string;
  name: string;
  description: string;
  model: string;
  /** The profile revision choosing this entry pins now; 0 for the live entry. */
  revision: number;
  /** The protocol/vendor this entry dispatches through. */
  provider: string;
  /** Normalized endpoint, for telling same-protocol profiles apart. */
  baseUrl: string;
  /** Whether a request can dispatch this entry today. */
  available: boolean;
  /** Whether this entry's provider/model accepts an explicit effort. */
  effort: EffortCapability;
  /** Whether this entry's provider/model accepts a service tier. */
  speed: SpeedCapability;
};

function effortLevel(value: unknown): EffortLevel | null {
  if (typeof value !== "string") return null;
  const raw = value.trim().toLowerCase();
  if (!raw || !/^[a-z][a-z0-9_-]{0,31}$/.test(raw)) return null;
  return LEGACY_EFFORT_ALIASES[raw] ?? raw;
}

function readEffortCapability(raw: unknown): EffortCapability {
  const row =
    raw && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
  if (!row || row.supported !== true) return UNSUPPORTED_EFFORT;
  const levels: EffortLevel[] = [];
  (Array.isArray(row.levels) ? row.levels : []).forEach((value) => {
    const level = effortLevel(value);
    if (level && !levels.includes(level)) levels.push(level);
  });
  const vendor: Record<string, string> = {};
  if (row.vendor_effort && typeof row.vendor_effort === "object") {
    Object.entries(row.vendor_effort as Record<string, unknown>).forEach(([key, value]) => {
      if (typeof value === "string" && value) vendor[key] = value;
    });
  }
  const descriptions: Record<string, string> = {};
  if (row.descriptions && typeof row.descriptions === "object") {
    Object.entries(row.descriptions as Record<string, unknown>).forEach(([key, value]) => {
      const k = effortLevel(key);
      if (k && typeof value === "string" && value.trim()) descriptions[k] = value.trim();
    });
  }
  const fallback = effortLevel(row.default);
  if (!levels.length) return UNSUPPORTED_EFFORT;
  return {
    supported: true,
    levels,
    default:
      fallback && levels.includes(fallback)
        ? fallback
        : levels.includes("medium")
          ? "medium"
          : levels[0]!,
    vendor_effort: vendor,
    descriptions,
  };
}

function speedLevel(value: unknown): SpeedLevel | null {
  if (value === "fast") return "fast";
  if (value === "priority") return "priority";
  if (value === "flex") return "flex";
  if (value === "default" || value === "standard") return "standard";
  return null;
}

function readSpeedCapability(raw: unknown): SpeedCapability {
  const row =
    raw && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
  if (!row || row.supported !== true) return UNSUPPORTED_SPEED;
  const levels: SpeedLevel[] = [];
  (Array.isArray(row.levels) ? row.levels : []).forEach((value) => {
    const level = speedLevel(value);
    if (level && !levels.includes(level)) levels.push(level);
  });
  const vendor: Record<string, string> = {};
  if (row.vendor_tier && typeof row.vendor_tier === "object") {
    Object.entries(row.vendor_tier as Record<string, unknown>).forEach(([key, value]) => {
      if (typeof value === "string" && value) vendor[key] = value;
    });
  }
  const fallback = speedLevel(row.default);
  if (!levels.length) return UNSUPPORTED_SPEED;
  return {
    supported: true,
    levels,
    default: fallback && levels.includes(fallback) ? fallback : levels[0]!,
    vendor_tier: vendor,
    tierName: typeof row.tier_name === "string" ? row.tier_name.trim() : "Fast",
    tierDescription: typeof row.tier_description === "string" ? row.tier_description.trim() : "",
  };
}

/**
 * Not `publicText`: these values go back to the server as `model_id` and into
 * `frames.model`, and its credential-shape redaction rewrites legitimate model
 * ids -- `ark-code-latest` matches its `ark-<8+ chars>` pattern and would be
 * sent as "[redacted]". `GET /models` carries no credential to redact.
 */
function entryText(value: unknown): string {
  return typeof value === "string" ? value.trim().slice(0, 512) : "";
}

function readComposerModels(payload: Record<string, unknown>): ComposerModel[] {
  const groups =
    payload.models && typeof payload.models === "object"
      ? Object.values(payload.models as Record<string, unknown>)
      : [];
  const list: ComposerModel[] = [];
  groups.forEach((group) => {
    (Array.isArray(group) ? group : []).forEach((raw) => {
      if (!raw || typeof raw !== "object") return;
      const row = raw as Record<string, unknown>;
      const id = entryText(row.id);
      if (!id || list.some((entry) => entry.id === id)) return;
      const revision = Number(row.revision);
      list.push({
        id,
        name: entryText(row.name) || id,
        description: entryText(row.description),
        model: entryText(row.model),
        revision: Number.isInteger(revision) && revision > 0 ? revision : 0,
        provider: entryText(row.provider).toLowerCase(),
        baseUrl: entryText(row.base_url),
        available: row.available !== false,
        effort: readEffortCapability(row.effort),
        speed: readSpeedCapability(row.speed),
      });
    });
  });
  return list;
}

/**
 * The model name for an entry. The option value is a `profile_id` for saved
 * profiles, and session creation sends this display-only name as `model`:
 * sending the id there would store a profile id in `frames.model`.
 */
export function composerModelName(id: unknown): string {
  const key = typeof id === "string" ? id : "";
  const entry = (models.value as ComposerModel[]).find((item) => item.id === key);
  return (entry && (entry.model || entry.name)) || key;
}

function buildV2ComposerModels(
  prov: V2ProvidersResponse,
  plan: ChatGPTPlanStatus | null,
): ComposerModel[] {
  const defaultEfforts = prov.effort_levels?.length ? [...prov.effort_levels] : [...EFFORT_LEVELS];
  const defaultSpeeds: SpeedLevel[] = (prov.speed_tiers?.length ? prov.speed_tiers : SPEED_LEVELS)
    .map((s) => speedLevel(s))
    .filter((s): s is SpeedLevel => s !== null);
  const baseEffort: EffortCapability = {
    supported: defaultEfforts.length > 0,
    levels: defaultEfforts,
    default: defaultEfforts.includes("medium") ? "medium" : (defaultEfforts[0] ?? null),
    vendor_effort: {},
    descriptions: {},
  };
  const baseSpeed: SpeedCapability = {
    supported: defaultSpeeds.length > 0,
    levels: defaultSpeeds.length ? defaultSpeeds : ["standard", "fast"],
    default: "standard",
    vendor_tier: {},
    tierName: "Fast",
    tierDescription: "",
  };

  const list: ComposerModel[] = [];
  const seen = new Set<string>();
  const add = (entry: ComposerModel) => {
    if (!entry.id || seen.has(entry.id)) return;
    seen.add(entry.id);
    list.push(entry);
  };

  // Live ChatGPT-plan catalog models carry per-model reasoning levels and service tiers.
  if (plan && (plan.available || plan.state === "connected" || plan.state === "ready")) {
    for (const pm of plan.models ?? []) {
      const levels = (pm.supported_reasoning_levels?.length
        ? pm.supported_reasoning_levels
        : pm.effort_levels?.length
          ? pm.effort_levels
          : defaultEfforts
      )
        .map((l) => effortLevel(l))
        .filter((l): l is EffortLevel => l !== null);
      const defEffort =
        effortLevel(pm.default_reasoning_level ?? pm.default_effort) ??
        (levels.includes("medium") ? "medium" : levels[0] ?? null);
      const tiers = (pm.service_tiers ?? [])
        .map((s) => speedLevel(s))
        .filter((s): s is SpeedLevel => s !== null);
      const hasFast = tiers.includes("fast") || tiers.includes("priority") || pm.supports_speed === true;
      add({
        id: `chatgpt_plan/${pm.slug}`,
        name: pm.display_name || pm.slug,
        description: "ChatGPT Plan",
        model: pm.slug,
        revision: 0,
        provider: "chatgpt_plan",
        baseUrl: "",
        available: true,
        effort: levels.length
          ? { supported: true, levels, default: defEffort, vendor_effort: {}, descriptions: {} }
          : baseEffort,
        speed: hasFast
          ? {
              supported: true,
              levels: tiers.length ? tiers : ["standard", "fast"],
              default: "standard",
              vendor_tier: {},
              tierName: "Fast",
              tierDescription: "",
            }
          : baseSpeed,
      });
    }
  }

  const presetsById = new Map((prov.presets ?? []).map((p) => [p.id, p]));
  for (const p of prov.providers ?? []) {
    const preset = presetsById.get(p.name);
    const available = p.has_credential || p.is_local;
    const modelIds = p.models?.length
      ? p.models
      : [preset?.default_model, preset?.reviewer_model].filter((m): m is string => Boolean(m));
    for (const modelId of modelIds) {
      const id = modelId.includes("/") ? modelId : `${p.name}/${modelId}`;
      add({
        id,
        name: modelId,
        description: p.kind,
        model: modelId,
        revision: 0,
        provider: p.name.toLowerCase(),
        baseUrl: p.base_url || "",
        available,
        effort: baseEffort,
        speed: baseSpeed,
      });
    }
  }

  if (prov.default_model && prov.default_model !== "default" && !seen.has(prov.default_model)) {
    const raw = prov.default_model;
    const [prefix, ...rest] = raw.split("/");
    const modelName = rest.length ? rest.join("/") : raw;
    add({
      id: raw,
      name: modelName,
      description: "",
      model: modelName,
      revision: 0,
      provider: (rest.length ? (prefix || "default") : (prov.default_provider || "default")).toLowerCase(),
      baseUrl: "",
      available: true,
      effort: baseEffort,
      speed: baseSpeed,
    });
  }
  return list;
}

/**
 * Load composer model catalog from `/v2/providers`, `/v2/settings`, and (when
 * connected) `/v2/auth/chatgpt-plan`.
 */
export async function loadModels(): Promise<void> {
  const choice = choiceSeq;
  try {
    const hydratedSettings = consumeBootSettings();
    const [{ data: prov }, settingsRes] = await Promise.all([
      fetchProvidersShared<V2ProvidersResponse>(),
      hydratedSettings !== null
        ? Promise.resolve({ data: { settings: hydratedSettings } })
        : v2<{ settings?: Record<string, unknown> }>("/v2/settings").catch(() => ({ data: { settings: {} } })),
    ]);
    let plan: ChatGPTPlanStatus | null = null;
    if (prov?.chatgpt_plan?.available || prov?.chatgpt_plan?.state === "connected" || prov?.chatgpt_plan?.state === "ready") {
      plan = await v2<ChatGPTPlanStatus>("/v2/auth/chatgpt-plan")
        .then((r) => r.data)
        .catch(() => null);
    }
    if (choice !== choiceSeq) return;
    const list =
      prov && typeof prov === "object" && "models" in prov && !Array.isArray((prov as Record<string, unknown>).providers)
        ? readComposerModels(prov as unknown as Record<string, unknown>)
        : buildV2ComposerModels(prov, plan);
    models.value = list;
    const settings: Record<string, unknown> = settingsRes?.data?.settings ?? {};
    const llmObj =
      settings.llm && typeof settings.llm === "object" && !Array.isArray(settings.llm)
        ? (settings.llm as Record<string, unknown>)
        : {};
    const wanted = entryText(
      settings["llm.default_model"] ?? settings.default_model ?? llmObj.default_model ?? prov?.default_model,
    );
    const chosen =
      list.find((entry) => entry.id === wanted || entry.model === wanted)?.id ||
      list[0]?.id ||
      null;
    defaultModel.value = chosen;
    defaultModelName.value = chosen ? composerModelName(chosen) : null;
    const savedEffort = effortLevel(settings["llm.effort"] ?? llmObj.effort);
    const savedSpeed = speedLevel(settings["llm.speed"] ?? llmObj.speed);
    const savedThinking = settings["llm.thinking"] ?? llmObj.thinking;
    llmEffort.value = savedEffort as import("../../api/v2Types").EffortLevel | null;
    llmSpeed.value = savedSpeed as import("../../api/v2Types").SpeedTier | null;
    llmThinking.value = typeof savedThinking === "boolean" ? savedThinking : null;
    if (currentId.peek()) {
      sessionEffort.value = savedEffort;
      sessionSpeed.value = savedSpeed;
      sessionThinking.value = typeof savedThinking === "boolean" ? savedThinking : null;
    } else {
      draftEffort.value = savedEffort;
      draftSpeed.value = savedSpeed;
      draftThinking.value = typeof savedThinking === "boolean" ? savedThinking : null;
    }
    syncEffortWithSelection();
    syncSpeedWithSelection();
  } catch {
    if (choice === choiceSeq) models.value = [];
  }
}


/**
 * The model configuration the open session is pinned to, as `GET /frames/{id}`
 * reports it. `profileId: ""` means the session was read and is not pinned yet
 * (its first send binds whatever is the default then); `null`, or a pin for
 * another frame, means nothing is known for the session on screen.
 */
export type SessionModelPin = { frameId: string; profileId: string; revision: number };

export const sessionModelPin = field((): SessionModelPin | null => null);

/**
 * The open session's explicit reasoning level. `null` means the session has
 * no stored level (the catalogue default is shown and sent). It is read with
 * the pin from `GET /frames/{id}` and written through its own route, so it
 * survives reload and applies from the next turn exactly like a model switch.
 */
export const sessionEffort = field((): EffortLevel | null => null);

/** A level chosen before any session exists, carried into its first send. */
export const draftEffort = field((): EffortLevel | null => null);

/**
 * The open session's explicit service tier ("speed"). Same lifecycle as the
 * effort level: read with the pin, written through its own route, so it
 * survives reload and applies from the next turn.
 */
export const sessionSpeed = field((): SpeedLevel | null => null);

/** A tier chosen before any session exists, carried into its first send. */
export const draftSpeed = field((): SpeedLevel | null => null);

/** Extended thinking toggle synced with `llm.thinking` in `/v2/settings`. */
export const sessionThinking = field((): boolean | null => null);
export const draftThinking = field((): boolean | null => null);

/** The last level seen per session, so reopening shows it before the read. */
const knownEfforts = new Map<string, EffortLevel | null>();

/** The last tier seen per session, so reopening one shows it before the read. */
const knownSpeeds = new Map<string, SpeedLevel | null>();

/** The last pin seen per session, so reopening one shows it before the read lands. */
const knownPins = new Map<string, SessionModelPin>();

/**
 * Bumped by every read and every local write of the pin. A read applies its
 * answer only if nothing touched the pin after it started: `GET /frames/{id}`
 * is queued behind the burst of reads opening a session, and a slow one used
 * to land after the user's own switch and put the old pin back.
 */
let pinVersion = 0;

/**
 * Bumped by every read and every local write of the level, for the same
 * reason as `pinVersion`: a slow `GET /frames/{id}` must not put back the
 * level the user changed after it started.
 */
let effortVersion = 0;

/**
 * Bumped by every read and every local write of the tier, for the same reason
 * as `effortVersion`: a slow `GET /frames/{id}` must not put back the tier the
 * user changed after it started.
 */
let speedVersion = 0;

function setSpeed(frameId: string, tier: SpeedLevel | null): void {
  knownSpeeds.set(frameId, tier);
  if (currentId.peek() !== frameId) return;
  speedVersion += 1;
  sessionSpeed.value = tier;
}

function setEffort(frameId: string, level: EffortLevel | null): void {
  knownEfforts.set(frameId, level);
  if (currentId.peek() !== frameId) return;
  effortVersion += 1;
  sessionEffort.value = level;
}

function setPin(pin: SessionModelPin | null): void {
  pinVersion += 1;
  if (pin) knownPins.set(pin.frameId, pin);
  sessionModelPin.value = pin;
  if (pin?.profileId) refreshListFor(pin);
}

/** Pins the list was already reloaded for, so a truly deleted profile asks once. */
const listRefreshedFor = new Set<string>();

/**
 * A pin naming a profile the list does not have, or a newer revision than the
 * list says, is first evidence that the list is stale (another tab, an admin)
 * -- not that the profile is gone. Reload it once before saying so.
 */
function refreshListFor(pin: SessionModelPin): void {
  const list = models.peek() as ComposerModel[];
  // Nothing loaded yet: boot's own load is what fills it, not evidence of staleness.
  if (!list.length) return;
  const entry = list.find((item) => item.id === pin.profileId);
  if (entry && !(pin.revision && entry.revision && pin.revision > entry.revision)) return;
  const key = `${pin.profileId}@${pin.revision}`;
  if (listRefreshedFor.has(key)) return;
  listRefreshedFor.add(key);
  void loadModels();
}

function readPin(frameId: string, raw: Record<string, unknown> | null | undefined): SessionModelPin {
  const revision = Number(raw?.model_profile_revision);
  return {
    frameId,
    profileId: entryText(raw?.model_profile_id),
    revision: Number.isInteger(revision) && revision > 0 ? revision : 0,
  };
}

/** Read the open session's model/effort/speed preferences from `/v2/settings`. */
export async function loadSessionModelPin(frameId: string | null): Promise<void> {
  if (!frameId) {
    setPin(null);
    effortVersion += 1;
    sessionEffort.value = null;
    speedVersion += 1;
    sessionSpeed.value = null;
    sessionThinking.value = null;
    return;
  }
  if (sessionModelPin.peek()?.frameId !== frameId) {
    setPin(knownPins.get(frameId) || null);
    sessionEffort.value = knownEfforts.get(frameId) ?? null;
    sessionSpeed.value = knownSpeeds.get(frameId) ?? null;
  }
  const version = ++pinVersion;
  const effortMark = effortVersion;
  const speedMark = speedVersion;
  try {
    const { data } = await v2<{ settings?: Record<string, unknown> }>("/v2/settings");
    if (version !== pinVersion || currentId.peek() !== frameId) return;
    const settings = data?.settings ?? {};
    const llmObj =
      settings.llm && typeof settings.llm === "object" && !Array.isArray(settings.llm)
        ? (settings.llm as Record<string, unknown>)
        : {};
    const modelId = entryText(settings["llm.default_model"] ?? settings.default_model ?? llmObj.default_model);
    if (modelId) {
      setPin({ frameId, profileId: modelId, revision: 0 });
    }
    if (effortMark === effortVersion) {
      const nextEffort = effortLevel(settings["llm.effort"] ?? llmObj.effort);
      setEffort(frameId, nextEffort);
      llmEffort.value = nextEffort as import("../../api/v2Types").EffortLevel | null;
    }
    if (speedMark === speedVersion) {
      const nextSpeed = speedLevel(settings["llm.speed"] ?? llmObj.speed);
      setSpeed(frameId, nextSpeed);
      llmSpeed.value = nextSpeed as import("../../api/v2Types").SpeedTier | null;
    }
    const rawThinking = settings["llm.thinking"] ?? llmObj.thinking;
    if (typeof rawThinking === "boolean") {
      sessionThinking.value = rawThinking;
      llmThinking.value = rawThinking;
    }
  } catch {
    // Keep current known values if settings cannot be fetched.
  }
}

/**
 * Record what `POST /frames/{id}/model-binding` answered, from either caller
 * (this selector, or the send path's re-bind prompt).
 */
/** A mark taken before a send, so its 202 can tell whether a choice came after. */
export function composerChoiceMark(): number {
  return choiceSeq;
}

/**
 * The pair a sent message was admitted under (the 202's `model_binding`). It
 * is how the composer learns the pin a first send writes -- and the server's
 * answer at admission, so it is taken unless the user chose a model after the
 * send started (`mark`): that choice is newer, and its own answer stands.
 */
export function noteAdmittedModelBinding(frameId: string, binding: unknown, mark: number): void {
  if (mark !== choiceSeq) return;
  noteSessionModelBinding(frameId, { binding });
}

/** Tests: forget every session's cached pin and any queued re-pin. */
export function resetSessionModelState(): void {
  knownPins.clear();
  knownEfforts.clear();
  knownSpeeds.clear();
  listRefreshedFor.clear();
  modelWriteChain = Promise.resolve();
  pendingChoices.clear();
  choiceSeq += 1;
  effortVersion += 1;
  speedVersion += 1;
  draftEffort.value = null;
  draftSpeed.value = null;
  draftThinking.value = null;
  sessionThinking.value = null;
  llmEffort.value = null;
  llmSpeed.value = null;
  llmThinking.value = null;
  stopPinWatch?.();
}

export function noteSessionModelBinding(frameId: string, answer: unknown): void {
  const raw =
    answer && typeof answer === "object" ? (answer as { binding?: unknown }).binding : null;
  if (!raw || typeof raw !== "object") return;
  const pin = readPin(frameId, raw as Record<string, unknown>);
  knownPins.set(frameId, pin);
  if (currentId.peek() === frameId) {
    setPin(pin);
    syncEffortWithSelection();
    syncSpeedWithSelection();
  }
}

let stopPinWatch: (() => void) | null = null;

/** Follow the open session: each newly opened session's pin is read. Idempotent. */
export function watchSessionModelPin(): () => void {
  if (stopPinWatch) return stopPinWatch;
  let last: string | null | undefined;
  const dispose = effect(() => {
    const frameId = currentId.value;
    if (frameId === last) return;
    last = frameId;
    void loadSessionModelPin(frameId);
  });
  stopPinWatch = () => {
    dispose();
    stopPinWatch = null;
  };
  return stopPinWatch;
}

/** What the selector shows for the session on screen. */
export type ComposerSelection = { value: string; placeholder: string | null };

/**
 * The open session's own pin when it has one, else the server default -- which
 * is also what an unsent session's first send will bind. A pin the list cannot
 * show as one of its entries (a deleted profile, or an earlier revision of a
 * listed one) is shown as a disabled placeholder saying so: showing the entry
 * would name a configuration the session does not run, and re-choosing an
 * already-selected option fires no change, so it could not be moved off it.
 */
export function composerSelection(): ComposerSelection {
  const list = models.value as ComposerModel[];
  const fallback = typeof defaultModel.value === "string" ? defaultModel.value : "";
  const frameId = currentId.value;
  const pin = sessionModelPin.value;
  if (!frameId || !pin || pin.frameId !== frameId || !pin.profileId) {
    return { value: fallback, placeholder: null };
  }
  const entry = list.find((item) => item.id === pin.profileId);
  if (!entry) return { value: "", placeholder: modelT("model.session.unavailable") };
  if (pin.revision && entry.revision && pin.revision < entry.revision) {
    return { value: "", placeholder: modelT("model.session.earlier", entry.name || entry.id) };
  }
  return { value: entry.id, placeholder: null };
}

/** The catalogue entry the selector currently shows, if any. */
export function composerModelEntry(): ComposerModel | null {
  const { value } = composerSelection();
  if (!value) return null;
  return (models.value as ComposerModel[]).find((entry) => entry.id === value) || null;
}

/** Whether the entry on screen may show an explicit effort control. */
export function composerEffortCapability(): EffortCapability {
  return composerModelEntry()?.effort || UNSUPPORTED_EFFORT;
}

/**
 * The level the control should display. An explicit selection wins; otherwise
 * the catalogue default is shown selected, so the user sees what will run if
 * they choose it. Displaying the default does NOT send it: only an explicit
 * selection (`sessionEffort` / `draftEffort`) travels with a turn, preserving
 * the deployment's previous environment/provider default until asked.
 */
export function composerEffortValue(): EffortLevel | null {
  const capability = composerEffortCapability();
  if (!capability.supported) return null;
  const explicit = currentId.value ? sessionEffort.value : draftEffort.value;
  return explicit && capability.levels.includes(explicit) ? explicit : capability.default;
}

/** The explicit level a send carries, or `null` when nothing was chosen. */
export function composerEffortForSend(): EffortLevel | null {
  const capability = composerEffortCapability();
  if (!capability.supported) return null;
  const explicit = currentId.value ? sessionEffort.value : draftEffort.value;
  return explicit && capability.levels.includes(explicit) ? explicit : null;
}

/** Clear an effort that the entry now on screen cannot accept. */
export function syncEffortWithSelection(): void {
  const capability = composerEffortCapability();
  const frameId = currentId.peek();
  const explicit = frameId ? sessionEffort.peek() : draftEffort.peek();
  if (capability.supported && (explicit == null || capability.levels.includes(explicit))) {
    return;
  }
  if (frameId) {
    knownEfforts.set(frameId, null);
    effortVersion += 1;
    sessionEffort.value = null;
  } else {
    draftEffort.value = null;
  }
}

/** Adopt the effort a message was admitted under (the 202's answer). */
export function noteAdmittedEffort(frameId: string, value: unknown): void {
  if (currentId.peek() !== frameId) return;
  setEffort(frameId, effortLevel(value));
}

/** Whether the entry on screen may show the speed toggle. */
export function composerSpeedCapability(): SpeedCapability {
  return composerModelEntry()?.speed || UNSUPPORTED_SPEED;
}

/**
 * The tier the toggle should display, mirroring `composerEffortValue`: an
 * explicit selection wins; otherwise the catalogue default is shown selected.
 * Displaying the default does NOT send it — only an explicit selection
 * (`sessionSpeed` / `draftSpeed`) travels with a turn.
 */
export function composerSpeedValue(): SpeedLevel | null {
  const capability = composerSpeedCapability();
  if (!capability.supported) return null;
  const explicit = currentId.value ? sessionSpeed.value : draftSpeed.value;
  return explicit ?? capability.default;
}

/** The explicit tier a send carries, or `null` when nothing was chosen. */
export function composerSpeedForSend(): SpeedLevel | null {
  if (!composerSpeedCapability().supported) return null;
  const explicit = currentId.value ? sessionSpeed.value : draftSpeed.value;
  return explicit ?? null;
}

/** Clear a tier that the entry now on screen cannot accept. */
export function syncSpeedWithSelection(): void {
  if (composerSpeedCapability().supported) return;
  const frameId = currentId.peek();
  if (frameId) {
    knownSpeeds.set(frameId, null);
    speedVersion += 1;
    sessionSpeed.value = null;
  } else {
    draftSpeed.value = null;
  }
}

/** Adopt the tier a message was admitted under (the 202's answer). */
export function noteAdmittedSpeed(frameId: string, value: unknown): void {
  if (currentId.peek() !== frameId) return;
  setSpeed(frameId, speedLevel(value));
}

export function composerThinkingValue(): boolean {
  const explicit = currentId.value ? sessionThinking.value : draftThinking.value;
  return explicit ?? llmThinking.value ?? false;
}

export function composerThinkingForSend(): boolean | null {
  const explicit = currentId.value ? sessionThinking.value : draftThinking.value;
  return explicit ?? llmThinking.value ?? null;
}

/**
 * Active outgoing turn options (`effort`, `thinking`, `speed`) combining
 * per-composer overrides from `ModelSelect` with `DualSlotBar` / `ModelSettings`
 * selections so they flow directly into `POST /v2/sessions/{sid}/turns`.
 */
export function getOutgoingTurnOptions(): {
  effort?: EffortLevel;
  thinking?: boolean;
  speed?: SpeedLevel;
} {
  const effort = composerEffortForSend() ?? llmEffort.value ?? undefined;
  const thinkingVal = composerThinkingForSend();
  const thinking = typeof thinkingVal === "boolean" ? thinkingVal : undefined;
  const speed = composerSpeedForSend() ?? llmSpeed.value ?? undefined;
  return {
    ...(effort ? { effort } : {}),
    ...(thinking !== undefined ? { thinking } : {}),
    ...(speed ? { speed } : {}),
  };
}

export async function setComposerThinking(enabled: boolean): Promise<boolean> {
  const frameId = currentId.peek();
  const previous = frameId ? sessionThinking.peek() : draftThinking.peek();
  if (frameId) sessionThinking.value = enabled;
  else draftThinking.value = enabled;
  llmThinking.value = enabled;
  try {
    await queueModelWrite(async () => {
      const { data } = await v2<{ settings?: Record<string, unknown> }>("/v2/settings", {
        method: "PATCH",
        body: { "llm.thinking": enabled },
      });
      return data as Record<string, unknown>;
    });
    return true;
  } catch (error) {
    if (frameId) sessionThinking.value = previous;
    else draftThinking.value = previous;
    llmThinking.value = previous;
    hint(modelT("model.effort.failed", apiErrorText(error)), true);
    return false;
  }
}

export async function setComposerSpeed(tier: SpeedLevel | null): Promise<boolean> {
  const capability = composerSpeedCapability();
  if (tier && !capability.supported) {
    hint(modelT("model.speed.unsupported"), true);
    return false;
  }
  const frameId = currentId.peek();
  const previous = frameId ? sessionSpeed.peek() : draftSpeed.peek();
  const chosen = ++speedVersion;
  if (frameId) {
    knownSpeeds.set(frameId, tier);
    sessionSpeed.value = tier;
  } else {
    draftSpeed.value = tier;
  }
  llmSpeed.value = tier as import("../../api/v2Types").SpeedTier | null;
  try {
    await queueModelWrite(async () => {
      const { data } = await v2<{ settings?: Record<string, unknown> }>("/v2/settings", {
        method: "PATCH",
        body: { "llm.speed": tier },
      });
      return data as Record<string, unknown>;
    });
    if (chosen === speedVersion && frameId && currentId.peek() === frameId) {
      setSpeed(frameId, tier);
    }
    return true;
  } catch (error) {
    if (chosen === speedVersion) {
      if (frameId && currentId.peek() === frameId) {
        knownSpeeds.set(frameId, previous);
        sessionSpeed.value = previous;
      } else if (!frameId) {
        draftSpeed.value = previous;
      }
      llmSpeed.value = previous as import("../../api/v2Types").SpeedTier | null;
    }
    hint(modelT("model.speed.failed", apiErrorText(error)), true);
    return false;
  }
}

export async function setComposerEffort(level: EffortLevel | null): Promise<boolean> {
  const capability = composerEffortCapability();
  if (level && (!capability.supported || !capability.levels.includes(level))) {
    hint(modelT("model.effort.unsupported"), true);
    return false;
  }
  const frameId = currentId.peek();
  const previous = frameId ? sessionEffort.peek() : draftEffort.peek();
  const chosen = ++effortVersion;
  if (frameId) {
    knownEfforts.set(frameId, level);
    sessionEffort.value = level;
  } else {
    draftEffort.value = level;
  }
  llmEffort.value = level as import("../../api/v2Types").EffortLevel | null;
  try {
    await queueModelWrite(async () => {
      const { data } = await v2<{ settings?: Record<string, unknown> }>("/v2/settings", {
        method: "PATCH",
        body: { "llm.effort": level },
      });
      return data as Record<string, unknown>;
    });
    if (chosen === effortVersion && frameId && currentId.peek() === frameId) {
      setEffort(frameId, level);
    }
    return true;
  } catch (error) {
    if (chosen === effortVersion) {
      if (frameId && currentId.peek() === frameId) {
        knownEfforts.set(frameId, previous);
        sessionEffort.value = previous;
      } else if (!frameId) {
        draftEffort.value = previous;
      }
      llmEffort.value = previous as import("../../api/v2Types").EffortLevel | null;
    }
    hint(modelT("model.effort.failed", apiErrorText(error)), true);
    return false;
  }
}

const MODEL_COPY: CopyTable = {
  en: {
    "model.ollama": "Ollama (cloud or local)",
    "model.session.unavailable": "Model no longer available",
    "model.session.earlier": "{0} (earlier configuration)",
    "model.effective.label": "Next request uses",
    "model.effective.on": "on",
    "model.effective.off": "off",
    "model.effective.value": "{0} ({1})",
    "model.effective.source.catalog": "catalogue default",
    "model.effective.source.explicit_override": "explicit config",
    "model.effective.source.probe": "measured",
    "model.session.switched": "This session now uses {0}",
    "model.session.switchedNextTurn":
      "This session uses {0} from your next message; the turn already running keeps its model",
    "model.session.switchFailed": "Could not switch this session's model: {0}",
    "model.session.pending": "The model change is still saving. Please send again once it finishes.",
    "model.default.adminOnly": "Only an admin can change the default model",
    "model.picker.trigger": "Choose model",
    "model.picker.search": "Search models by name, model or endpoint…",
    "model.picker.empty": "No model matches",
    "model.picker.current": "This session",
    "model.picker.default": "Default",
    "model.picker.author": "Author model · this session",
    "model.picker.reviewer": "Reviewer binding",
    "model.picker.reviewerLink": "Configure reviewer separately",
    "model.picker.reviewerHint":
      "The independent reviewer is bound in model settings and is not changed by this picker.",
    "model.effort.label": "Reasoning effort",
    "model.effort.default": "default",
    "model.effort.unsupported": "This model does not accept that reasoning effort",
    "model.effort.failed": "Could not save the reasoning effort: {0}",
    "model.speed.label": "Speed",
    "model.speed.fast": "Fast",
    "model.speed.fastTip": "Fast priority tier (higher usage)",
    "model.speed.unsupported": "This model does not support the speed toggle",
    "model.speed.failed": "Could not save the speed setting: {0}",
    "model.options.label": "Model options",
  },
  zh: {
    "model.ollama": "Ollama（云端或本地）",
    "model.session.unavailable": "原模型已不可用",
    "model.session.earlier": "{0}（旧配置）",
    "model.effective.label": "下一次请求采用",
    "model.effective.on": "开启",
    "model.effective.off": "关闭",
    "model.effective.value": "{0}（{1}）",
    "model.effective.source.catalog": "目录默认",
    "model.effective.source.explicit_override": "显式配置",
    "model.effective.source.probe": "实测",
    "model.session.switched": "该会话已切换到 {0}",
    "model.session.switchedNextTurn": "该会话将从你的下一条消息起使用 {0}；正在运行的这一轮保持原模型",
    "model.session.switchFailed": "未能切换该会话的模型：{0}",
    "model.session.pending": "模型切换仍在保存，请完成后再发送。",
    "model.default.adminOnly": "只有管理员可以修改默认模型",
    "model.picker.trigger": "选择模型",
    "model.picker.search": "按名称、模型或端点搜索…",
    "model.picker.empty": "没有匹配的模型",
    "model.picker.current": "本会话",
    "model.picker.default": "默认",
    "model.picker.author": "主创作模型 · 本会话",
    "model.picker.reviewer": "独立审阅绑定",
    "model.picker.reviewerLink": "单独配置审阅模型",
    "model.picker.reviewerHint": "独立审阅模型在模型设置中绑定，不会随此选择器改变。",
    "model.effort.label": "推理强度",
    "model.effort.default": "默认",
    "model.effort.unsupported": "当前模型不支持该推理强度",
    "model.effort.failed": "未能保存推理强度：{0}",
    "model.speed.label": "响应速度",
    "model.speed.fast": "Fast",
    "model.speed.fastTip": "开启 Fast 加速通道（提高用量消耗）",
    "model.speed.unsupported": "当前模型不支持速度切换",
    "model.speed.failed": "未能保存速度设置：{0}",
    "model.options.label": "模型选项",
  },
};

export const modelT = copyLookup(MODEL_COPY);

type Bridged = { hint?: (message: string, err?: boolean) => void; openCust?: (tab?: string) => void };

function bridged(): Bridged {
  return ((globalThis as { window?: unknown }).window || {}) as Bridged;
}

function hint(message: string, err = false): void {
  const fn = bridged().hint;
  if (isReady(fn)) fn(message, err);
}

function errorCode(error: unknown): string {
  const code = (error as { code?: unknown } | null)?.code;
  return typeof code === "string" ? code : "";
}

/** Only the latest choice may finish: a quick second pick supersedes the first. */
let choiceSeq = 0;
const pendingChoices = new Set<number>();

/** An optimistic selection is not yet the configuration admission will use. */
export function composerModelChoicePending(): boolean {
  return pendingChoices.size > 0;
}

/**
 * The server default only: the stores move at once, a refusal puts them back
 * -- unless a newer choice has moved them since. A profile id activates that
 * profile, which rewrites the live model, i.e. the list's first entry: the
 * list is reloaded so that entry names what the daemon now runs, instead of a
 * model id the next pick would be refused for (`model_selection_stale`).
 */
async function chooseDefaultModel(id: string, seq: number): Promise<boolean> {
  const previous = defaultModel.value;
  const previousName = defaultModelName.value;
  defaultModel.value = id;
  defaultModelName.value = composerModelName(id);
  if (!currentId.peek()) {
    syncEffortWithSelection();
    syncSpeedWithSelection();
  }
  try {
    await queueModelWrite(async () => {
      const { data } = await v2<{ settings?: Record<string, unknown> }>("/v2/settings", {
        method: "PATCH",
        body: { "llm.default_model": id, default_model: id },
      });
      return data as Record<string, unknown>;
    });
  } catch (error) {
    if (seq === choiceSeq) {
      defaultModel.value = previous;
      defaultModelName.value = previousName;
    }
    return Promise.reject(error);
  }
  if (seq === choiceSeq) void loadModels();
  return true;
}

/**
 * Re-pins and default writes share one queue. Concurrent defaults could
 * otherwise finish in reverse order, even while the selector showed the
 * newest choice. A slow request must not be overtaken after a timeout: its
 * server-side write is still capable of undoing a newer choice.
 */
let modelWriteChain: Promise<unknown> = Promise.resolve();

function queueModelWrite(write: () => Promise<Record<string, unknown>>): Promise<Record<string, unknown>> {
  const sent = modelWriteChain.then(write);
  modelWriteChain = sent.catch(() => undefined);
  return sent;
}

/**
 * Choose an entry. With a session open, that session is re-pinned to it first
 * (`POST /frames/{id}/model-binding {model_id}`): a session runs on the
 * configuration it is pinned to, so `PUT /models/default` alone -- all this
 * used to do -- changed what new sessions bind and nothing in the
 * conversation on screen. It then becomes the server default too
 * (`PUT /models/default`; a profile id activates that profile), so new
 * conversations start on it.
 *
 * A refused re-pin changes nothing, the default included. A refused default
 * (in team mode only an admin may set it) leaves the session's switch in
 * place: that one was the session owner's to make.
 */
export async function chooseComposerModel(id: string): Promise<boolean> {
  const seq = ++choiceSeq;
  pendingChoices.add(seq);
  try {
    return await applyComposerModel(id, seq);
  } finally {
    pendingChoices.delete(seq);
  }
}

async function applyComposerModel(id: string, seq: number): Promise<boolean> {
  const frameId = currentId.peek();
  if (!frameId) {
    try {
      return await chooseDefaultModel(id, seq);
    } catch (error) {
      if (seq === choiceSeq && errorCode(error) === "admin_only") {
        hint(modelT("model.default.adminOnly"));
      }
      return false;
    }
  }
  const shown = sessionModelPin.peek();
  const previous = shown?.frameId === frameId ? shown : knownPins.get(frameId) || null;
  setPin({ frameId, profileId: id, revision: 0 });
  try {
    await chooseDefaultModel(id, seq);
  } catch (error) {
    if (seq !== choiceSeq) return false;
    if (currentId.peek() === frameId) {
      if (!previous) knownPins.delete(frameId);
      setPin(previous);
      hint(modelT("model.session.switchFailed", apiErrorText(error)), true);
    }
    return false;
  }
  if (seq !== choiceSeq) return false;
  if (currentId.peek() === frameId) {
    const list = models.value as ComposerModel[];
    const name = list.find((entry) => entry.id === id)?.name || id;
    hint(modelT(running.peek() ? "model.session.switchedNextTurn" : "model.session.switched", name));
  }
  return true;
}

export { t };
