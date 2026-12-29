import { useEffect, useRef, useState } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";
import type { Lang } from "../../i18n/runtime";
import { downloadText, Section } from "./ui";

export interface LabMcpTemplate {
  id: string;
  title_zh?: string;
  title_en?: string;
  description_zh?: string;
  description_en?: string;
  category?: string;
  transport?: string;
  command?: string;
  args?: string[];
  requires_api_key?: boolean;
  optional_env_keys?: string[];
  recommended_for?: string[];
}

export interface LabMcpTemplatesResponse {
  ok?: boolean;
  templates?: LabMcpTemplate[];
  categories?: string[];
}

export interface LabMcpExportRequest {
  template_ids: string[];
  env_values?: Record<string, Record<string, string>>;
  redact_secrets: boolean;
}

export interface LabMcpExportResponse {
  ok?: boolean;
  config?: { mcpServers?: Record<string, unknown> };
}

export interface LabMcpTemplatesCardProps {
  loadTemplates?: (signal?: AbortSignal) => Promise<LabMcpTemplatesResponse>;
  exportConfig?: (payload: LabMcpExportRequest) => Promise<LabMcpExportResponse>;
  lang?: Lang;
}

interface Copy {
  title: string;
  subtitle: string;
  loading: string;
  empty: string;
  retry: string;
  loadFailed: string;
  exportFailed: string;
  noSelection: string;
  redactLabel: string;
  redactHint: string;
  previewButton: string;
  copyButton: string;
  downloadButton: string;
  working: string;
  copied: string;
  downloaded: string;
  copyFailed: string;
  previewLabel: string;
  optionalKeys: (keys: string[]) => string;
  categoryLabels: Record<string, string>;
}

const ZH: Copy = {
  title: "实验室 MCP 模板",
  subtitle: "为实验室成员精选的生物医学 MCP 服务模板；勾选后导出标准 .mcp.json，默认隐藏密钥。",
  loading: "正在加载模板…",
  empty: "暂无可用模板。",
  retry: "重试",
  loadFailed: "加载模板失败，请稍后重试。",
  exportFailed: "生成配置失败，请稍后重试。",
  noSelection: "请至少选择一个模板。",
  redactLabel: "导出前隐藏密钥值（推荐）",
  redactHint: "开启后，已填写的可选 API 密钥会替换为空字符串，便于在实验室共享。",
  previewButton: "预览 JSON",
  copyButton: "复制 JSON",
  downloadButton: "下载 .mcp.json",
  working: "正在生成…",
  copied: "已复制 JSON 到剪贴板。",
  downloaded: "已下载 .mcp.json。",
  copyFailed: "复制失败，请手动选择文本复制。",
  previewLabel: "导出配置预览",
  optionalKeys: (keys) => `可选环境变量：${keys.join("、")}`,
  categoryLabels: {
    literature: "文献",
    biomedical: "生物医学",
    utilities: "实用工具",
  },
};

const EN: Copy = {
  title: "Lab MCP Templates",
  subtitle:
    "Curated biomedical MCP server templates for lab members; select templates and export a standard .mcp.json with secrets hidden by default.",
  loading: "Loading templates…",
  empty: "No templates available.",
  retry: "Retry",
  loadFailed: "Could not load templates. Please try again.",
  exportFailed: "Could not generate the config. Please try again.",
  noSelection: "Select at least one template.",
  redactLabel: "Hide secret values before export (recommended)",
  redactHint:
    "When enabled, any optional API keys are replaced with empty strings so the config can be shared safely.",
  previewButton: "Preview JSON",
  copyButton: "Copy JSON",
  downloadButton: "Download .mcp.json",
  working: "Generating…",
  copied: "Copied JSON to clipboard.",
  downloaded: "Downloaded .mcp.json.",
  copyFailed: "Copy failed. Select the JSON and copy it manually.",
  previewLabel: "Exported config preview",
  optionalKeys: (keys) => `Optional environment variables: ${keys.join(", ")}`,
  categoryLabels: {
    literature: "Literature",
    biomedical: "Biomedical",
    utilities: "Utilities",
  },
};

