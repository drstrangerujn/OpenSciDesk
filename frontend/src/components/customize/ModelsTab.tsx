import { ModelSettings } from "../../features/osd/ModelSettings";
import { plainCopy } from "../../features/osd/plain-copy";
import { useEffect, useRef, useState } from "preact/hooks";
import { LANG, t } from "../../i18n";
import { publicModelId, publicText } from "../../features/scrub/scrub";
import { api, apiErrorText } from "../../features/customize/api";
import { refreshCustTab } from "../../features/customize/actions";
import { captureFlipRects, playFlipRects } from "../../features/motion/kernel";
import { defaultModel } from "../../stores/customize";
import {
  asList,
  asString,
  hint,
  loadModels,
  refreshKeyBanner,
} from "../../features/customize/host";
import {
  loopbackModelBase,
  modelProtocolOptions,
  protocolLabelOf,
  readCapabilityReceipt,
  readEffectiveCapabilities,
  sanitizeLocalModelDiscovery,
  type CapabilityReceipt,
  type EffectiveCapabilities,
  type LocalDiscovery,
  type ProtocolOption,
} from "../../features/customize/models";
import {
  endpointHost,
  groupProfiles,
  opencodePlanOf,
  readDiscovery,
  type EndpointDiscovery,
  type EndpointProfile,
} from "../../features/customize/endpoint-groups";
import { CapabilityBadges } from "../onboarding/CapabilityBadges";
import { HelpFaq } from "../onboarding/HelpFaq";
import { useAlive } from "./use-timer-lease";
import { useTabRead } from "./hooks";
import { TwoStepDelete } from "./TwoStepDelete";
import { Empty, Hdr, Pill, Subhead } from "./ui";

type Profile = Record<string, unknown>;

/**
 * UI-LIVE-06 copy. Feature-local on purpose: `i18n/en.ts` / `zh.ts` are
 * generated extracts of the legacy dictionary and are byte-checked.
 */
const COPY = {
  en: {
    liveSource: "In use now · from the daemon's environment or saved settings, not a saved profile",
    liveNoProfiles: "No saved profiles. The active model above comes from the environment or saved settings.",
    envKey: "Key from environment",
    addProviderBtn: "+ Add provider / models",
    syncGroupBtn: "Sync / add models",
    planGroup: "ChatGPT Plan",
    nameLabel: "Provider name / alias (used as the batch-save name prefix)",
    protocolLabel: "Protocol",
    baseUrlLabel: "Endpoint base URL",
    keyLabel: "API Key",
    keySyncHint: "Leave blank when syncing an existing provider's models to reuse its saved key",
    modelLabel: "Single model ID (optional)",
    fetchBtn: "Fetch all models from endpoint",
    fetching: "Fetching models…",
    fetchedEmpty: "No models returned; enter a model ID manually",
    fetchFailed: "Fetching models from {0} failed: {1}",
    selectAll: "Select all",
    selectedCount: "{0} of {1} selected",
    batchHint: "Checked models are saved as profiles in one go, sharing the endpoint and key above; with none checked, the manually entered model is saved.",
    batchSaved: "Saved {0} model profiles",
    batchSavedSkipped: "Saved {0} model profiles, skipped {1} already configured",
    groupModels: "{0} models",
    groupDefaultEndpoint: "protocol default endpoint",
    truncatedFlag: "The endpoint named more models than one read may fetch; this may not be the full list ({0}).",
    truncPage: "page limit reached",
    truncModels: "model limit reached",
    truncPagination: "listing stopped early",
    searchPlaceholder: "Filter by model ID…",
    noMatch: "No models match this filter",
    selectVisible: "Select the {0} shown",
    refreshPlanBtn: "Refresh plan models",
    planRefreshed: "Refreshed ChatGPT Plan models",
    groupFilterPh: "Filter models in this group…",
    groupFilterEmpty: "No models in this group match the filter",
    deleteGroupBtn: "Delete group",
    deletingGroup: "Deleting…",
    deleteGroupQuestion: "Delete all {1} models and saved key in “{0}”?",
    groupDeleted: "Deleted {0} models from {1}",
    syncOpencodeGroupBtn: "Sync subscription models",
    opencodeTitle: "OpenCode Go / Zen Subscription",
    opencodeSub: "Enter your OpenCode Console API key once. Each model is automatically routed to its matching protocol (OpenAI Chat, Responses, Anthropic, Gemini) and grouped under one subscription card.",
    opencodePlanLabel: "Subscription tier",
    opencodePlanGo: "OpenCode Go (Subscription)",
    opencodePlanZen: "OpenCode Zen (Pay-as-you-go)",
    opencodeKeyPh: "OpenCode Console API Key",
    opencodeKeyReusePh: "Leave blank to reuse saved key, or enter a new key to rotate",
    opencodeIncludeFree: "Include *-free models (usually restricted to OpenCode client)",
    opencodeSyncBtn: "Sync {0} models",
    opencodeSyncing: "Syncing {0}…",
    opencodeSynced: "Synced {0}: added {1}, updated {2}, skipped {3}",
    opencodeKeyRequired: "Enter your OpenCode Console API key first",
  },
  zh: {
    liveSource: "当前在用 · 来自环境变量或已保存设置",
    liveNoProfiles: "尚未保存自定义配置档，当前使用上方环境变量模型。",
    envKey: "密钥来自环境变量",
    addProviderBtn: "+ 添加代理商 / 模型",
    syncGroupBtn: "追加 / 同步该代理模型",
    planGroup: "ChatGPT 订阅",
    nameLabel: "代理商名称 / 别名（批保存用作名称前缀）",
    protocolLabel: "接入协议",
    baseUrlLabel: "接口地址 Base URL",
    keyLabel: "API Key",
    keySyncHint: "同步已有代理商模型时可留空，将复用已保存密钥",
    modelLabel: "手动填写单个模型 ID（可选）",
    fetchBtn: "从代理商拉取全部模型",
    fetching: "正在拉取模型…",
    fetchedEmpty: "接口未返回模型列表，可直接手动填写模型 ID",
    fetchFailed: "从 {0} 拉取模型失败：{1}",
    selectAll: "全选",
    selectedCount: "已选 {0}/{1}",
    batchHint: "勾选的模型将共用上方地址与密钥、一次保存为多个配置档；未勾选时保存手动填写的模型。",
    batchSaved: "已保存 {0} 个模型配置档",
    batchSavedSkipped: "已保存 {0} 个模型配置档，跳过 {1} 个已配置",
    groupModels: "{0} 个模型",
    groupDefaultEndpoint: "协议默认端点",
    truncatedFlag: "接口返回的模型超出单次可读取上限，以下可能不是全部模型（{0}）。",
    truncPage: "已达分页上限",
    truncModels: "已达模型数上限",
    truncPagination: "分页提前中断",
    searchPlaceholder: "按模型 ID 筛选…",
    noMatch: "没有匹配的模型",
    selectVisible: "全选筛选结果（{0}）",
    refreshPlanBtn: "刷新订阅模型",
    planRefreshed: "已刷新 ChatGPT 订阅模型",
    groupFilterPh: "按模型名筛选本组…",
    groupFilterEmpty: "本组没有匹配的模型",
    deleteGroupBtn: "删除整组",
    deletingGroup: "正在删除…",
    deleteGroupQuestion: "确认删除「{0}」下的全部 {1} 个模型及其保存的密钥？",
    groupDeleted: "已从「{1}」删除 {0} 个模型",
    syncOpencodeGroupBtn: "同步该订阅模型",
    opencodeTitle: "OpenCode Go / Zen 订阅",
    opencodeSub: "填一次 OpenCode 控制台 API Key，自动按各模型协议（OpenAI Chat / Responses / Anthropic / Gemini）分流并归入同一个订阅分组。",
    opencodePlanLabel: "订阅类型",
    opencodePlanGo: "OpenCode Go（订阅制）",
    opencodePlanZen: "OpenCode Zen（按量）",
    opencodeKeyPh: "OpenCode 控制台 API Key",
    opencodeKeyReusePh: "留空复用已保存密钥，或填新 Key 一键更新",
    opencodeIncludeFree: "包含 *-free 免费模型（服务端通常限制仅 OpenCode 客户端可用）",
    opencodeSyncBtn: "一键同步 {0} 模型",
    opencodeSyncing: "正在同步 {0}…",
    opencodeSynced: "已同步 {0}：新增 {1} 个，更新密钥 {2} 个，已存在 {3} 个",
    opencodeKeyRequired: "请先填写 OpenCode 控制台 API Key",
  },
} as const;

