import { useId, useState } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";
import type { Lang } from "../../i18n/runtime";
import { downloadText } from "./ui";

export interface WritingProfile {
  voice_rules?: string;
  default_tone?: string;
  default_surface?: string;
  dont_use_words?: string[];
  preferred_terms?: string[];
  [key: string]: unknown;
}

export interface LabProfileBundle {
  format: string;
  schema_version: number;
  name: string;
  description: string;
  domain_pack_id: string;
  writing_profile?: WritingProfile;
  enabled_skills?: string[];
  mcp_presets?: unknown;
  model_guidance?: unknown;
  custom_system_prompt?: string;
  stripped_fields?: string[];
}

export interface LabProfileImportSummary {
  name: string;
  description: string;
  domain_pack_id: string;
  enabled_skills_count: number;
  has_mcp_presets: boolean;
  has_writing_profile: boolean;
}

export interface LabProfileApplied {
  writing_profile: boolean;
  domain_pack: boolean;
  settings: string[];
}

export interface LabProfileSection {
  id:
    | "writing_profile"
    | "custom_system_prompt"
    | "enabled_skills"
    | "mcp_presets"
    | "model_guidance"
    | "domain_pack_id";
  /** "reference" is saved but nothing reads it; the user has to act on it. */
  status: "applied" | "reference" | "not_applied" | "not_included";
}

export interface LabProfileImportResult {
  ok: boolean;
  error?: string;
  summary: LabProfileImportSummary;
  profile: LabProfileBundle;
  stripped_fields: string[];
  applied: LabProfileApplied;
  sections?: LabProfileSection[];
}

export interface BundledWritingSkillStatus {
  name?: string;
  path?: string;
  skill_md?: boolean;
  cn_writing_check?: boolean;
  humanizer_check?: boolean;
  references?: boolean;
  skill_md_path?: string;
  cn_writing_check_path?: string;
  humanizer_check_path?: string;
  references_path?: string;
  complete?: boolean;
}

export interface WritingPresetStatus {
  ok?: boolean;
  bundled_skill?: BundledWritingSkillStatus;
  default_profile?: WritingProfile;
  current_profile?: WritingProfile;
  active?: boolean;
  seeded?: boolean;
  /** Direct bundled-skill fields when bundled_writing_skill_status() is passed. */
  name?: string;
  path?: string;
  skill_md?: boolean;
  cn_writing_check?: boolean;
  humanizer_check?: boolean;
  references?: boolean;
  complete?: boolean;
  skill_md_path?: string;
  cn_writing_check_path?: string;
  humanizer_check_path?: string;
  references_path?: string;
}

export interface LabProfileCardProps {
  onExport: () => LabProfileBundle | Promise<LabProfileBundle>;
  onImport: (
    payload: Record<string, unknown>,
    options: { applyWriting: boolean },
  ) => LabProfileImportResult | Promise<LabProfileImportResult>;
  writingPresetStatus?: WritingPresetStatus | null;
  /** The imported system prompt that agents are given now. */
  installedPrompt?: string;
  onRemovePrompt?: () => unknown | Promise<unknown>;
  onApplyWritingPreset: (force: boolean) => unknown | Promise<unknown>;
  lang?: Lang;
}