function activeLang(lang?: Lang): Lang {
  void languageRevision.value;
  return lang ?? (LANG === "en" ? "en" : "zh");
}

function errorText(error: unknown, fallback: string): string {
  if (error instanceof Error && error.message.trim()) return error.message.trim();
  if (typeof error === "string" && error.trim()) return error.trim();
  return fallback;
}

async function defaultLoadTemplates(
  signal?: AbortSignal,
): Promise<LabMcpTemplatesResponse> {
  const response = await fetch("/api/v1/osd/mcp/lab-templates", {
    credentials: "same-origin",
    signal,
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return (await response.json()) as LabMcpTemplatesResponse;
}

async function defaultExportConfig(
  payload: LabMcpExportRequest,
): Promise<LabMcpExportResponse> {
  const response = await fetch("/api/v1/osd/mcp/lab-templates/export", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return (await response.json()) as LabMcpExportResponse;
}

export function LabMcpTemplatesCard({
  loadTemplates = defaultLoadTemplates,
  exportConfig = defaultExportConfig,
  lang,
}: LabMcpTemplatesCardProps = {}) {
  const resolvedLang = activeLang(lang);
  const copy = resolvedLang === "en" ? EN : ZH;
  const aliveRef = useRef(true);

  const [templates, setTemplates] = useState<LabMcpTemplate[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [reloadKey, setReloadKey] = useState(0);
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const [redactSecrets, setRedactSecrets] = useState(true);
  const [busyAction, setBusyAction] = useState<
    "preview" | "copy" | "download" | null
  >(null);
  const [exportError, setExportError] = useState("");
  const [status, setStatus] = useState("");
  const [preview, setPreview] = useState("");

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setLoading(true);
    setLoadError("");
    Promise.resolve()
      .then(() => loadTemplates(controller.signal))
      .then(
        (payload) => {
          if (!active) return;
          const rows = Array.isArray(payload?.templates) ? payload.templates : [];
          setTemplates(rows);
          setLoading(false);
        },
        (error: unknown) => {
          if (!active) return;
          setLoadError(errorText(error, copy.loadFailed));
          setLoading(false);
        },
      );
    return () => {
      active = false;
      controller.abort();
    };
  }, [loadTemplates, reloadKey]);

  const selectedIds = templates
    .filter((template) => selected[template.id])
    .map((template) => template.id);

  function toggleTemplate(id: string, checked: boolean) {
    setSelected((prev) => ({ ...prev, [id]: checked }));
    setPreview("");
    setStatus("");
    setExportError("");
  }

  function toggleRedact(checked: boolean) {
    setRedactSecrets(checked);
    setPreview("");
    setStatus("");
    setExportError("");
  }

  async function runExport(action: "preview" | "copy" | "download") {
    if (busyAction) return;
    setExportError("");
    setStatus("");
    if (selectedIds.length === 0) {
      setExportError(copy.noSelection);
      return;
    }
    setBusyAction(action);
    try {
      const result = await exportConfig({
        template_ids: selectedIds,
        env_values: {},
        redact_secrets: redactSecrets,
      });
      const config = result?.config;
      if (!config || typeof config !== "object") {
        throw new Error(copy.exportFailed);
      }
      if (!aliveRef.current) return;
      const text = JSON.stringify(config, null, 2);
      setPreview(text);
      if (action === "copy") {
        try {
          if (
            typeof navigator !== "undefined" &&
            navigator.clipboard &&
            typeof navigator.clipboard.writeText === "function"
          ) {
            await navigator.clipboard.writeText(text);
          } else {
            throw new Error(copy.copyFailed);
          }
          if (aliveRef.current) setStatus(copy.copied);
        } catch (error) {
          if (aliveRef.current) {
            setExportError(errorText(error, copy.copyFailed));
          }
        }
      } else if (action === "download") {
        downloadText(".mcp.json", text, "application/json");
        setStatus(copy.downloaded);
      }
    } catch (error) {
      if (aliveRef.current) {
        setExportError(errorText(error, copy.exportFailed));
      }
    } finally {
      if (aliveRef.current) setBusyAction(null);
    }
  }

  return (
    <Section id="osd-mcp-lab-templates" title={copy.title}>
      <p class="osd-muted">{copy.subtitle}</p>
      {loading && (
        <p class="osd-muted" role="status">
          {copy.loading}
        </p>
      )}
      {loadError && (
        <p class="osd-warning" role="alert">
          {loadError}{" "}
          <button
            type="button"
            class="outline-btn small"
            onClick={() => setReloadKey((value) => value + 1)}
          >
            {copy.retry}
          </button>
        </p>
      )}
      {!loading && !loadError && templates.length === 0 && (
        <p class="osd-muted">{copy.empty}</p>
      )}
      {!loading && !loadError && templates.length > 0 && (
        <>
          <ul class="osd-list">
            {templates.map((template) => {
              const title =
                (resolvedLang === "en"
                  ? template.title_en || template.title_zh
                  : template.title_zh || template.title_en) || template.id;
              const description =
                (resolvedLang === "en"
                  ? template.description_en || template.description_zh
                  : template.description_zh || template.description_en) || "";
              const category = template.category ?? "";
              const categoryLabel =
                copy.categoryLabels[category] ?? category;
              const keys = Array.isArray(template.optional_env_keys)
                ? template.optional_env_keys
                : [];
              return (
                <li key={template.id}>
                  <label class="osd-check">
                    <input
                      type="checkbox"
                      data-template-id={template.id}
                      aria-label={title}
                      checked={Boolean(selected[template.id])}
                      onChange={(event) =>
                        toggleTemplate(
                          template.id,
                          event.currentTarget.checked,
                        )
                      }
                    />
                    <span>
                      <strong>{title}</strong>{" "}
                      {categoryLabel && (
                        <span class="osd-badge">{categoryLabel}</span>
                      )}
                      {description && (
                        <span class="osd-field-hint">{description}</span>
                      )}
                      {keys.length > 0 && (
                        <span class="osd-field-hint">
                          {copy.optionalKeys(keys)}
                        </span>
                      )}
                    </span>
                  </label>
                </li>
              );
            })}
          </ul>
          <label class="osd-check">
            <input
              type="checkbox"
              aria-label={copy.redactLabel}
              checked={redactSecrets}
              onChange={(event) => toggleRedact(event.currentTarget.checked)}
            />
            <span>
              {copy.redactLabel}
              <span class="osd-field-hint">{copy.redactHint}</span>
            </span>
          </label>
          <div class="osd-actions">
            <button
              type="button"
              class="outline-btn small"
              disabled={Boolean(busyAction)}
              onClick={() => void runExport("preview")}
            >
              {copy.previewButton}
            </button>
            <button
              type="button"
              class="outline-btn small"
              disabled={Boolean(busyAction)}
              onClick={() => void runExport("copy")}
            >
              {copy.copyButton}
            </button>
            <button
              type="button"
              class="osd-primary"
              disabled={Boolean(busyAction)}
              onClick={() => void runExport("download")}
            >
              {copy.downloadButton}
            </button>
          </div>
          {busyAction && (
            <p class="osd-muted" role="status">
              {copy.working}
            </p>
          )}
          {exportError && (
            <p class="osd-warning" role="alert">
              {exportError}
            </p>
          )}
          {status && (
            <p class="osd-muted" role="status">
              {status}
            </p>
          )}
          {preview && (
            <pre class="osd-data" aria-label={copy.previewLabel}>
              {preview}
            </pre>
          )}
        </>
      )}
    </Section>
  );
}
