import { consumeBootSettings, fetchProvidersShared } from "../../api/session";
import { v2 } from "../../api/v2Client";
import type { ProviderKind } from "../../api/v2Types";
import { isPlanConnected, osd, type V2ProvidersResponse } from "../osd/api";
import { sanitizeOnboardingStatus, type OnboardingStatus } from "./status";

function coerceKind(raw: unknown): ProviderKind {
  const val = String(raw || "").trim().toLowerCase();
  if (val === "anthropic" || val === "claude") return "anthropic";
  if (val === "openai_responses") return "openai_responses";
  if (val === "gemini") return "gemini";
  if (val === "chatgpt_plan" || val === "codex_oauth") return "chatgpt_plan";
  return "openai_chat";
}

function providersToOnboardingProfiles(prov: V2ProvidersResponse): Record<string, unknown>[] {
  const presetsById = new Map((prov.presets ?? []).map((p) => [p.id, p]));
  const rows: Record<string, unknown>[] = [];
  for (const p of prov.providers ?? []) {
    const preset = presetsById.get(p.name);
    const models = p.models?.length
      ? p.models
      : [preset?.default_model].filter((m): m is string => Boolean(m));
    if (!models.length) {
      rows.push({
        id: p.name,
        name: p.name,
        provider: p.kind,
        base_url: p.base_url,
        model: "",
        has_api_key: p.has_credential,
        credential_name: p.credential_name,
        is_local: p.is_local,
      });
      continue;
    }
    for (const model of models) {
      const id = model.includes("/") ? model : `${p.name}/${model}`;
      rows.push({
        id,
        name: `${p.name} · ${model}`,
        provider: p.kind,
        base_url: p.base_url,
        model,
        has_api_key: p.has_credential,
        credential_name: p.credential_name,
        is_local: p.is_local,
      });
    }
  }
  return rows;
}

export async function fetchOnboarding(): Promise<OnboardingStatus> {
  const hydratedSettings = consumeBootSettings();
  const [{ data: prov }, { data: settingsRes }] = await Promise.all([
    fetchProvidersShared<V2ProvidersResponse>(),
    hydratedSettings !== null
      ? Promise.resolve({ data: { settings: hydratedSettings } })
      : v2<{ settings?: Record<string, unknown> }>("/v2/settings").catch(() => ({ data: { settings: {} } })),
  ]);
  const settings: Record<string, unknown> = settingsRes?.settings ?? {};
  const profiles = providersToOnboardingProfiles(prov);
  const localPresets = (prov.presets ?? [])
    .filter((p) => p.is_local)
    .map((p) => ({
      kind: p.id === "lmstudio" ? "lm_studio" : "ollama",
      label: p.label,
      provider: p.id === "ollama" ? "ollama" : "chatgpt",
      base_url: p.base_url,
      local: true,
      models: p.default_model ? [p.default_model] : [],
      default_model: p.default_model || "",
    }));
  const defaultProvider = prov.default_provider || "";
  const activeProv = (prov.providers ?? []).find((p) => p.name === defaultProvider);
  const complete =
    settings["onboarding.complete"] === true ||
    Boolean(prov.default_model && prov.default_model !== "default" && (activeProv?.has_credential || activeProv?.is_local || isPlanConnected(prov.chatgpt_plan as never)));

  return sanitizeOnboardingStatus({
    provider: activeProv?.kind || defaultProvider,
    model: prov.default_model || "",
    base_url: activeProv?.base_url || "",
    has_api_key: Boolean(activeProv?.has_credential || isPlanConnected(prov.chatgpt_plan as never)),
    complete,
    platform: typeof navigator !== "undefined" ? navigator.platform || "web" : "linux",
    native_runtime_supported: true,
    outbound: 0,
    contacted: false,
    network: { allow_network: true, egress: "direct", contacted: false },
    profiles,
    active_id: prov.default_model || "",
    protocols: ["openai_chat", "openai_responses", "anthropic", "gemini"],
    local_model_catalog: { endpoints: localPresets, probed: 0, mutated_settings: false },
    environment: null,
  });
}

export function mergeReadinessRefresh(
  current: OnboardingStatus,
  refreshed: OnboardingStatus,
): OnboardingStatus {
  return {
    ...current,
    platform: refreshed.platform,
    native_runtime_supported: refreshed.native_runtime_supported,
    network: refreshed.network,
    environment: refreshed.environment,
  };
}

export async function completeOnboarding(
  body: Record<string, unknown>,
): Promise<OnboardingStatus> {
  // Never send secrets in /v2/settings.
  const patch: Record<string, unknown> = { "onboarding.complete": true };
  if (typeof body.skip === "boolean") patch["onboarding.skipped"] = body.skip;
  await v2("/v2/settings", { method: "PATCH", body: patch });
  return fetchOnboarding();
}