const ZH = {
  cardTitle: "实验室配置档案",
  securityBadgeTitle: "敏感信息自动清理",
  securityBadgeBody:
    "导出和导入时都会自动移除 API Key、Token、SSH/IP、密码等敏感字段与凭据内容，只保留非敏感的偏好设置。",
  exportTitle: "导出 .osd-profile",
  exportHint:
    "将当前写作规范、启用的技能、MCP 预设与模型指引打包为可分享的 JSON 文件。",
  exportButton: "导出 .osd-profile",
  exporting: "正在导出…",
  exportDone: (file: string) => `已导出 ${file}`,
  exportFailed: "导出失败，请稍后重试。",
  importTitle: "导入 .osd-profile",
  importHint:
    "选择本机文件或粘贴 JSON 内容。导入前会再次清理敏感字段，字段路径会列在结果中。",
  fileLabel: "选择 .osd-profile 或 JSON 文件",
  applyWritingLabel: "同时应用档案中的写作规范",
  pasteShow: "粘贴 JSON 内容",
  pasteHide: "收起 JSON 粘贴框",
  pasteLabel: "粘贴 .osd-profile JSON",
  pastePlaceholder:
    '{"format":"openscidesk-lab-profile","schema_version":1,"name":"Lab Research Profile"}',
  pasteImportButton: "导入粘贴内容",
  importing: "正在导入…",
  pasteEmpty: "请先粘贴 .osd-profile JSON 内容。",
  invalidJson: "内容不是有效的 JSON，请检查后重试。",
  invalidJsonObject: "配置档案必须是 JSON 对象。",
  fileReadFailed: "无法读取所选文件，请重试。",
  importFailed: "导入失败，请检查文件内容后重试。",
  importSummaryTitle: "导入结果",
  fieldName: "档案名称",
  fieldDescription: "说明",
  fieldDomainPack: "学科领域包",
  fieldSkills: "启用的技能数",
  fieldMcp: "MCP 预设",
  fieldModel: "模型指引",
  fieldPrompt: "系统提示词",
  fieldWriting: "写作规范",
  writingApplied: "已应用",
  writingPresentOnly: "已包含，未应用",
  writingAbsent: "未包含",
  whereSkills: "如需启用，请前往「设置 → 领域与技能」开启。",
  whereMcp: "如需使用，请前往「设置 → 数据与检索」添加。",
  whereModel: "如需遵循，请前往「设置 → 模型与账号」选择对应模型。",
  appliedCount: (count: number) => `已写入 ${count} 项设置`,
  strippedTitle:
    "以下敏感字段已自动移除（仅显示字段路径，不显示具体内容）：",
  promptTitle: "当前使用的系统提示词",
  promptNote: "来自导入的 .osd-profile，会加入每次对话。移除后，下一次对话起不再使用。",
  promptRemove: "移除系统提示词",
  promptRemoving: "正在移除…",
  promptRemoved: "系统提示词已移除。",
  promptRemoveFailed: "移除失败，请重试。",
  writingTitle: "内置学术写作规范",
  writingNote:
    "内置规范提供默认的学术写作与审校要求。规则随时可以在设置中或对话里自定义，不会锁定您的写法。",
  applyDefault: "应用默认写作规范",
  resetDefault: "重置为默认规范（覆盖自定义）",
  applying: "正在应用…",
  presetAppliedDone: "已应用默认写作规范。",
  presetResetDone: "已重置为默认写作规范。",
  presetFailed: "应用写作规范失败，请稍后重试。",
  bundledComplete: "已内置",
  bundledIncomplete: "内置不完整",
  bundledUnknown: "未检测",
  activeLabel: "已启用",
  inactiveLabel: "未启用",
  present: "已就绪",
  missing: "缺失",
  checkMd: "SKILL.md",
  checkWriting: "写作检查脚本",
  checkHumanizer: "表达检查脚本",
  checkReferences: "参考资料",
};

type Copy = typeof ZH;

