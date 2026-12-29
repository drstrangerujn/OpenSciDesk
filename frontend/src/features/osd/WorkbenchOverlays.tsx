import { signal } from "@preact/signals";
import { lazy, Suspense, useEffect, useRef, useState } from "preact/compat";
import { LANG } from "../../i18n/runtime";
import { showToast } from "../chrome/toast";
import { openCustomize } from "../customize";
import { currentId, project } from "../../stores/session";
import { loadDashboard } from "../sessions/dashboard";
import { apiErrorText } from "../artifacts/api";
import { osd } from "./api";
import type { DataHealthReport } from "./DataHealthModal";
import type { DeliverableExportResult } from "./DeliverableExportModal";
import type { ErrorRecoveryAction, TranslatedError } from "./EnvDoctorBar";
import type { ToolkitTab } from "./ResearchToolkitModal";
import { Dialog } from "./ui";

const ArchiveModal = lazy(() =>
  import("./ArchiveModal").then((m) => ({ default: m.ArchiveModal })),
);
const JobsDrawer = lazy(() =>
  import("./JobsDrawer").then((m) => ({ default: m.JobsDrawer })),
);
const OperonImportDialog = lazy(() =>
  import("./OperonImport").then((m) => ({ default: m.OperonImportDialog })),
);
const UsagePanel = lazy(() =>
  import("./UsagePanel").then((m) => ({ default: m.UsagePanel })),
);
const DeliverableExportModal = lazy(() =>
  import("./DeliverableExportModal").then((m) => ({ default: m.DeliverableExportModal })),
);
const DataHealthModal = lazy(() =>
  import("./DataHealthModal").then((m) => ({ default: m.DataHealthModal })),
);
const FriendlyErrorBanner = lazy(() =>
  import("./EnvDoctorBar").then((m) => ({ default: m.FriendlyErrorBanner })),
);
const ResearchToolkitModal = lazy(() =>
  import("./ResearchToolkitModal").then((m) => ({ default: m.ResearchToolkitModal })),
);

export type DataHealthOverlayDetail = {
  path?: string;
  session_id?: string;
  project_id?: string;
  artifact_id?: string;
  version_id?: string;
};

export type OsdOverlayKind =
  | "archive"
  | "jobs"
  | "import"
  | "usage"
  | "deliverable"
  | "data-health"
  | "toolkit"
  | null;
export const osdOverlay = signal<OsdOverlayKind>(null);
const dataHealthRequest = signal<DataHealthOverlayDetail | null>(null);
const toolkitInitialTab = signal<ToolkitTab | undefined>(undefined);

const TOOLKIT_TABS: readonly ToolkitTab[] = [
  "sample_size",
  "stat_advisor",
  "journals",
  "checklists",
  "bib_audit",
  "repro",
];

function parseToolkitTab(value: unknown): ToolkitTab | undefined {
  if (typeof value !== "string") return undefined;
  return (TOOLKIT_TABS as readonly string[]).includes(value)
    ? (value as ToolkitTab)
    : undefined;
}

function currentLang(): "zh" | "en" {
  return LANG === "en" ? "en" : "zh";
}

function DeliverableOverlay({ close }: { close: () => void }) {
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<DeliverableExportResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  return (
    <DeliverableExportModal
      open
      defaultTitle="Research Deliverables"
      busy={busy}
      result={result}
      error={error}
      onClose={close}
      onExport={async (opts) => {
        setBusy(true);
        setError(null);
        try {
          const res = await osd.deliverables.exportBundle({
            project_id: project.value ?? undefined,
            session_id: currentId.value ?? undefined,
            title: opts.title,
            make_zip: opts.makeZip,
            files: opts.selectedFiles.length ? opts.selectedFiles : undefined,
            include_figures: opts.includeFigures,
            include_tables: opts.includeTables,
            include_methods: opts.includeMethods,
          });
          setResult(res);
        } catch (err) {
          setError(err instanceof Error ? err.message : String(err));
        } finally {
          setBusy(false);
        }
      }}
    />
  );
}

function isLocalEndpoint(baseUrl: string | undefined): boolean {
  try {
    const host = new URL(baseUrl ?? "").hostname.replace(/^\[|\]$/g, "");
    return host === "localhost" || host === "::1" || host.startsWith("127.")
      || host === ["host", "docker", "internal"].join(".");
  } catch {
    return false;
  }
}

/** Put the checked file into the message box, so the next message is about it. */
function mentionInComposer(path: string): void {
  const composer = document.querySelector<HTMLTextAreaElement>("#composer");
  if (!composer) return;
  composer.value += (composer.value.trim() ? "\n" : "") + `\`${path}\` `;
  composer.dispatchEvent(new Event("input", { bubbles: true }));
  composer.focus();
}