function copy(key: keyof (typeof COPY)["en"], ...args: (string | number)[]): string {
  return (LANG === "zh" ? COPY.zh : COPY.en)[key].replace(
    /\{(\d+)\}/g,
    (_match, index: string) => String(args[Number(index)] ?? ""),
  );
}

/**
 * The key half of a profile row. `has_api_key` is only "holds a key of its
 * own", so a profile dispatched under the daemon's environment key for the same
 * provider read "No key" beside a `ready` card; `credential_source` says which.
 */
export function profileKeyLabel(p: Record<string, unknown>): string {
  if (p.provider === "chatgpt_plan") {
    return p.credential_source === "chatgpt_plan"
      ? (LANG === "zh" ? "ChatGPT 已授权" : "ChatGPT authorized")
      : (LANG === "zh" ? "ChatGPT 授权不可用" : "ChatGPT authorization unavailable");
  }
  if (p.has_api_key) return t("cust.models.hasKey");
  if (p.credential_source === "environment") return copy("envKey");
  if (p.credential_source === "local" || loopbackModelBase(p.base_url)) {
    return t("cust.models.local.keyless");
  }
  return t("cust.models.noKey");
}

type LiveModel = { provider: string; model: string; baseUrl: string; hasKey: boolean };

/**
 * What `GET /config/llm` says the daemon runs on. Never carries key material.
 * The model id and protocol go through `publicModelId`, not `publicText`: the
 * generic credential regex rendered `ark-code-latest` as "[redacted]" (the
 * hazard `features/customize/models.ts` `entryText` already names).
 */
function readLiveModel(raw: unknown): LiveModel | null {
  if (!raw || typeof raw !== "object") return null;
  const row = raw as Record<string, unknown>;
  const model = publicModelId(asString(row.model), 200);
  const provider = publicModelId(asString(row.provider), 64);
  if (!model || (row.has_api_key !== true && !loopbackModelBase(row.base_url))) return null;
  return {
    provider,
    model,
    baseUrl: publicText(asString(row.base_url), 300).trim(),
    hasKey: row.has_api_key === true,
  };
}