const EN: Copy = {
  cardTitle: "Lab Profile",
  securityBadgeTitle: "Sensitive data stripped",
  securityBadgeBody:
    "API Key, Token, SSH/IP, and password fields are automatically removed on both export and import. Only non-sensitive preferences are kept.",
  exportTitle: "Export .osd-profile",
  exportHint:
    "Bundle the current writing rules, enabled skills, MCP presets, and model guidance into a shareable JSON file.",
  exportButton: "Export .osd-profile",
  exporting: "Exporting…",
  exportDone: (file: string) => `Exported ${file}`,
  exportFailed: "Export failed. Please try again.",
  importTitle: "Import .osd-profile",
  importHint:
    "Choose a local file or paste JSON. Sensitive fields are stripped again before import, and removed field paths are listed in the result.",
  fileLabel: "Choose a .osd-profile or JSON file",
  applyWritingLabel: "Also apply the writing rules in this profile",
  pasteShow: "Paste JSON",
  pasteHide: "Hide JSON paste box",
  pasteLabel: "Paste .osd-profile JSON",
  pastePlaceholder:
    '{"format":"openscidesk-lab-profile","schema_version":1,"name":"Lab Research Profile"}',
  pasteImportButton: "Import pasted JSON",
  importing: "Importing…",
  pasteEmpty: "Paste the .osd-profile JSON first.",
  invalidJson: "This is not valid JSON. Check the content and try again.",
  invalidJsonObject: "A lab profile must be a JSON object.",
  fileReadFailed: "Could not read the selected file. Please try again.",
  importFailed: "Import failed. Check the file content and try again.",
  importSummaryTitle: "Import result",
  fieldName: "Profile name",
  fieldDescription: "Description",
  fieldDomainPack: "Domain pack",
  fieldSkills: "Enabled skills",
  fieldMcp: "MCP presets",
  fieldModel: "Model guidance",
  fieldPrompt: "System prompt",
  fieldWriting: "Writing rules",
  writingApplied: "Applied",
  writingPresentOnly: "Included, not applied",
  writingAbsent: "Not included",
  whereSkills: "To use these, turn them on in Settings → Domain & Skills.",
  whereMcp: "To use these, add them in Settings → Data & Search.",
  whereModel: "To follow this, choose the model in Settings → Models.",
  appliedCount: (count: number) => `${count} settings saved`,
  strippedTitle:
    "These sensitive fields were removed automatically (field paths only; values are never shown):",
  promptTitle: "System prompt in use",
  promptNote:
    "It came with an imported .osd-profile and is part of every turn. After you remove it, new turns no longer use it.",
  promptRemove: "Remove system prompt",
  promptRemoving: "Removing…",
  promptRemoved: "System prompt removed.",
  promptRemoveFailed: "Could not remove the system prompt. Please try again.",
  writingTitle: "Built-in Academic Writing Specification",
  writingNote:
    "The built-in specification provides default academic writing and review guidance. You can always customize the rules later in Settings or in chat.",
  applyDefault: "Apply default writing rules",
  resetDefault: "Reset to default (overwrites custom rules)",
  applying: "Applying…",
  presetAppliedDone: "Default writing rules applied.",
  presetResetDone: "Writing rules reset to default.",
  presetFailed: "Could not apply the writing rules. Please try again.",
  bundledComplete: "Bundled",
  bundledIncomplete: "Incomplete bundle",
  bundledUnknown: "Not reported",
  activeLabel: "Active",
  inactiveLabel: "Not active",
  present: "Ready",
  missing: "Missing",
  checkMd: "SKILL.md",
  checkWriting: "Writing check script",
  checkHumanizer: "Humanizer check script",
  checkReferences: "References",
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

function exportFilename(name?: string): string {
  const base = String(name ?? "")
    .trim()
    .replace(/[^A-Za-z0-9_.-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 80);
  if (base.toLowerCase().endsWith(".osd-profile")) return base;
  return `${base || "lab-profile"}.osd-profile`;
}

async function readFileText(file: File): Promise<string> {
  if (typeof file.text === "function") return file.text();
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error ?? new Error("Unable to read file"));
    reader.readAsText(file);
  });
}

function skillStatusFrom(
  status?: WritingPresetStatus | null,
): BundledWritingSkillStatus | null {
  if (!status) return null;
  if (status.bundled_skill) return status.bundled_skill;
  const hasDirect =
    typeof status.complete === "boolean" ||
    typeof status.skill_md === "boolean" ||
    typeof status.cn_writing_check === "boolean" ||
    typeof status.humanizer_check === "boolean" ||
    typeof status.references === "boolean";
  return hasDirect ? status : null;
}

function bundledComplete(skill: BundledWritingSkillStatus | null): boolean | undefined {
  if (!skill) return undefined;
  if (typeof skill.complete === "boolean") return skill.complete;
  const flags = [
    skill.skill_md,
    skill.cn_writing_check,
    skill.humanizer_check,
    skill.references,
  ];
  if (flags.some((flag) => typeof flag === "boolean")) {
    return Boolean(skill.skill_md && skill.cn_writing_check && skill.humanizer_check && skill.references);
  }
  return undefined;
}

function writingProfileActive(
  status?: WritingPresetStatus | null,
): boolean | undefined {
  if (!status) return undefined;
  if (typeof status.active === "boolean") return status.active;
  if (typeof status.seeded === "boolean") return status.seeded;
  const profile = status.current_profile;
  if (!profile) return undefined;
  const hasVoiceRules =
    typeof profile.voice_rules === "string" && profile.voice_rules.trim().length > 0;
  const words = Array.isArray(profile.dont_use_words) ? profile.dont_use_words : [];
  const terms = Array.isArray(profile.preferred_terms) ? profile.preferred_terms : [];
  return hasVoiceRules || words.length > 0 || terms.length > 0;
}

