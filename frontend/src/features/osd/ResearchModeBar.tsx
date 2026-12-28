import { Fragment } from "preact";
import { useRef, useState } from "preact/hooks";
import { LANG } from "../../i18n/runtime";

let inspectorSequence = 0;

function resolveLang(lang?: "zh" | "en"): "zh" | "en" {
  return lang ?? (LANG === "en" ? "en" : "zh");
}

export type ResearchMode = "plan" | "auto";

export function PlanAutoToggle({
  mode,
  onChange,
  disabled = false,
  lang,
}: {
  mode: ResearchMode;
  onChange: (mode: ResearchMode) => void;
  disabled?: boolean;
  lang?: "zh" | "en";
}) {
  const isEn = resolveLang(lang) === "en";
  const planRef = useRef<HTMLButtonElement>(null);
  const autoRef = useRef<HTMLButtonElement>(null);
  const copy = isEn
    ? {
        groupLabel: "Research execution mode",
        planLabel: "Plan First",
        autoLabel: "Auto Run",
        planDetail: "List the analysis steps and statistical methods first, then run after you confirm. Best for exploratory work or projects that may need adjustments.",
        autoDetail: "Run the analysis, figures, and result files directly without stopping for confirmation. Best for routine tasks with clear steps.",
        planAria: "Plan First: list steps for confirmation before running",
        autoAria: "Auto Run: run the complete analysis directly",
      }
    : {
        groupLabel: "研究执行模式",
        planLabel: "先定方案",
        autoLabel: "自动执行",
        planDetail: "先列出分析步骤与统计方法，确认后再执行，适合探索性研究或需要中途调整的项目。",
        autoDetail: "直接完成分析、图表与结果文件，中途无需确认，适合步骤明确的常规任务。",
        planAria: "先定方案：先列出步骤并确认后再执行",
        autoAria: "自动执行：直接完成全部分析",
      };
  const detail = mode === "plan" ? copy.planDetail : copy.autoDetail;

  const select = (next: ResearchMode, focus: boolean) => {
    if (disabled) return;
    if (next !== mode) onChange(next);
    if (focus) {
      const target = next === "plan" ? planRef : autoRef;
      target.current?.focus();
    }
  };

  return (
    <section class="osd-plan-auto" aria-label={copy.groupLabel}>
      <div class="osd-plan-auto-control">
        <div
          class="osd-plan-auto-seg"
          role="radiogroup"
          aria-label={copy.groupLabel}
          onKeyDown={(event) => {
            if (disabled) return;
            if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
            event.preventDefault();
            const next: ResearchMode = mode === "plan" ? "auto" : "plan";
            select(next, true);
          }}
        >
          <button
            ref={planRef}
            type="button"
            role="radio"
            aria-checked={mode === "plan"}
            aria-label={copy.planAria}
            tabIndex={mode === "plan" ? 0 : -1}
            disabled={disabled}
            class={mode === "plan" ? "osd-plan-auto-btn is-active" : "osd-plan-auto-btn"}
            onClick={() => select("plan", false)}
          >
            {copy.planLabel}
          </button>
          <button
            ref={autoRef}
            type="button"
            role="radio"
            aria-checked={mode === "auto"}
            aria-label={copy.autoAria}
            tabIndex={mode === "auto" ? 0 : -1}
            disabled={disabled}
            class={mode === "auto" ? "osd-plan-auto-btn is-active" : "osd-plan-auto-btn"}
            onClick={() => select("auto", false)}
          >
            {copy.autoLabel}
          </button>
        </div>
      </div>
      <p class="osd-plan-auto-detail">{detail}</p>
    </section>
  );
}