export function ModelsTab({ expert = true }: { expert?: boolean } = {}) {
  const alive = useAlive();
  const [err, setErr] = useState<string | null>(null);
  const [data, setData] = useState<{
    profiles: Profile[];
    active_id: string;
    protocols: unknown[];
  }>({ profiles: [], active_id: "", protocols: [] });
  const [live, setLive] = useState<LiveModel | null>(null);
  const [discovery, setDiscovery] = useState<LocalDiscovery | null>(null);
  const [scanning, setScanning] = useState(false);
  const [scanErr, setScanErr] = useState<string | null>(null);
  const [editing, setEditing] = useState<Profile | null>(null);
  const [name, setName] = useState("");
  const [provider, setProvider] = useState("chatgpt");
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [saving, setSaving] = useState(false);
  // Set when the form was opened from a provider group's "sync / add models"
  // button: the discover request may then omit the key and charge the read to
  // one of the group's saved profiles (its stored credential) instead.
  const [prefillProfileId, setPrefillProfileId] = useState("");
  // Models checked from the endpoint's real list. Batch mode (create only):
  // checked models save as profiles in one request; an empty selection falls
  // back to the manually entered model, which is also how a fetch that failed
  // or returned nothing still saves a profile.
  const [picked, setPicked] = useState<string[]>([]);
  // The add/edit form lives in its own collapsible section, collapsed by
  // default in both Simple and Expert modes; the configured groups are always
  // on the page. Editing a row opens (and scrolls to) the form; saving,
  // cancelling or deleting the row closes it again.
  const [formOpen, setFormOpen] = useState(false);
  const [formRevision, setFormRevision] = useState(0);

  useTabRead(
    "models",
    async (current) => {
      // The live configuration alongside the saved profiles. An install
      // driven by `.env` has no profiles at all, and this tab then said "No
      // models configured yet" while every turn ran on the environment's
      // model. Best-effort: an unreadable config must not hide the profiles.
      const [next, conf] = await Promise.all([
        api("/model-profiles"),
        api("/config/llm").catch(() => null),
      ]);
      if (!current()) return;
      setData({
        profiles: asList(next.profiles) as Profile[],
        active_id: asString(next.active_id),
        protocols: asList(next.protocols),
      });
      setLive(readLiveModel(conf));
    },
    setErr,
  );

  const protocols: ProtocolOption[] = modelProtocolOptions(data.protocols);
  const protocolIds = new Set(protocols.map((item) => item.value));
  const withheldInUi = new Set(["codex_oauth", "chatgpt_plan", "gemini"]);
  const customProtocols = protocols.filter(
    (item) => !withheldInUi.has(item.value) || (item.value === editing?.provider && item.value !== "chatgpt_plan"),
  );

  const resetForm = () => {
    setEditing(null);
    setName("");
    setProvider("chatgpt");
    setBaseUrl("");
    setModel("");
    setApiKey("");
    setPicked([]);
    setPrefillProfileId("");
    setFormRevision((n) => n + 1);
    setFormOpen(false);
  };

  /** Bring the form section into view once the expand has rendered. */
  const locateForm = () => {
    if (typeof document === "undefined" || !document.getElementById) return;
    window.setTimeout(() => {
      document
        .getElementById("profile-form-section")
        ?.scrollIntoView?.({ block: "start", behavior: "smooth" });
    }, 0);
  };

  const startEdit = (p: Profile) => {
    setEditing(p);
    setName(asString(p.name));
    setProvider(protocolIds.has(asString(p.provider)) ? asString(p.provider) : asString(p.provider));
    setBaseUrl(asString(p.base_url));
    setModel(asString(p.model));
    setApiKey("");
    setPicked([]);
    setPrefillProfileId("");
    setFormRevision((n) => n + 1);
    setFormOpen(true);
    locateForm();
  };

  /**
   * Open the form in add mode prefilled with one existing provider group's
   * endpoint and protocol, so more of that proxy's models are one fetch away
   * — without re-entering the credential (the key field stays blank and the
   * discovery read is charged to a profile of the group).
   */
  const startGroupSync = (group: ReturnType<typeof groupProfiles>[number]) => {
    setEditing(null);
    setName(group.labelSource === "vendor" ? group.label : "");
    setProvider(group.provider);
    setBaseUrl(group.endpoint);
    setModel("");
    setApiKey("");
    setPicked([]);
    setPrefillProfileId(asString(group.profiles[0]?.id));
    setFormRevision((n) => n + 1);
    setFormOpen(true);
    locateForm();
  };

  const startAdd = () => {
    resetForm();
    setFormOpen(true);
    locateForm();
  };

  const runLocalScan = async (force: boolean) => {
    setScanning(true);
    setScanErr(null);
    try {
      const result = sanitizeLocalModelDiscovery(
        await api("/model-endpoints/discover" + (force ? "?force=1" : "")),
      );
      if (alive()) setDiscovery(result);
    } catch (error) {
      if (alive())
        setScanErr(
          t("cust.models.local.error", publicText((error as Error).message, 240)),
        );
    } finally {
      if (alive()) setScanning(false);
    }
  };

  const sub = expert ? plainCopy("models.subtitle.expert") : plainCopy("models.subtitle.simple");

  if (err) {
    return (
      <div>
        <Hdr title={plainCopy("settings.tab.models")} sub={sub} />
        <ModelSettings expert={expert} />
        <Empty>{err}</Empty>
      </div>
    );
  }

  // The configured list sits directly on the page in both Simple and Expert
  // modes: a provider hidden behind a second disclosure was invisible until
  // two collapsibles were opened in a row.
  const configuredSection = (
    <>
      <div class="prof-section-head">
        <Subhead>{t("cust.models.configuredHeading")}</Subhead>
        <button type="button" class="outline-btn small prof-add-btn" onClick={startAdd}>
          {copy("addProviderBtn")}
        </button>
      </div>
      {live && !data.active_id ? liveModelRow(live, protocols) : null}
      {!data.profiles.length ? (
        <Empty>{live && !data.active_id ? copy("liveNoProfiles") : t("cust.models.empty2")}</Empty>
      ) : (
        groupProfiles(data.profiles as EndpointProfile[], protocols).map((group) => (
          <ProfileGroup
            key={group.key}
            group={group}
            activeId={data.active_id}
            protocols={protocols}
            onEdit={startEdit}
            onSync={startGroupSync}
            onDeleted={(p) => {
              if (editing && editing.id === p.id) resetForm();
            }}
            onGroupDeleted={(ids) => {
              if (editing && ids.includes(asString(editing.id))) resetForm();
            }}
          />
        ))
      )}
    </>
  );

  const formSection = (
    <details
      id="profile-form-section"
      class="osd-section"
      data-profile-form={editing ? "edit" : "add"}
      open={formOpen}
      onToggle={(e) => setFormOpen((e.currentTarget as HTMLDetailsElement).open)}
    >
      <summary>{editing
        ? t("cust.models.editHeading", asString(editing.name || editing.id))
        : t("cust.models.addHeading")}</summary>
      <div class="skill-form">
        <label class="skill-lbl">{copy("nameLabel")}</label>
        <input
          class="cust-input"
          placeholder={t("cust.models.namePlaceholder")}
          autocomplete="off"
          value={name}
          onInput={(e) => setName((e.target as HTMLInputElement).value)}
        />
        <label class="skill-lbl">{copy("protocolLabel")}</label>
        <select
          class="cust-input"
          value={provider}
          onChange={(e) => {
            setProvider((e.target as HTMLSelectElement).value);
            setPicked([]);
            setPrefillProfileId("");
          }}
        >
          {customProtocols.map((p) => (
            <option value={p.value} key={p.value}>
              {p.label}
            </option>
          ))}
          {(editing && !protocolIds.has(asString(editing.provider))) ||
          (!editing && prefillProfileId && !protocolIds.has(provider)) ? (
            <option value={editing ? asString(editing.provider) : provider} disabled data-legacy="true">
              {(editing ? asString(editing.provider) : provider) || "—"}
            </option>
          ) : null}
        </select>
        <label class="skill-lbl">{copy("baseUrlLabel")}</label>
        <input
          class="cust-input"
          placeholder={t("cust.models.baseUrlPlaceholder")}
          autocomplete="off"
          value={baseUrl}
          onInput={(e) => {
            setBaseUrl((e.target as HTMLInputElement).value);
            setPicked([]);
            setPrefillProfileId("");
          }}
        />
        <label class="skill-lbl">{copy("keyLabel")}</label>
        <input
          class="cust-input"
          type="password"
          placeholder={
            editing
              ? editing.has_api_key
                ? t("cust.models.keyPlaceholderSet")
                : t("cust.models.keyPlaceholderUnset")
              : "API Key"
          }
          autocomplete="new-password"
          value={apiKey}
          onInput={(e) => setApiKey((e.target as HTMLInputElement).value)}
        />
        {!apiKey && prefillProfileId ? (
          <div class="ds prof-key-hint">{copy("keySyncHint")}</div>
        ) : null}
        {/* The batch flow sits right under the credential: pull the whole
            catalog, keep every model checked, and one save writes the lot. */}
        <EndpointModelPanel
          key={formRevision}
          resetToken={formRevision}
          provider={provider}
          baseUrl={baseUrl}
          apiKey={apiKey}
          profileId={prefillProfileId}
          mode={editing ? "single" : "batch"}
          value={model}
          onPick={(pickedModel) => {
            setModel(pickedModel);
            if (!name.trim()) setName(pickedModel);
          }}
          selected={picked}
          onSelectedChange={setPicked}
        />
        <label class="skill-lbl">{copy("modelLabel")}</label>
        <input
          class="cust-input"
          placeholder={t("cust.models.modelPlaceholder2")}
          autocomplete="off"
          value={model}
          onInput={(e) => setModel((e.target as HTMLInputElement).value)}
        />
        <div class="form-actions">
          <button
            type="button"
            class="solid-btn"
            disabled={saving}
            onClick={async () => {
              const nm = name.trim() || model.trim();
              if (!editing && picked.length) {
                // Batch: every checked model becomes a profile of the same
                // endpoint + credential, in one request the server persists as
                // one transaction. A lost answer and its retry are safe: the
                // retry meets the models the first save wrote and skips them
                // instead of duplicating them.
                setSaving(true);
                const batchBody: Record<string, unknown> = {
                  base_url: baseUrl.trim(),
                  models: picked,
                };
                if (protocolIds.has(provider)) batchBody.provider = provider;
                if (name.trim()) batchBody.name_prefix = name.trim();
                if (apiKey) batchBody.api_key = apiKey;
                else if (prefillProfileId) batchBody.profile_id = prefillProfileId;
                try {
                  const answer = await api("/model-profiles/batch", {
                    method: "POST",
                    body: JSON.stringify(batchBody),
                  });
                  const createdCount = Math.max(0, Math.floor(Number(answer.created_count) || 0));
                  const skippedCount = asList(answer.skipped).length;
                  hint(
                    skippedCount
                      ? copy("batchSavedSkipped", createdCount, skippedCount)
                      : copy("batchSaved", createdCount),
                  );
                  await loadModels();
                  resetForm();
                  setSaving(false);
                  refreshCustTab("models");
                } catch (e) {
                  setSaving(false);
                  hint(t("artifact.save.err", apiErrorText(e)), true);
                }
                return;
              }
              if (!nm) {
                hint(t("toast.specialist.enterName"), true);
                return;
              }
              setSaving(true);
              const body: Record<string, unknown> = {
                name: nm,
                base_url: baseUrl.trim(),
                model: model.trim(),
              };
              if (protocolIds.has(provider)) body.provider = provider;
              if (apiKey) body.api_key = apiKey;
              else if (!editing && prefillProfileId) body.profile_id = prefillProfileId;
              try {
                if (editing) {
                  await api(`/model-profiles/${editing.id}`, {
                    method: "PATCH",
                    body: JSON.stringify(body),
                  });
                  hint(t("toast.models.updated", nm));
                } else {
                  await api("/model-profiles", {
                    method: "POST",
                    body: JSON.stringify(body),
                  });
                  hint(t("toast.models.added", nm));
                }
                if (editing && editing.id === data.active_id) await refreshKeyBanner();
                // `#model-select` lists every saved profile by id and name.
                await loadModels();
                resetForm();
                setSaving(false);
                refreshCustTab("models");
              } catch (e) {
                setSaving(false);
                hint(t("artifact.save.err", apiErrorText(e)), true);
              }
            }}
          >
            {saving
              ? t("common.saving")
              : editing
                ? t("cust.models.updateBtn")
                : t("cust.models.addBtn")}
          </button>
          {editing ? (
            <button type="button" class="outline-btn small" onClick={resetForm}>
              {t("cust.models.cancelEdit")}
            </button>
          ) : null}
        </div>
      </div>
    </details>
  );

  return (
    <div>
      <Hdr title={plainCopy("settings.tab.models")} sub={sub} />
      <ModelSettings expert={expert} />
      <OpenCodeSubscriptionCard profiles={data.profiles} />
      {expert ? (
        <>
          <Subhead>{t("cust.models.local.title")}</Subhead>
          <div class="cust-sub">{t("cust.models.local.desc")}</div>
          <div class="form-actions">
            <button
              type="button"
              class="outline-btn small"
              disabled={scanning}
              onClick={() => void runLocalScan(true)}
            >
              {scanning ? t("cust.models.local.scanning") : t("cust.models.local.scan")}
            </button>
          </div>
          <div class="local-model-results">
            {scanErr ? <div class="timeline-error">{scanErr}</div> : null}
            {scanning && !discovery ? (
              <Empty>{t("cust.models.local.scanning")}</Empty>
            ) : discovery ? (
              discovery.endpoints.length ? (
                discovery.endpoints.map((endpoint) => (
                  <LocalEndpointRow
                    key={endpoint.base_url}
                    endpoint={endpoint}
                    profiles={data.profiles}
                  />
                ))
              ) : (
                <Empty>{t("cust.models.local.none")}</Empty>
              )
            ) : (
              <Empty>{t("cust.models.local.idle")}</Empty>
            )}
          </div>
          {configuredSection}
          {formSection}
        </>
      ) : (
        <>
          {configuredSection}
          {formSection}
        </>
      )}
      <HelpFaq topics={["plan", "models"]} />
    </div>
  );
}