function StrippedWarnings({ fields, title }: { fields: string[]; title: string }) {
  if (fields.length === 0) return null;
  return (
    <div class="osd-warning" role="alert">
      <p>{title}</p>
      <ul>
        {fields.map((path, index) => (
          <li key={`${path}-${index}`}>
            <code>{path}</code>
          </li>
        ))}
      </ul>
    </div>
  );
}

function ImportedSection({
  section,
  value,
  copy,
}: {
  section: LabProfileSection;
  value: unknown;
  copy: Copy;
}) {
  const label = {
    writing_profile: copy.fieldWriting,
    custom_system_prompt: copy.fieldPrompt,
    enabled_skills: copy.fieldSkills,
    mcp_presets: copy.fieldMcp,
    model_guidance: copy.fieldModel,
    domain_pack_id: copy.fieldDomainPack,
  }[section.id];
  const where = {
    enabled_skills: copy.whereSkills,
    mcp_presets: copy.whereMcp,
    model_guidance: copy.whereModel,
  }[section.id as string];
  const applied = section.status === "applied";
  const included = section.status !== "not_included";
  return (
    <div class="osd-kv-row">
      <dt>{label}</dt>
      <dd data-section={section.id} data-status={section.status}>
        <span class="osd-badge" data-tone={applied ? "verified" : included ? "candidate" : undefined}>
          {applied ? copy.writingApplied : included ? copy.writingPresentOnly : copy.writingAbsent}
        </span>
        {section.status === "reference" && where && <p class="osd-muted">{where}</p>}
        {included && section.id !== "writing_profile" && <SectionPreview value={value} />}
      </dd>
    </div>
  );
}

function SectionPreview({ value }: { value: unknown }) {
  if (Array.isArray(value) && value.every((item) => typeof item === "string")) {
    return (
      <ul class="osd-list">
        {value.map((item, index) => (
          <li key={index}>{item}</li>
        ))}
      </ul>
    );
  }
  return (
    <pre class="osd-data">
      {typeof value === "string" ? value : JSON.stringify(value, null, 2)}
    </pre>
  );
}

function ImportSummary({ result, copy }: { result: LabProfileImportResult; copy: Copy }) {
  const summary = result.summary;
  const stripped = Array.isArray(result.stripped_fields) ? result.stripped_fields : [];
  const appliedSettings = Array.isArray(result.applied?.settings)
    ? result.applied.settings.length
    : 0;
  return (
    <div class="osd-card" role="status">
      <h5>{copy.importSummaryTitle}</h5>
      {summary && (
        <dl class="osd-kv">
          <div class="osd-kv-row">
            <dt>{copy.fieldName}</dt>
            <dd>{summary.name || "—"}</dd>
          </div>
          {summary.description && (
            <div class="osd-kv-row">
              <dt>{copy.fieldDescription}</dt>
              <dd>{summary.description}</dd>
            </div>
          )}
          {(result.sections ?? []).map((section) => (
            <ImportedSection
              key={section.id}
              section={section}
              value={result.profile?.[section.id]}
              copy={copy}
            />
          ))}
        </dl>
      )}
      {appliedSettings > 0 && <p class="osd-muted">{copy.appliedCount(appliedSettings)}</p>}
      <StrippedWarnings fields={stripped} title={copy.strippedTitle} />
    </div>
  );
}