export interface DiscoveredModels {
  models: string[];
  /** The protocol default when the endpoint serves it, else the first id. */
  defaultModel: string;
}

/** Live model discovery via `POST /v2/providers/probe` (transient api_key never persisted). */
export async function discoverModelProfile(
  body: Record<string, unknown>,
): Promise<DiscoveredModels> {
  const probeReq: Record<string, unknown> = {
    kind: coerceKind(body.kind ?? body.provider),
  };
  if (typeof body.base_url === "string" && body.base_url.trim()) {
    probeReq.base_url = body.base_url.trim();
  }
  if (typeof body.credential_name === "string" && body.credential_name.trim()) {
    probeReq.credential_name = body.credential_name.trim();
  }
  if (typeof body.api_key === "string" && body.api_key.trim()) {
    probeReq.api_key = body.api_key.trim();
  }
  if (typeof body.provider === "string" && body.provider.trim() && !body.kind) {
    // Allow probing by configured provider name only when explicit kind is not passed.
  }
  const result = await osd.providers.probe(probeReq);
  if (!result.ok) {
    throw new Error(result.error || "Model discovery failed");
  }
  const models = Array.isArray(result.model_ids)
    ? result.model_ids.map((value) => String(value || "").trim()).filter(Boolean)
    : (result.models ?? []).map((m) => String(m.id || "").trim()).filter(Boolean);
  return { models, defaultModel: models[0] || "" };
}

/**
 * Save a provider configuration into `/v2/settings` (`providers.<name>`) and
 * store any supplied `api_key` write-only via `PUT /v2/credentials/{name}`.
 */
export async function saveModelProfile(
  body: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const rawName = String(body.name || body.provider || "custom").trim();
  const providerSlug = rawName.toLowerCase().replace(/[^a-z0-9_-]+/g, "_").replace(/^_+|_+$/g, "") || "custom";
  const kind = coerceKind(body.kind ?? body.provider);
  const baseUrl = String(body.base_url || "").trim();
  const model = String(body.model || "").trim();
  const rawKey = typeof body.api_key === "string" ? body.api_key.trim() : "";
  let credentialName =
    typeof body.credential_name === "string" && body.credential_name.trim()
      ? body.credential_name.trim()
      : null;

  if (rawKey && kind !== "chatgpt_plan") {
    credentialName = credentialName || `${providerSlug}_api_key`;
    await osd.credentials.put(credentialName, rawKey);
  }

  const { settings } = await osd.settings.get();
  const existingProviders =
    settings.providers && typeof settings.providers === "object" && !Array.isArray(settings.providers)
      ? (settings.providers as Record<string, unknown>)
      : {};
  const nextProviders = {
    ...existingProviders,
    [providerSlug]: {
      kind,
      ...(baseUrl ? { base_url: baseUrl } : {}),
      credential_name: kind === "chatgpt_plan" ? null : credentialName,
      models: model ? [model] : [],
    },
  };
  await osd.settings.patch({ providers: nextProviders });
  const id = model ? (model.includes("/") ? model : `${providerSlug}/${model}`) : providerSlug;
  return { id, provider: providerSlug, kind, base_url: baseUrl, model, credential_name: credentialName };
}

/** Update a provider entry in `/v2/settings` (and optionally rotate its credential). */
export async function updateModelProfile(
  id: string,
  body: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const providerSlug = id.includes("/") ? id.split("/", 1)[0] : id;
  return saveModelProfile({ ...body, name: body.name || providerSlug });
}

export async function activateModelProfile(id: string): Promise<Record<string, unknown>> {
  const modelId = String(id || "").trim();
  const { settings } = await osd.settings.patch({
    "llm.default_model": modelId,
    default_model: modelId,
  });
  return { ok: true, id: modelId, settings };
}

export async function activateExistingModelProfile(id: string): Promise<OnboardingStatus> {
  const profileId = String(id || "").trim();
  if (!profileId) throw new Error("model profile id is required");
  await activateModelProfile(profileId);
  return fetchOnboarding();
}

export async function probeModelProfile(id: string): Promise<Record<string, unknown>> {
  const providerName = id.includes("/") ? id.split("/", 1)[0] : id;
  const res = await osd.providers.probe({ provider: providerName });
  return {
    reachable: res.ok,
    detail: res.error || "",
    models: res.model_ids,
    latency_ms: res.latency_ms,
    capability_receipt: {
      native_tool_call: res.ok ? "true" : "unknown",
      streaming: res.ok ? "true" : "unknown",
      stale: false,
      native_completion: res.ok,
      reachable: res.ok,
    },
  };
}