/**
 * The endpoint's real model list, fetched with the URL and credential the form
 * already holds. In `batch` mode (create) it is a checkbox list: select all or
 * pick a few, and one save turns each checked model into a profile sharing
 * that endpoint and key. In `single` mode (edit) it stays the old picker: one
 * model into the form's model field, saved by the form's own update button.
 */
export function EndpointModelPanel({
  resetToken = 0,
  provider,
  baseUrl,
  apiKey,
  profileId = "",
  mode,
  value,
  onPick,
  selected,
  onSelectedChange,
}: {
  resetToken?: number;
  provider: string;
  baseUrl: string;
  apiKey: string;
  /** A saved profile of the endpoint being synced; lets the read reuse its stored credential. */
  profileId?: string;
  mode: "batch" | "single";
  value: string;
  onPick: (model: string) => void;
  selected: string[];
  onSelectedChange: (models: string[]) => void;
}) {
  const scopeKey = `${resetToken}\0${provider}\0${baseUrl.trim()}\0${profileId}\0${mode}`;
  const [fetchedScope, setFetchedScope] = useState("");
  const [fetching, setFetching] = useState(false);
  const [options, setOptions] = useState<string[]>([]);
  const [truncated, setTruncated] = useState<EndpointDiscovery | null>(null);
  const [fetchErr, setFetchErr] = useState("");
  // Local filter over the fetched ids. It narrows what is SHOWN, never what
  // was chosen: selection lives in the parent's `selected` list, so a model
  // hidden by the filter keeps its checked state and is still saved.
  const [query, setQuery] = useState("");
  const runRef = useRef(0);
  const scopeRef = useRef(scopeKey);
  if (scopeRef.current !== scopeKey) {
    scopeRef.current = scopeKey;
    runRef.current += 1;
  }
  useEffect(() => () => {
    runRef.current += 1;
  }, []);
  const isCurrent = fetchedScope === scopeKey;
  const activeOptions = isCurrent ? options : [];
  const activeTruncated = isCurrent ? truncated : null;
  const activeFetchErr = isCurrent ? fetchErr : "";
  const activeQuery = isCurrent ? query : "";
  const activeFetching = isCurrent && fetching;

  const where = endpointHost(baseUrl) || protocolLabelOf([], provider) || provider;
  const toggle = (model: string, on: boolean) => {
    const next = on
      ? [...selected, model]
      : selected.filter((item) => item !== model);
    onSelectedChange(next);
  };
  const needle = activeQuery.trim().toLowerCase();
  const visible = needle
    ? activeOptions.filter((model) => model.toLowerCase().includes(needle))
    : activeOptions;
  const allOn = activeOptions.length > 0 && activeOptions.every((model) => selected.includes(model));
  const truncationLine = () => {
    if (!activeTruncated?.truncated) return null;
    const reason =
      activeTruncated.reason === "page_budget"
        ? copy("truncPage")
        : activeTruncated.reason === "model_budget"
          ? copy("truncModels")
          : copy("truncPagination");
    return (
      <div class="ds prof-warn" data-discovery-truncated="true">
        {copy("truncatedFlag", reason)}
      </div>
    );
  };
  return (
    <div style={{ marginTop: "6px" }}>
      <div class="form-actions">
        <button
          type="button"
          class="solid-btn prof-fetch-btn"
          disabled={activeFetching}
          onClick={async () => {
            const run = ++runRef.current;
            const requestScope = scopeKey;
            setFetchedScope(requestScope);
            setFetching(true);
            setOptions([]);
            setTruncated(null);
            setFetchErr("");
            setQuery("");
            if (mode === "batch") onSelectedChange([]);
            try {
              // With no key typed, a synced profile of this endpoint charges
              // the read to its stored credential instead.
              const body: Record<string, unknown> = {
                provider,
                base_url: baseUrl.trim(),
                api_key: apiKey.trim(),
              };
              if (!apiKey.trim() && profileId) body.profile_id = profileId;
              const res = await api("/model-profiles/discover", {
                method: "POST",
                body: JSON.stringify(body),
              });
              if (run !== runRef.current) return;
              const found = readDiscovery(res);
              setOptions(found.models);
              setTruncated(found.truncated ? found : null);
              if (found.models.length) {
                // The primary flow: the endpoint answered with its real list,
                // so the models start checked and saving is one click. Clearing
                // is the select-all checkbox; individual picks uncheck one.
                if (mode === "batch") onSelectedChange(found.models);
                else if (!value.trim()) onPick(found.models[0] || "");
              } else {
                if (mode === "batch") onSelectedChange([]);
                setFetchErr(copy("fetchedEmpty"));
              }
            } catch (e) {
              if (run !== runRef.current) return;
              // Name the endpoint the failure belongs to: a third-party
              // OpenAI-compatible relay must not read as "OpenAI" saying no.
              setOptions([]);
              setTruncated(null);
              if (mode === "batch") onSelectedChange([]);
              setFetchErr(copy("fetchFailed", where, apiErrorText(e)));
            } finally {
              if (run === runRef.current) setFetching(false);
            }
          }}
        >
          {activeFetching ? copy("fetching") : copy("fetchBtn")}
        </button>
      </div>
      {truncationLine()}
      {mode === "batch" && activeOptions.length ? (
        <div
          class="endpoint-model-picker"
          data-endpoint-models="true"
          style={{
            border: "1px solid var(--osd-rule, #ccc)",
            borderRadius: "6px",
            padding: "8px",
            marginTop: "6px",
            maxHeight: "220px",
            overflowY: "auto",
          }}
        >
          <label class="osd-check">
            <input
              type="checkbox"
              checked={allOn}
              onChange={(e) =>
                onSelectedChange((e.target as HTMLInputElement).checked ? [...activeOptions] : [])
              }
            />
            <span>{copy("selectAll")}</span>
            <span class="ds">
              {copy("selectedCount", selected.filter((m) => activeOptions.includes(m)).length, activeOptions.length)}
            </span>
          </label>
          <input
            class="cust-input"
            type="search"
            data-endpoint-model-search="true"
            placeholder={copy("searchPlaceholder")}
            autocomplete="off"
            value={activeQuery}
            onInput={(e) => setQuery((e.target as HTMLInputElement).value)}
            style={{ marginTop: "6px" }}
          />
          {/* The filtered scope is its own named action, so "select all" keeps
              meaning the whole list while a filter is active. */}
          {needle ? (
            <div class="form-actions" style={{ marginTop: "4px" }}>
              <button
                type="button"
                class="outline-btn small"
                disabled={!visible.length}
                onClick={() =>
                  onSelectedChange([...new Set([...selected, ...visible])])
                }
              >
                {copy("selectVisible", visible.length)}
              </button>
            </div>
          ) : null}
          {visible.length ? (
            visible.map((m) => (
              <label class="osd-check" key={m}>
                <input
                  type="checkbox"
                  checked={selected.includes(m)}
                  onChange={(e) => toggle(m, (e.target as HTMLInputElement).checked)}
                />
                <span>{m}</span>
              </label>
            ))
          ) : (
            <div class="ds" data-endpoint-models-empty="true">
              {copy("noMatch")}
            </div>
          )}
          <div class="ds" style={{ marginTop: "4px" }}>
            {copy("batchHint")}
          </div>
        </div>
      ) : null}
      {mode === "single" && activeOptions.length ? (
        <select
          class="cust-input"
          style={{ marginTop: "6px" }}
          value={value}
          onChange={(e) => onPick((e.target as HTMLSelectElement).value)}
        >
          {activeOptions.map((m) => (
            <option value={m} key={m}>
              {m}
            </option>
          ))}
        </select>
      ) : null}
      {activeFetchErr ? <div class="ds prof-warn">{activeFetchErr}</div> : null}
    </div>
  );
}