export function StaleCellsBanner({
  staleCellIds,
  onRerunAffected,
  busy = false,
  lang,
}: {
  staleCellIds: string[];
  onRerunAffected: (ids: string[]) => void;
  busy?: boolean;
  lang?: "zh" | "en";
}) {
  if (staleCellIds.length === 0) return null;
  const isEn = resolveLang(lang) === "en";
  const count = staleCellIds.length;
  const message = isEn
    ? `Upstream data or code changed; ${count} downstream ${count === 1 ? "analysis or figure is" : "analyses or figures are"} outdated.`
    : `上游数据或代码已更新，影响 ${count} 处下游统计/图表`;
  const copy = isEn
    ? {
        rerun: "Rerun affected steps",
        rerunning: "Rerunning…",
        rerunAria: `Rerun affected steps (${count})`,
      }
    : {
        rerun: "重新运行受影响步骤",
        rerunning: "正在重新运行…",
        rerunAria: `重新运行受影响的 ${count} 处步骤`,
      };
  return (
    <div class="osd-stale-banner" role="status" aria-live="polite">
      <span class="osd-stale-banner-text">{message}</span>
      <button
        type="button"
        class="osd-stale-banner-action"
        disabled={busy}
        aria-label={copy.rerunAria}
        onClick={() => onRerunAffected(staleCellIds)}
      >
        {busy ? copy.rerunning : copy.rerun}
      </button>
    </div>
  );
}

export type InspectedVariable = {
  name: string;
  kind: string;
  shape?: string;
  missing_pct?: number;
  memory_mb?: number;
  preview_columns?: {
    name: string;
    dtype: string;
    missing_pct?: number;
    sample?: string;
  }[];
};

function formatPct(value?: number): string {
  if (value == null || Number.isNaN(value)) return "—";
  const rounded = Math.round(value * 10) / 10;
  return `${rounded}%`;
}

function formatMemory(value?: number): string {
  if (value == null || Number.isNaN(value)) return "—";
  const rounded = Math.round(value * 100) / 100;
  return `${rounded} MB`;
}