function DataHealthOverlay({
  detail,
  close,
}: {
  detail: DataHealthOverlayDetail;
  close: () => void;
}) {
  const lang = currentLang();
  const [report, setReport] = useState<DataHealthReport | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState(0);
  // Unknown counts as cloud: a missing warning is the costlier mistake.
  const [cloudModel, setCloudModel] = useState(true);
  const alive = useRef(true);

  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError("");
    setReport(null);
    void osd.preview.dataHealth({
      path: detail.path,
      session_id: detail.session_id,
      project_id: detail.project_id,
      artifact_id: detail.artifact_id,
      version_id: detail.version_id,
    }, controller.signal).then(
      (result) => {
        if (controller.signal.aborted) return;
        setReport(result);
        setLoading(false);
      },
      (cause: unknown) => {
        if (controller.signal.aborted) return;
        setError(apiErrorText(cause));
        setLoading(false);
      },
    );
    return () => controller.abort();
  }, [
    detail.path,
    detail.session_id,
    detail.project_id,
    detail.artifact_id,
    detail.version_id,
    attempt,
  ]);

  useEffect(() => {
    const controller = new AbortController();
    void osd.models.slots(controller.signal).then(
      (response) => {
        if (controller.signal.aborted) return;
        setCloudModel(!isLocalEndpoint(response.author?.base_url));
      },
      () => undefined,
    );
    return () => controller.abort();
  }, []);

  function continueToAnalysis(target: DataHealthOverlayDetail) {
    window.dispatchEvent(new CustomEvent("osd:data-health-continue", { detail: target }));
    close();
    if (target.path) mentionInComposer(target.path);
  }

  async function anonymize() {
    if (busy) return;
    if (!detail.session_id || !detail.path) {
      showToast(
        lang === "en"
          ? "Missing session or file path for local anonymization."
          : "缺少会话或文件路径，无法本地匿名化。",
        true,
      );
      return;
    }
    setBusy(true);
    try {
      const result = await osd.preview.anonymize({
        session_id: detail.session_id,
        path: detail.path,
      });
      if (!alive.current) return;
      const target = result?.out_path;
      // Without the new file's name, continuing could only mean the original.
      if (!target) throw new Error("no anonymized file was returned");
      showToast(
        lang === "en"
          ? `Anonymized locally: ${target}`
          : `已在本机完成匿名化：${target}`,
      );
      // The artifact and version ids name the original, identifiable file.
      continueToAnalysis({
        path: target,
        session_id: detail.session_id,
        project_id: detail.project_id,
      });
    } catch (cause) {
      if (!alive.current) return;
      setBusy(false);
      showToast(
        lang === "en"
          ? `Local anonymization failed: ${apiErrorText(cause)}`
          : `本地匿名化失败：${apiErrorText(cause)}`,
        true,
      );
    }
  }

  const filename = detail.path || detail.artifact_id || detail.version_id || "";

  if (error && !report) {
    return (
      <div class="osd osd-card osd-data-health-error" role="alert">
        <h2>{lang === "en" ? "Data health check failed" : "数据健康检查失败"}</h2>
        <p class="osd-warning">{error}</p>
        <div class="osd-actions">
          <button
            type="button"
            class="osd-primary"
            onClick={() => setAttempt((value) => value + 1)}
          >
            {lang === "en" ? "Retry" : "重试"}
          </button>
          <button type="button" onClick={close}>
            {lang === "en" ? "Close" : "关闭"}
          </button>
        </div>
      </div>
    );
  }

  return (
    <DataHealthModal
      open
      filename={filename}
      report={report}
      busy={loading || busy}
      lang={lang}
      cloudModelActive={cloudModel}
      onAnonymizeAndProceed={() => { void anonymize(); }}
      onProceedRaw={() => continueToAnalysis(detail)}
      onCancel={close}
    />
  );
}

function fallbackTranslatedError(raw: string): TranslatedError {
  const text = raw.trim();
  return {
    ok: false,
    code: "unknown",
    title_zh: "操作未能完成",
    title_en: "Something went wrong",
    explanation_zh: text || "请稍后重试。",
    explanation_en: text || "Please try again.",
    message: text,
    actions: [],
    raw_excerpt: text,
  };
}

function recoveryDestination(action: ErrorRecoveryAction): "models" | "compute" | "diagnostics" | null {
  const id = action?.id ?? "";
  if (id === "open_model_settings" || id === "check_api_key" || id === "check_permissions") {
    return "models";
  }
  if (
    id === "open_env_wizard" ||
    id === "open_compute_settings" ||
    id === "install_python_module" ||
    id === "install_r_package" ||
    id === "check_ssh_key" ||
    id === "reduce_workload"
  ) {
    return "compute";
  }
  if (
    id === "open_diagnostics" ||
    id === "check_network" ||
    id === "check_workspace_path" ||
    id === "reencode_file_utf8" ||
    id === "copy_details"
  ) {
    return "diagnostics";
  }
  return null;
}

/**
 * Shows `osd:friendly-error` events. With `knownOnly`, an error that has no
 * explanation is left where it was reported instead of being repeated here.
 */