export function OpenCodeSubscriptionCard({ profiles }: { profiles: Profile[] }) {
  const [plan, setPlan] = useState<"go" | "zen">("go");
  const [apiKey, setApiKey] = useState("");
  const [includeFree, setIncludeFree] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const planCount = profiles.filter((p) => !p.deleted_at && opencodePlanOf(p.base_url) === plan).length;
  const planLabel = plan === "go" ? "OpenCode Go" : "OpenCode Zen";

  const runSync = async () => {
    const key = apiKey.trim();
    if (!key && planCount === 0) {
      hint(copy("opencodeKeyRequired"), true);
      return;
    }
    setSyncing(true);
    try {
      const body: Record<string, unknown> = { plan, include_free: includeFree };
      if (key) body.api_key = key;
      const res = await api("/osd/models/opencode/sync", {
        method: "POST",
        body: JSON.stringify(body),
      });
      const created = Math.max(0, Math.floor(Number(res.created_count) || 0));
      const updated = Math.max(0, Math.floor(Number(res.updated_count) || 0));
      const skipped = Math.max(0, Math.floor(Number(res.skipped_count) || 0));
      hint(copy("opencodeSynced", planLabel, created, updated, skipped));
      setApiKey("");
      await loadModels();
      await refreshKeyBanner();
      refreshCustTab("models");
    } catch (e) {
      hint(apiErrorText(e), true);
    } finally {
      setSyncing(false);
    }
  };

  return (
    <details id="osd-opencode-sync" class="osd-section" data-opencode-sync="true">
      <summary style={{ cursor: "pointer", fontWeight: 600 }}>
        {copy("opencodeTitle")}
        {planCount > 0 ? ` · ${copy("groupModels", planCount)}` : ""}
      </summary>
      <div class="skill-form" style={{ marginTop: "8px" }}>
        <p class="cust-sub" style={{ marginTop: 0 }}>{copy("opencodeSub")}</p>
        <label class="skill-lbl">{copy("opencodePlanLabel")}</label>
        <select
          class="cust-input"
          value={plan}
          disabled={syncing}
          onChange={(e) => setPlan(((e.target as HTMLSelectElement).value === "zen" ? "zen" : "go"))}
        >
          <option value="go">{copy("opencodePlanGo")}</option>
          <option value="zen">{copy("opencodePlanZen")}</option>
        </select>
        <label class="skill-lbl">{copy("keyLabel")}</label>
        <input
          class="cust-input"
          type="password"
          autocomplete="new-password"
          placeholder={planCount > 0 ? copy("opencodeKeyReusePh") : copy("opencodeKeyPh")}
          value={apiKey}
          disabled={syncing}
          onInput={(e) => setApiKey((e.target as HTMLInputElement).value)}
        />
        <label class="osd-check" style={{ marginTop: "4px" }}>
          <input
            type="checkbox"
            checked={includeFree}
            disabled={syncing}
            onChange={(e) => setIncludeFree((e.target as HTMLInputElement).checked)}
          />
          <span>{copy("opencodeIncludeFree")}</span>
        </label>
        <div class="form-actions">
          <button
            type="button"
            class="solid-btn"
            data-opencode-sync-btn="true"
            disabled={syncing}
            onClick={() => void runSync()}
          >
            {syncing ? copy("opencodeSyncing", planLabel) : copy("opencodeSyncBtn", planLabel)}
          </button>
        </div>
      </div>
    </details>
  );
}