export function LabProfileCard({
  onExport,
  onImport,
  writingPresetStatus,
  installedPrompt,
  onRemovePrompt,
  onApplyWritingPreset,
  lang,
}: LabProfileCardProps) {
  const resolvedLang = activeLang(lang);
  const copy = resolvedLang === "en" ? EN : ZH;
  const uid = useId().replace(/[^A-Za-z0-9_-]/g, "");
  const fileId = `osd-profile-file-${uid || "root"}`;
  const pasteId = `osd-profile-paste-${uid || "root"}`;

  const [busy, setBusy] = useState<"export" | "import" | "prompt" | "preset" | null>(null);
  const [exportMessage, setExportMessage] = useState("");
  const [exportError, setExportError] = useState("");
  const [exportStripped, setExportStripped] = useState<string[]>([]);
  const [applyWriting, setApplyWriting] = useState(true);
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasted, setPasted] = useState("");
  const [importError, setImportError] = useState("");
  const [importResult, setImportResult] = useState<LabProfileImportResult | null>(null);
  const [promptMessage, setPromptMessage] = useState("");
  const [promptError, setPromptError] = useState("");
  const [presetMessage, setPresetMessage] = useState("");
  const [presetError, setPresetError] = useState("");

  const skillStatus = skillStatusFrom(writingPresetStatus);
  const isBundled = bundledComplete(skillStatus);
  const isActive = writingProfileActive(writingPresetStatus);
  const bundledLabel =
    isBundled === true
      ? copy.bundledComplete
      : isBundled === false
        ? copy.bundledIncomplete
        : copy.bundledUnknown;
  const bundledTone = isBundled === true ? "verified" : isBundled === false ? "candidate" : undefined;
  const checkRows = skillStatus
    ? [
        { key: "skill_md", label: copy.checkMd, ok: skillStatus.skill_md },
        { key: "cn_writing_check", label: copy.checkWriting, ok: skillStatus.cn_writing_check },
        { key: "humanizer_check", label: copy.checkHumanizer, ok: skillStatus.humanizer_check },
        { key: "references", label: copy.checkReferences, ok: skillStatus.references },
      ].filter((row) => typeof row.ok === "boolean")
    : [];

  async function handleExport() {
    if (busy) return;
    setExportMessage("");
    setExportError("");
    setExportStripped([]);
    setBusy("export");
    try {
      const bundle = await onExport();
      const filename = exportFilename(bundle?.name);
      downloadText(filename, JSON.stringify(bundle, null, 2), "application/json");
      setExportStripped(Array.isArray(bundle?.stripped_fields) ? bundle.stripped_fields : []);
      setExportMessage(copy.exportDone(filename));
    } catch (error) {
      setExportError(errorText(error, copy.exportFailed));
    } finally {
      setBusy(null);
    }
  }

  async function runImport(payload: Record<string, unknown>) {
    if (busy) return;
    setImportError("");
    setImportResult(null);
    setPromptMessage("");
    setBusy("import");
    try {
      const result = await onImport(payload, { applyWriting });
      if (result && result.ok === false) {
        setImportError(result.error?.trim() || copy.importFailed);
        return;
      }
      setImportResult(result);
    } catch (error) {
      setImportError(errorText(error, copy.importFailed));
    } finally {
      setBusy(null);
    }
  }

  function parsePayload(text: string): Record<string, unknown> | null {
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      setImportError(copy.invalidJson);
      setImportResult(null);
      return null;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      setImportError(copy.invalidJsonObject);
      setImportResult(null);
      return null;
    }
    return parsed as Record<string, unknown>;
  }

  async function handlePasteImport() {
    const text = pasted.trim();
    if (!text) {
      setImportError(copy.pasteEmpty);
      setImportResult(null);
      return;
    }
    const payload = parsePayload(text);
    if (payload) await runImport(payload);
  }

  async function handleFile(event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    if (!file) return;
    setImportError("");
    setImportResult(null);
    let text = "";
    try {
      text = await readFileText(file);
    } catch (error) {
      setImportError(errorText(error, copy.fileReadFailed));
      input.value = "";
      return;
    }
    input.value = "";
    const payload = parsePayload(text.trim());
    if (payload) await runImport(payload);
  }

  async function handleRemovePrompt() {
    if (busy || !onRemovePrompt) return;
    setPromptMessage("");
    setPromptError("");
    setBusy("prompt");
    try {
      await onRemovePrompt();
      setPromptMessage(copy.promptRemoved);
    } catch (error) {
      setPromptError(errorText(error, copy.promptRemoveFailed));
    } finally {
      setBusy(null);
    }
  }

  async function handleApplyPreset(force: boolean) {
    if (busy) return;
    setPresetMessage("");
    setPresetError("");
    setBusy("preset");
    try {
      await onApplyWritingPreset(force);
      setPresetMessage(force ? copy.presetResetDone : copy.presetAppliedDone);
    } catch (error) {
      setPresetError(errorText(error, copy.presetFailed));
    } finally {
      setBusy(null);
    }
  }

  return (
    <section class="osd osd-section osd-lab-profile" aria-label={copy.cardTitle}>
      <h3>{copy.cardTitle}</h3>
      <p class="osd-info-note" role="note">
        <strong class="osd-badge" data-tone="verified">
          {copy.securityBadgeTitle}
        </strong>{" "}
        {copy.securityBadgeBody}
      </p>

      <div class="osd-card">
        <h4>{copy.exportTitle}</h4>
        <p class="osd-muted">{copy.exportHint}</p>
        <div class="osd-actions">
          <button type="button" onClick={() => void handleExport()} disabled={busy !== null}>
            {busy === "export" ? copy.exporting : copy.exportButton}
          </button>
        </div>
        {exportMessage && (
          <p class="osd-muted" role="status">
            {exportMessage}
          </p>
        )}
        {exportError && (
          <p class="osd-warning" role="alert">
            {exportError}
          </p>
        )}
        <StrippedWarnings fields={exportStripped} title={copy.strippedTitle} />
      </div>

      <div class="osd-card">
        <h4>{copy.importTitle}</h4>
        <p class="osd-muted">{copy.importHint}</p>
        <div class="osd-field">
          <label for={fileId}>{copy.fileLabel}</label>
          <input
            id={fileId}
            type="file"
            accept=".osd-profile,.json"
            disabled={busy !== null}
            onChange={(event) => void handleFile(event)}
          />
        </div>
        <label class="osd-check">
          <input
            type="checkbox"
            checked={applyWriting}
            onChange={(event) =>
              setApplyWriting((event.currentTarget as HTMLInputElement).checked)
            }
          />
          <span>{copy.applyWritingLabel}</span>
        </label>
        <div class="osd-actions">
          <button
            type="button"
            aria-expanded={pasteOpen}
            onClick={() => setPasteOpen((value) => !value)}
          >
            {pasteOpen ? copy.pasteHide : copy.pasteShow}
          </button>
        </div>
        {pasteOpen && (
          <div class="osd-field">
            <label for={pasteId}>{copy.pasteLabel}</label>
            <textarea
              id={pasteId}
              rows={5}
              value={pasted}
              placeholder={copy.pastePlaceholder}
              onInput={(event) =>
                setPasted((event.currentTarget as HTMLTextAreaElement).value)
              }
            />
            <div class="osd-actions">
              <button
                type="button"
                onClick={() => void handlePasteImport()}
                disabled={busy !== null}
              >
                {busy === "import" ? copy.importing : copy.pasteImportButton}
              </button>
            </div>
          </div>
        )}
        {importError && (
          <p class="osd-warning" role="alert">
            {importError}
          </p>
        )}
        {importResult && <ImportSummary result={importResult} copy={copy} />}
      </div>

      {onRemovePrompt && (installedPrompt || promptMessage) && (
        <div class="osd-card">
          <h4>{copy.promptTitle}</h4>
          {installedPrompt && !promptMessage && (
            <>
              <p class="osd-muted">{copy.promptNote}</p>
              <pre class="osd-data">{installedPrompt}</pre>
              <div class="osd-actions">
                <button
                  type="button"
                  onClick={() => void handleRemovePrompt()}
                  disabled={busy !== null}
                >
                  {busy === "prompt" ? copy.promptRemoving : copy.promptRemove}
                </button>
              </div>
            </>
          )}
          {promptMessage && (
            <p class="osd-muted" role="status">
              {promptMessage}
            </p>
          )}
          {promptError && (
            <p class="osd-warning" role="alert">
              {promptError}
            </p>
          )}
        </div>
      )}

      <div class="osd-card">
        <h4>{copy.writingTitle}</h4>
        <div class="osd-actions">
          <code>cn-academic-writing</code>
          <span class="osd-badge" data-tone={bundledTone}>
            {bundledLabel}
          </span>
          {isActive !== undefined && (
            <span
              class="osd-badge"
              data-tone={isActive ? "verified" : "candidate"}
            >
              {isActive ? copy.activeLabel : copy.inactiveLabel}
            </span>
          )}
        </div>
        {checkRows.length > 0 && (
          <ul class="osd-list">
            {checkRows.map((row) => (
              <li key={row.key}>
                {row.label}: {row.ok ? copy.present : copy.missing}
              </li>
            ))}
          </ul>
        )}
        <p class="osd-muted">{copy.writingNote}</p>
        <div class="osd-actions">
          <button
            type="button"
            onClick={() => void handleApplyPreset(false)}
            disabled={busy !== null}
          >
            {busy === "preset" ? copy.applying : copy.applyDefault}
          </button>
          <button
            type="button"
            onClick={() => void handleApplyPreset(true)}
            disabled={busy !== null}
          >
            {copy.resetDefault}
          </button>
        </div>
        {presetMessage && (
          <p class="osd-muted" role="status">
            {presetMessage}
          </p>
        )}
        {presetError && (
          <p class="osd-warning" role="alert">
            {presetError}
          </p>
        )}
      </div>
    </section>
  );
}