function FriendlyErrorHost() {
  const [state, setState] = useState<{ error: TranslatedError; lang: "zh" | "en" } | null>(null);
  const sequence = useRef(0);

  useEffect(() => {
    let active = true;
    const onFriendlyError = (event: Event) => {
      const detail = (event as CustomEvent<{ error?: unknown; knownOnly?: boolean } | undefined>).detail;
      const raw = detail && typeof detail === "object" ? detail.error : undefined;
      if (raw == null) return;
      const message = typeof raw === "string" ? raw : String(raw);
      const knownOnly = Boolean(detail?.knownOnly);
      const lang = currentLang();
      const ticket = ++sequence.current;
      void Promise.resolve()
        .then(() => osd.doctor.translateError(message, lang))
        .then(
          (translated) => {
            if (!active || ticket !== sequence.current) return;
            if (knownOnly && (!translated?.code || translated.code === "unknown")) return;
            if (!translated || typeof translated !== "object") {
              setState({ error: fallbackTranslatedError(message), lang });
              return;
            }
            setState({
              error: {
                ...translated,
                code: translated.code ?? "unknown",
                title_zh: translated.title_zh || "操作未能完成",
                title_en: translated.title_en || "Something went wrong",
                explanation_zh: translated.explanation_zh || translated.message || message,
                explanation_en: translated.explanation_en || translated.message || message,
                message: translated.message || message,
                actions: Array.isArray(translated.actions) ? translated.actions : [],
                raw_excerpt: translated.raw_excerpt || message,
              },
              lang,
            });
          },
          () => {
            if (!active || ticket !== sequence.current || knownOnly) return;
            setState({ error: fallbackTranslatedError(message), lang });
          },
        );
    };
    window.addEventListener("osd:friendly-error", onFriendlyError);
    return () => {
      active = false;
      sequence.current += 1;
      window.removeEventListener("osd:friendly-error", onFriendlyError);
    };
  }, []);

  if (!state) return null;
  return (
    <Suspense fallback={null}>
      <FriendlyErrorBanner
        error={state.error}
        lang={state.lang}
        onDismiss={() => setState(null)}
        onAction={(action) => {
          const destination = recoveryDestination(action);
          if (destination) void openCustomize(destination);
        }}
      />
    </Suspense>
  );
}

export function WorkbenchOverlays() {
  useEffect(() => {
    const onOpen = (event: Event) => {
      const detail = (event as CustomEvent<OsdOverlayKind>).detail;
      if (
        detail === "archive" ||
        detail === "jobs" ||
        detail === "import" ||
        detail === "usage" ||
        detail === "deliverable" ||
        detail === "data-health" ||
        detail === "toolkit" ||
        detail === null
      ) {
        osdOverlay.value = detail;
        toolkitInitialTab.value = undefined;
        if (detail !== "data-health") dataHealthRequest.value = null;
      }
    };
    const onDataHealth = (event: Event) => {
      const detail = (event as CustomEvent<DataHealthOverlayDetail | undefined>).detail;
      if (!detail || typeof detail !== "object") return;
      dataHealthRequest.value = { ...detail };
      toolkitInitialTab.value = undefined;
      osdOverlay.value = "data-health";
    };
    const onResearchToolkit = (event: Event) => {
      const detail = (event as CustomEvent<{ tab?: unknown } | undefined>).detail;
      const rawTab = detail && typeof detail === "object" ? detail.tab : undefined;
      toolkitInitialTab.value = parseToolkitTab(rawTab);
      dataHealthRequest.value = null;
      osdOverlay.value = "toolkit";
    };
    window.addEventListener("osd:overlay", onOpen);
    window.addEventListener("osd:data-health", onDataHealth);
    window.addEventListener("osd:research-toolkit", onResearchToolkit);
    return () => {
      window.removeEventListener("osd:overlay", onOpen);
      window.removeEventListener("osd:data-health", onDataHealth);
      window.removeEventListener("osd:research-toolkit", onResearchToolkit);
    };
  }, []);
  const close = () => {
    osdOverlay.value = null;
    dataHealthRequest.value = null;
    toolkitInitialTab.value = undefined;
  };
  const overlay = osdOverlay.value;
  const healthRequest = dataHealthRequest.value;
  return (
    <>
      <FriendlyErrorHost />
      {overlay ? (
        <Suspense fallback={null}>
          {overlay === "archive" && <ArchiveModal close={close} />}
          {overlay === "jobs" && <JobsDrawer close={close} />}
          {overlay === "import" && (
            <OperonImportDialog close={close} onImported={() => { void loadDashboard(); }} />
          )}
          {overlay === "usage" && (
            <Dialog title="用量与费用" close={close}>
              <UsagePanel
                loadSummary={(window) => osd.usage.summary(window)}
                loadPricing={() => osd.usage.pricing()}
                savePricing={(pricing) => osd.usage.setPricing(pricing)}
                close={close}
              />
            </Dialog>
          )}
          {overlay === "deliverable" && <DeliverableOverlay close={close} />}
          {overlay === "data-health" && healthRequest && (
            <DataHealthOverlay detail={healthRequest} close={close} />
          )}
          {overlay === "toolkit" && (
            <ResearchToolkitModal
              key={toolkitInitialTab.value ?? "default"}
              open={true}
              initialTab={toolkitInitialTab.value}
              onClose={close}
            />
          )}
        </Suspense>
      ) : null}
    </>
  );
}