/**
 * One actual provider + endpoint's saved profiles, as a bordered card. The
 * collapsed summary bar carries the group's name, its host when the name does
 * not already say it, a model-count pill, and an accent dot while one of the
 * profiles is active; the full endpoint address stays inside (`data-group-meta`).
 * A third party the batch form never named is titled by the name all its rows
 * share when they agree on one (a hand-added "Command Code" profile keeps its
 * own name, with the host beside it), never by a borrowed brand. The rows stay
 * mounted while collapsed, so a half-read probe result or an in-progress edit
 * inside survives toggling the group.
 */
export function ProfileGroup({
  group,
  activeId,
  protocols,
  onEdit,
  onSync,
  onDeleted,
  onGroupDeleted,
}: {
  group: ReturnType<typeof groupProfiles>[number];
  activeId: string;
  protocols: ProtocolOption[];
  onEdit: (p: Profile) => void;
  onSync?: (group: ReturnType<typeof groupProfiles>[number]) => void;
  onDeleted?: (p: Profile) => void;
  onGroupDeleted?: (ids: string[]) => void;
}) {
  const [filter, setFilter] = useState("");
  const [refreshingPlan, setRefreshingPlan] = useState(false);
  const [syncingOpenCode, setSyncingOpenCode] = useState(false);
  const [confirmDeleteGroup, setConfirmDeleteGroup] = useState(false);
  const [deletingGroup, setDeletingGroup] = useState(false);
  const listRef = useRef<HTMLDivElement>(null);
  const flipSnap = useRef<Map<string, DOMRect> | null>(null);
  useEffect(() => {
    if (flipSnap.current && listRef.current) {
      playFlipRects(listRef.current, flipSnap.current, 260);
      flipSnap.current = null;
    }
  }, [filter]);
  const active = group.profiles.some((p) => p.id === activeId);
  const names = group.profiles.map((p) => asString(p.name).trim()).filter(Boolean);
  const sharedName =
    names.length === group.profiles.length && names.length > 0 && names.every((n) => n === names[0])
      ? names[0]!
      : "";
  const isPlan = group.provider === "chatgpt_plan";
  const isOpenCode = group.opencodePlan === "go" || group.opencodePlan === "zen";
  const title = isPlan ? copy("planGroup") : group.labelSource === "host" && sharedName ? sharedName : group.label;
  const hostTag = !isPlan && group.host && title !== group.host ? group.host : "";
  // The sync button only makes sense for a real endpoint with a stored
  // credential of its own (a plan profile has neither).
  const canSync = !!onSync && !!group.endpoint && !isPlan && !isOpenCode;
  const canDeleteGroup = !isPlan && group.profiles.some((p) => !p.managed_by_plan);
  const showFilter = group.profiles.length > 12;
  const needle = showFilter ? filter.trim().toLowerCase() : "";
  const visibleProfiles = needle
    ? group.profiles.filter((p) => {
        const hay = [asString(p.name), asString(p.model), asString(p.id)].join(" ").toLowerCase();
        return needle.split(/\s+/).filter(Boolean).every((part) => hay.includes(part));
      })
    : group.profiles;
  return (
    <details class="prof-group" data-profile-group={group.key}>
      <summary class="prof-group-summary">
        <span class="prof-group-title">
          <span class="nm">{title}</span>
          {hostTag ? <span class="prof-group-host">{hostTag}</span> : null}
        </span>
        <span class="prof-group-bits">
          {active ? <span class="prof-group-dot" data-active="true" aria-hidden="true" /> : null}
          <span class="prof-group-count">{copy("groupModels", group.profiles.length)}</span>
        </span>
      </summary>
      <div class="prof-group-body" ref={listRef}>
        <div class="prof-group-toolbar">
          <div class="ds prof-group-meta" data-group-meta="true">
            {group.endpoint ? group.endpoint : copy("groupDefaultEndpoint")}
            {active ? (
              <>
                {" "}
                <Pill>{t("cust.models.activePill")}</Pill>
              </>
            ) : null}
          </div>
          <div class="prof-group-actions">
            {isOpenCode ? (
              <button
                type="button"
                class="outline-btn small"
                disabled={syncingOpenCode || deletingGroup}
                onClick={async () => {
                  setSyncingOpenCode(true);
                  try {
                    const res = await api("/osd/models/opencode/sync", {
                      method: "POST",
                      body: JSON.stringify({ plan: group.opencodePlan }),
                    });
                    const created = Math.max(0, Math.floor(Number(res.created_count) || 0));
                    const updated = Math.max(0, Math.floor(Number(res.updated_count) || 0));
                    const skipped = Math.max(0, Math.floor(Number(res.skipped_count) || 0));
                    hint(copy("opencodeSynced", title, created, updated, skipped));
                    await loadModels();
                    await refreshKeyBanner();
                    refreshCustTab("models");
                  } catch (e) {
                    hint(apiErrorText(e), true);
                  } finally {
                    setSyncingOpenCode(false);
                  }
                }}
              >
                {syncingOpenCode ? copy("opencodeSyncing", title) : copy("syncOpencodeGroupBtn")}
              </button>
            ) : null}
            {canSync ? (
              <button
                type="button"
                class="outline-btn small"
                disabled={deletingGroup}
                onClick={() => onSync?.(group)}
              >
                {copy("syncGroupBtn")}
              </button>
            ) : null}
            {isPlan ? (
              <button
                type="button"
                class="outline-btn small"
                disabled={refreshingPlan}
                onClick={async () => {
                  setRefreshingPlan(true);
                  try {
                    await api("/osd/models/chatgpt-plan");
                    await loadModels();
                    refreshCustTab("models");
                    hint(copy("planRefreshed"));
                  } catch (e) {
                    hint(apiErrorText(e), true);
                  } finally {
                    setRefreshingPlan(false);
                  }
                }}
              >
                {copy("refreshPlanBtn")}
              </button>
            ) : null}
            {canDeleteGroup && !confirmDeleteGroup ? (
              <button
                type="button"
                class="outline-btn small"
                data-delete-group-trigger="true"
                disabled={deletingGroup}
                onClick={() => setConfirmDeleteGroup(true)}
              >
                {copy("deleteGroupBtn")}
              </button>
            ) : null}
          </div>
        </div>
        {confirmDeleteGroup ? (
          <div class="prof-group-confirm" data-delete-group-confirm-bar="true">
            <span>{copy("deleteGroupQuestion", title, group.profiles.length)}</span>
            <span class="prof-group-actions">
              <button
                type="button"
                class="outline-btn small danger"
                data-delete-group-confirm="true"
                disabled={deletingGroup}
                onClick={async () => {
                  const ids = group.profiles
                    .filter((p) => !p.managed_by_plan)
                    .map((p) => asString(p.id))
                    .filter(Boolean);
                  if (!ids.length) {
                    setConfirmDeleteGroup(false);
                    return;
                  }
                  setDeletingGroup(true);
                  try {
                    const res = await api("/osd/models/profiles/batch-delete", {
                      method: "POST",
                      body: JSON.stringify({ profile_ids: ids }),
                    });
                    const count = Math.max(0, Math.floor(Number(res.deleted_count) || ids.length));
                    hint(copy("groupDeleted", count, title));
                    if (active || res.cleared_active) await refreshKeyBanner();
                    await loadModels();
                    onGroupDeleted?.(ids);
                    setConfirmDeleteGroup(false);
                    refreshCustTab("models");
                  } catch (e) {
                    hint(t("toast.deleteFailed", apiErrorText(e)), true);
                  } finally {
                    setDeletingGroup(false);
                  }
                }}
              >
                {deletingGroup ? copy("deletingGroup") : t("common.delete")}
              </button>
              <button
                type="button"
                class="outline-btn small"
                disabled={deletingGroup}
                onClick={() => setConfirmDeleteGroup(false)}
              >
                {t("common.cancel")}
              </button>
            </span>
          </div>
        ) : null}
        {showFilter ? (
          <input
            type="search"
            class="cust-input prof-group-filter"
            value={filter}
            placeholder={copy("groupFilterPh")}
            aria-label={copy("groupFilterPh")}
            onInput={(e) => {
              flipSnap.current = captureFlipRects(listRef.current);
              setFilter((e.currentTarget as HTMLInputElement).value);
            }}
          />
        ) : null}
        {visibleProfiles.length > 0 ? (
          visibleProfiles.map((p) => (
            <ProfileRow
              key={asString(p.id)}
              p={p as Profile}
              activeId={activeId}
              protocols={protocols}
              showEndpoint={false}
              onEdit={() => onEdit(p as Profile)}
              onDeleted={onDeleted ? () => onDeleted(p as Profile) : undefined}
            />
          ))
        ) : (
          <div class="ds prof-group-empty">{copy("groupFilterEmpty")}</div>
        )}
      </div>
    </details>
  );
}