export function VariableInspector({
  variables,
  onInspect,
  lang,
}: {
  variables: InspectedVariable[];
  onInspect?: (name: string) => void;
  lang?: "zh" | "en";
}) {
  const isEn = resolveLang(lang) === "en";
  const [captionId] = useState(() => `osd-variable-caption-${++inspectorSequence}`);
  const [query, setQuery] = useState("");
  const [expanded, setExpanded] = useState<string[]>([]);

  const copy = isEn
    ? {
        caption: "Variables and columns",
        filterLabel: "Filter variables",
        filterPlaceholder: "Filter by variable, type, or column…",
        variable: "Variable",
        kind: "Kind",
        shape: "Shape",
        missing: "Missing",
        memory: "Memory",
        actions: "Actions",
        showColumns: "Show columns",
        hideColumns: "Hide columns",
        showColumnsAria: "Show column details for",
        hideColumnsAria: "Hide column details for",
        inspect: "Inspect",
        inspectAria: "Inspect variable",
        missingShort: "Missing",
        noColumns: "No column preview is available for this variable.",
        empty: "No variables match this filter.",
        count: (shown: number, total: number) => `${shown} of ${total} variables`,
      }
    : {
        caption: "变量与列信息",
        filterLabel: "筛选变量",
        filterPlaceholder: "按变量名、类型或列名筛选…",
        variable: "变量",
        kind: "类型",
        shape: "形状",
        missing: "缺失率",
        memory: "内存",
        actions: "操作",
        showColumns: "查看列信息",
        hideColumns: "收起列信息",
        showColumnsAria: "查看以下变量的列信息：",
        hideColumnsAria: "收起以下变量的列信息：",
        inspect: "检查",
        inspectAria: "检查变量",
        missingShort: "缺失",
        noColumns: "该变量暂无列预览信息。",
        empty: "没有符合筛选条件的变量。",
        count: (shown: number, total: number) => `${shown} / ${total} 个变量`,
      };

  const normalized = query.trim().toLowerCase();
  const filtered = variables
    .map((variable, index) => ({ variable, index }))
    .filter(({ variable }) => {
      if (!normalized) return true;
      if (variable.name.toLowerCase().includes(normalized)) return true;
      if (variable.kind.toLowerCase().includes(normalized)) return true;
      return (variable.preview_columns ?? []).some(
        (column) =>
          column.name.toLowerCase().includes(normalized) ||
          column.dtype.toLowerCase().includes(normalized),
      );
    });

  const isExpanded = (name: string) => expanded.includes(name);
  const toggle = (name: string) => {
    setExpanded((current) =>
      current.includes(name) ? current.filter((item) => item !== name) : [...current, name],
    );
  };

  return (
    <section class="osd-variable-inspector" aria-label={copy.caption}>
      <div class="osd-variable-toolbar">
        <label class="osd-variable-filter">
          <span class="osd-variable-filter-label">{copy.filterLabel}</span>
          <input
            type="search"
            value={query}
            aria-label={copy.filterLabel}
            placeholder={copy.filterPlaceholder}
            onInput={(event) => setQuery(event.currentTarget.value)}
          />
        </label>
        <span class="osd-muted osd-variable-count">
          {copy.count(filtered.length, variables.length)}
        </span>
      </div>

      <div tabindex={0} role="region" aria-labelledby={captionId} class="osd-table-wrap">
        <table class="osd-variable-table">
          <caption id={captionId}>{copy.caption}</caption>
          <thead>
            <tr>
              <th scope="col">{copy.variable}</th>
              <th scope="col">{copy.kind}</th>
              <th scope="col">{copy.shape}</th>
              <th scope="col">{copy.missing}</th>
              <th scope="col">{copy.memory}</th>
              <th scope="col">{copy.actions}</th>
            </tr>
          </thead>
          <tbody>
            {filtered.length === 0 && (
              <tr>
                <td colSpan={6} class="osd-variable-empty">{copy.empty}</td>
              </tr>
            )}
            {filtered.map(({ variable, index }) => {
              const open = isExpanded(variable.name);
              const detailId = `${captionId}-details-${index}`;
              const columns = variable.preview_columns ?? [];
              return (
                <Fragment key={variable.name}>
                  <tr class="osd-variable-row">
                    <th scope="row">{variable.name}</th>
                    <td>{variable.kind}</td>
                    <td>{variable.shape ?? "—"}</td>
                    <td>{formatPct(variable.missing_pct)}</td>
                    <td>{formatMemory(variable.memory_mb)}</td>
                    <td class="osd-variable-actions">
                      <button
                        type="button"
                        class="osd-variable-toggle"
                        aria-expanded={open}
                        aria-controls={detailId}
                        aria-label={`${open ? copy.hideColumnsAria : copy.showColumnsAria}${variable.name}`}
                        onClick={() => toggle(variable.name)}
                      >
                        {open ? copy.hideColumns : copy.showColumns}
                      </button>
                      {onInspect && (
                        <button
                          type="button"
                          class="osd-variable-inspect"
                          aria-label={`${copy.inspectAria} ${variable.name}`}
                          onClick={() => onInspect(variable.name)}
                        >
                          {copy.inspect}
                        </button>
                      )}
                    </td>
                  </tr>
                  {open && (
                    <tr id={detailId} class="osd-variable-details">
                      <td colSpan={6}>
                        {columns.length === 0 ? (
                          <p class="osd-muted">{copy.noColumns}</p>
                        ) : (
                          <ul class="osd-column-list">
                            {columns.map((column) => (
                              <li key={column.name} class="osd-column-item">
                                <span class="osd-column-name">{column.name}</span>
                                <span class="osd-column-dtype">{column.dtype}</span>
                                {column.missing_pct != null && (
                                  <span class="osd-column-missing">
                                    {copy.missingShort} {formatPct(column.missing_pct)}
                                  </span>
                                )}
                                {column.sample != null && column.sample !== "" && (
                                  <code class="osd-column-sample">{column.sample}</code>
                                )}
                              </li>
                            ))}
                          </ul>
                        )}
                      </td>
                    </tr>
                  )}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      </div>
    </section>
  );
}