/**
 * The configuration turns run on when no saved profile is active. A plain
 * render helper rather than a component: it holds no state of its own.
 */
function liveModelRow(live: LiveModel, protocols: ProtocolOption[]) {
  const bits: string[] = [];
  if (live.provider) bits.push(protocolLabelOf(protocols, live.provider));
  bits.push(live.model);
  bits.push(
    live.hasKey
      ? t("cust.models.hasKey")
      : loopbackModelBase(live.baseUrl)
        ? t("cust.models.local.keyless")
        : t("cust.models.noKey"),
  );
  return (
    <div class="cust-row prof-row" data-live-model="true">
      <div class="info">
        <div class="nm">
          <span>{live.model}</span> <Pill>{t("cust.models.activePill")}</Pill>
        </div>
        <div class="ds">
          {bits.join(" · ") + (live.baseUrl ? "  ·  " + live.baseUrl : "")}
        </div>
        <div class="ds">{copy("liveSource")}</div>
      </div>
    </div>
  );
}

export function LocalEndpointRow({
  endpoint,
  profiles,
}: {
  endpoint: {
    label: string;
    provider: "chatgpt" | "ollama";
    base_url: string;
    models: string[];
    default_model: string;
  };
  profiles: Profile[];
}) {
  const [model, setModel] = useState(endpoint.default_model);
  const [adding, setAdding] = useState(false);
  const configured = profiles.some(
    (profile) =>
      loopbackModelBase(profile.base_url) === endpoint.base_url && profile.model === model,
  );
  return (
    <div class="cust-row local-model-row">
      <div class="info">
        <div class="nm">{endpoint.label}</div>
        <div class="ds">
          {endpoint.base_url + " · " + t("cust.models.local.models", endpoint.models.length)}
        </div>
      </div>
      <select
        class="cust-input local-model-select"
        value={model}
        onChange={(e) => setModel((e.target as HTMLSelectElement).value)}
      >
        {!endpoint.models.length ? (
          <option value="">{t("models.none")}</option>
        ) : (
          endpoint.models.map((m) => (
            <option value={m} key={m}>
              {m}
            </option>
          ))
        )}
      </select>
      <button
        type="button"
        class="outline-btn small"
        disabled={configured || !model || adding}
        onClick={async () => {
          const next = publicText(model, 512);
          if (!next || configured || adding) return;
          setAdding(true);
          try {
            await api("/model-profiles", {
              method: "POST",
              body: JSON.stringify({
                name: endpoint.label + " · " + next,
                provider: endpoint.provider,
                base_url: endpoint.base_url,
                model: next,
              }),
            });
            hint(t("cust.models.local.added", next));
            await loadModels();
            refreshCustTab("models");
          } catch (error) {
            hint(t("artifact.save.err", publicText((error as Error).message, 240)), true);
          } finally {
            setAdding(false);
          }
        }}
      >
        {configured ? t("cust.models.local.configured") : t("cust.models.local.add")}
      </button>
    </div>
  );
}

export function ProfileRow({
  p,
  activeId,
  protocols,
  showEndpoint = true,
  onEdit,
  onDeleted,
}: {
  p: Profile;
  activeId: string;
  protocols: ProtocolOption[];
  /** False inside a provider card, whose header already names the endpoint. */
  showEndpoint?: boolean;
  onEdit: () => void;
  onDeleted?: () => void;
}) {
  const isActive = p.id === activeId;
  const rd = (p.readiness && typeof p.readiness === "object"
    ? p.readiness
    : {}) as Record<string, unknown>;
  const [probe, setProbe] = useState<string | null>(null);
  const [probeClass, setProbeClass] = useState("ds prof-probe");
  const [probeReason, setProbeReason] = useState("");
  const [receipt, setReceipt] = useState<CapabilityReceipt | null>(
    readCapabilityReceipt(p.capability_receipt),
  );
  // What the next request will use, with its provenance. Absent on an old
  // service; the badges then keep their previous (observation-only) display.
  const [effective, setEffective] = useState<EffectiveCapabilities | null>(
    readEffectiveCapabilities(p),
  );
  const [testing, setTesting] = useState(false);
  const bits: string[] = [];
  if (p.provider) bits.push(protocolLabelOf(protocols, p.provider));
  if (p.model) bits.push(asString(p.model));
  bits.push(profileKeyLabel(p));
  return (
    <div class="cust-row prof-row" data-flip-id={asString(p.id) || undefined}>
      <div class="info">
        <div class="nm" title={asString(p.base_url)}>
          <span>{asString(p.name || p.id)}</span>
          {isActive ? (
            <>
              {" "}
              <Pill>{t("cust.models.activePill")}</Pill>
            </>
          ) : null}
        </div>
        <div class="ds">
          {bits.join(" · ")}
          {showEndpoint && p.base_url ? "  ·  " + asString(p.base_url) : ""}
        </div>
        {rd.state && rd.state !== "ready" ? (
          <div class="ds prof-warn">{publicText(rd.detail || rd.state, 200)}</div>
        ) : null}
        <CapabilityBadges
          receipt={receipt}
          unknownReason={probeReason}
          effective={effective}
        />
        {probe != null ? <div class={probeClass}>{probe}</div> : null}
      </div>
      <div class="prof-row-actions">
        {!isActive ? (
          <button
            type="button"
            class="outline-btn small"
            onClick={async () => {
              try {
                await api(`/model-profiles/${p.id}/activate`, { method: "POST" });
                hint(t("toast.models.switched", asString(p.name || p.id)));
                defaultModel.value = p.model || defaultModel.value;
                await loadModels();
                await refreshKeyBanner();
                refreshCustTab("models");
              } catch (e) {
                hint(t("toast.switchFailed", apiErrorText(e)), true);
              }
            }}
          >
            {t("cust.models.setActive")}
          </button>
        ) : null}
        <button
          type="button"
          class="outline-btn small"
          disabled={testing}
          onClick={async () => {
            setTesting(true);
            setProbe(t("cust.models.testing"));
            setProbeClass("ds prof-probe");
            try {
              const r = await api(`/model-profiles/${encodeURIComponent(asString(p.id))}/probe`, {
                method: "POST",
              });
              const detail = publicText(r.detail, 240);
              setProbeClass("ds prof-probe " + (r.reachable ? "ok" : "bad"));
              // A zh reader does not need the backend's English boilerplate
              // for a plain "it answered" restated verbatim; anything more
              // specific (or an English reader) sees it as sent.
              const redundant =
                LANG === "zh" &&
                detail.trim().toLowerCase() === "the endpoint answered a minimal request";
              const shown = redundant ? "" : detail;
              setProbe(
                (r.reachable ? t("cust.models.reachable") : t("cust.models.unreachable")) +
                  (shown ? " — " + shown : ""),
              );
              setProbeReason(r.reachable ? "" : detail);
              const next = readCapabilityReceipt(r.capability_receipt);
              if (next) setReceipt(next);
              // The probe answers with the post-persist projection: the next
              // request must be explained by this answer, not by a previous one.
              const nextEffective = readEffectiveCapabilities(r);
              if (nextEffective) setEffective(nextEffective);
            } catch (e) {
              setProbeClass("ds prof-probe bad");
              const text = apiErrorText(e);
              setProbe(text);
              setProbeReason(text);
            } finally {
              setTesting(false);
            }
          }}
        >
          {t("cust.models.test")}
        </button>
        {p.provider !== "chatgpt_plan" && !p.managed_by_plan ? (
          <button type="button" class="outline-btn small" onClick={onEdit}>
            {t("common.edit")}
          </button>
        ) : null}
        {!p.managed_by_plan ? (
          <TwoStepDelete
            icon="trash-2"
            size={14}
            title={t("common.delete")}
            question={t("model.delete.confirm", asString(p.name || p.id))}
            confirmLabel={t("common.delete")}
            cancelLabel={t("common.cancel")}
            onConfirm={async () => {
              try {
                await api(`/model-profiles/${p.id}`, { method: "DELETE" });
                hint(t("toast.deleted"));
                if (isActive) await refreshKeyBanner();
                // A deleted profile left in `#model-select` could still be chosen.
                await loadModels();
                onDeleted?.();
                refreshCustTab("models");
              } catch (e) {
                hint(t("toast.deleteFailed", apiErrorText(e)), true);
              }
            }}
          />
        ) : null}
      </div>
    </div>
  );
}
