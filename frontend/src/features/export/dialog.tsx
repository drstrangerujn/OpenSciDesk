import { useEffect, useState } from "preact/hooks";
import type { ExportRow } from "../../api/v2Types";
import {
  classifyExportError,
  createExport,
  exportBundle,
  exportHtml,
  exportRepro,
  formatExportErrorMessage,
  getExportFile,
  listProjectExports,
  runExportPreflight,
  type ExportErrorState,
  type ExportFileResponse,
  type PreflightHit,
  type PreflightResult,
} from "./api";
import { exportT } from "./copy";

export type ExportChoice = "py" | "r" | "ipynb" | "qmd" | "html" | "zip";

export interface ExportDialogProps {
  sessionId: string;
  projectId: string;
  onClose?: () => void;
  onDownloaded?: (result: ExportFileResponse) => void;
}

function keepKey(hit: PreflightHit): string {
  return `${hit.file}\u0000${hit.offset}`;
}

function triggerBrowserDownload(result: ExportFileResponse, fallbackName: string): void {
  if (typeof document === "undefined" || typeof URL.createObjectURL !== "function") {
    return;
  }
  const url = URL.createObjectURL(result.blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = result.filename || fallbackName;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export function ExportDialog({
  sessionId,
  projectId,
  onClose,
  onDownloaded,
}: ExportDialogProps) {
  const [format, setFormat] = useState<ExportChoice>("zip");
  const [includeInputs, setIncludeInputs] = useState(false);
  const [license, setLicense] = useState("");
  const [leaveOut, setLeaveOut] = useState<string[]>([]);
  const [kept, setKept] = useState<Map<string, [string, number]>>(new Map());
  const [preflight, setPreflight] = useState<PreflightResult | null>(null);
  const [history, setHistory] = useState<ExportRow[]>([]);
  const [scanning, setScanning] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState<ExportErrorState | null>(null);
  const [statusNote, setStatusNote] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    void listProjectExports(projectId)
      .then((page) => {
        if (active) setHistory(page.items);
      })
      .catch(() => {
        /* history list is advisory */
      });
    return () => {
      active = false;
    };
  }, [projectId]);

  const executePreflight = async (nextLeaveOut: string[] = leaveOut) => {
    setScanning(true);
    setError(null);
    setStatusNote(null);
    try {
      const report = await runExportPreflight({
        formats: [format],
        session_id: sessionId,
        leave_out: nextLeaveOut,
        include_inputs: format === "zip" ? includeInputs : false,
      });
      setPreflight(report);
      setKept(new Map());
    } catch (err) {
      setError(classifyExportError(err));
    } finally {
      setScanning(false);
    }
  };

  const toggleLeaveOut = (file: string) => {
    const next = leaveOut.includes(file)
      ? leaveOut.filter((f) => f !== file)
      : [...leaveOut, file];
    setLeaveOut(next);
    // Changing leave_out changes the payload, so re-run preflight cleanly.
    void executePreflight(next);
  };

  const toggleKeep = (hit: PreflightHit) => {
    if (hit.action === "block") return;
    const key = keepKey(hit);
    const next = new Map(kept);
    if (next.has(key)) next.delete(key);
    else next.set(key, [hit.file, hit.offset]);
    setKept(next);
  };

  const keepList = (): [string, number][] => Array.from(kept.values());

  const handleExport = async () => {
    if (!preflight) {
      await executePreflight();
      return;
    }
    setExporting(true);
    setError(null);
    setStatusNote(null);
    try {
      const sha = preflight.preflight_sha256;
      const keep = keepList();
      let result: ExportFileResponse;
      if (format === "html") {
        result = await exportHtml(sessionId, {
          leave_out: leaveOut,
          preflight_sha256: sha,
          keep,
        });
      } else if (format === "zip") {
        result = await exportBundle(sessionId, {
          leave_out: leaveOut,
          include_inputs: includeInputs,
          preflight_sha256: sha,
          keep,
          license: license.trim() || null,
        });
      } else {
        result = await exportRepro(sessionId, {
          format,
          leave_out: leaveOut,
          preflight_sha256: sha,
          keep,
        });
      }
      if (onDownloaded) onDownloaded(result);
      else triggerBrowserDownload(result, `export.${format}`);
      setStatusNote(
        exportT("export.success", result.filename || result.exportId || format),
      );
      try {
        const page = await listProjectExports(projectId);
        setHistory(page.items);
      } catch {
        /* non-fatal */
      }
    } catch (err) {
      setError(classifyExportError(err));
    } finally {
      setExporting(false);
    }
  };

  const handleSaveRecord = async () => {
    if (!preflight) return;
    setExporting(true);
    setError(null);
    setStatusNote(null);
    try {
      const created = await createExport({
        spec: {
          formats: [format],
          session_id: sessionId,
          leave_out: leaveOut,
          include_inputs: format === "zip" ? includeInputs : false,
        },
        preflight_sha256: preflight.preflight_sha256,
        keep: keepList(),
        license: license.trim() || null,
      });
      setStatusNote(exportT("export.success", created.id));
      const page = await listProjectExports(projectId);
      setHistory(page.items);
    } catch (err) {
      setError(classifyExportError(err));
    } finally {
      setExporting(false);
    }
  };

  const handleDownloadHistory = async (row: ExportRow) => {
    try {
      const file = await getExportFile(row.id);
      if (onDownloaded) onDownloaded(file);
      else triggerBrowserDownload(file, `${row.id}.${row.format}`);
    } catch (err) {
      setError(classifyExportError(err));
    }
  };

  const hasBlocker =
    preflight !== null && preflight.hits.some((h) => h.action === "block");

  return (
    <div
      class="exp-dialog"
      role="dialog"
      aria-label={exportT("export.title")}
      data-session-id={sessionId}
      data-project-id={projectId}
    >
      <header class="exp-head">
        <div>
          <h3 class="exp-title">{exportT("export.title")}</h3>
          <p class="exp-sub">{exportT("export.subtitle")}</p>
        </div>
        {onClose ? (
          <button type="button" class="outline-btn small exp-close-btn" onClick={onClose}>
            {exportT("export.close")}
          </button>
        ) : null}
      </header>

      <div class="exp-options">
        <label class="exp-field">
          <span>{exportT("export.format")}</span>
          <select
            name="format"
            value={format}
            onChange={(e) => {
              setFormat((e.currentTarget as HTMLSelectElement).value as ExportChoice);
              setPreflight(null);
            }}
          >
            <option value="zip">{exportT("export.format.zip")}</option>
            <option value="html">{exportT("export.format.html")}</option>
            <option value="py">{exportT("export.format.py")}</option>
            <option value="r">{exportT("export.format.r")}</option>
            <option value="ipynb">{exportT("export.format.ipynb")}</option>
            <option value="qmd">{exportT("export.format.qmd")}</option>
          </select>
        </label>

        {format === "zip" && (
          <>
            <label class="exp-checkbox">
              <input
                type="checkbox"
                checked={includeInputs}
                onChange={(e) => {
                  setIncludeInputs((e.currentTarget as HTMLInputElement).checked);
                  setPreflight(null);
                }}
              />
              <span>{exportT("export.includeInputs")}</span>
            </label>
            <label class="exp-field">
              <span>{exportT("export.license")}</span>
              <input
                type="text"
                placeholder={exportT("export.licensePlaceholder")}
                value={license}
                onInput={(e) =>
                  setLicense((e.currentTarget as HTMLInputElement).value)
                }
              />
            </label>
          </>
        )}
      </div>

      {error ? (
        <div
          class={`exp-error exp-error-${error.kind}`}
          role="alert"
          data-error-kind={error.kind}
          data-error-code={error.code}
        >
          <span>{formatExportErrorMessage(error)}</span>
          {error.kind === "preflight_stale" && (
            <button
              type="button"
              class="outline-btn small exp-rerun-btn"
              disabled={scanning}
              onClick={() => void executePreflight()}
            >
              {exportT("export.action.rerunPreflight")}
            </button>
          )}
        </div>
      ) : null}

      {statusNote ? (
        <div class="exp-status" role="status">
          {statusNote}
        </div>
      ) : null}

      <div class="exp-actions">
        <button
          type="button"
          class="outline-btn small exp-preflight-btn"
          disabled={scanning || exporting}
          onClick={() => void executePreflight()}
        >
          {scanning
            ? exportT("export.action.preflighting")
            : preflight
              ? exportT("export.action.rerunPreflight")
              : exportT("export.action.preflight")}
        </button>
        <button
          type="button"
          class="outline-btn small exp-save-btn"
          disabled={!preflight || hasBlocker || scanning || exporting}
          onClick={() => void handleSaveRecord()}
        >
          {exportT("export.action.createRecord")}
        </button>
        <button
          type="button"
          class="primary-btn small exp-export-btn"
          disabled={!preflight || hasBlocker || scanning || exporting}
          onClick={() => void handleExport()}
        >
          {exporting
            ? exportT("export.action.exporting")
            : exportT("export.action.export")}
        </button>
      </div>

      {preflight ? (
        <section class="exp-preflight" data-preflight-sha={preflight.preflight_sha256}>
          <h4>{exportT("export.preflight.title")}</h4>
          <p class="exp-sha">
            {exportT("export.preflight.sha", preflight.preflight_sha256.slice(0, 12))}
          </p>

          {leaveOut.length > 0 && (
            <div class="exp-left-out">
              {leaveOut.map((file) => (
                <button
                  key={file}
                  type="button"
                  class="outline-btn small"
                  onClick={() => toggleLeaveOut(file)}
                >
                  {exportT("export.action.includeBack")}: {file}
                </button>
              ))}
            </div>
          )}

          {preflight.hits.length === 0 ? (
            <p class="exp-clean">{exportT("export.preflight.clean")}</p>
          ) : (
            <div class="exp-hits">
              <h5>{exportT("export.preflight.hitsTitle", preflight.hits.length)}</h5>
              {preflight.hits.map((hit) => {
                const key = keepKey(hit);
                const isKept = kept.has(key);
                const isBlock = hit.action === "block";
                return (
                  <div
                    key={key}
                    class={`exp-hit exp-hit-${hit.action}`}
                    data-file={hit.file}
                    data-action={hit.action}
                  >
                    <div class="exp-hit-head">
                      <span class="exp-chip">{hit.rule}</span>
                      <span class="exp-chip">
                        {exportT(`export.preflight.action.${hit.action}`)}
                      </span>
                      <span class="exp-hit-file">{hit.file}</span>
                      {isKept && (
                        <span class="exp-chip">{exportT("export.preflight.kept")}</span>
                      )}
                    </div>
                    <code class="exp-hit-preview">{hit.preview}</code>
                    <div class="exp-hit-actions">
                      <button
                        type="button"
                        class="outline-btn small exp-leave-out-btn"
                        disabled={scanning}
                        onClick={() => toggleLeaveOut(hit.file)}
                      >
                        {leaveOut.includes(hit.file)
                          ? exportT("export.action.includeBack")
                          : exportT("export.action.leaveOut")}
                      </button>
                      {!isBlock && (
                        <button
                          type="button"
                          class="outline-btn small exp-keep-btn"
                          disabled={scanning}
                          onClick={() => toggleKeep(hit)}
                        >
                          {isKept
                            ? exportT("export.action.unkeep")
                            : exportT("export.action.keep")}
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {preflight.open_findings.length > 0 && (
            <div class="exp-open-findings">
              <h5>
                {exportT(
                  "export.preflight.openFindingsTitle",
                  preflight.open_findings.length,
                )}
              </h5>
              <ul>
                {preflight.open_findings.map((f) => (
                  <li key={f.id}>
                    [{f.severity}] {f.rule}: {f.problem}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {preflight.not_scanned.length > 0 && (
            <div class="exp-not-scanned">
              <h5>
                {exportT(
                  "export.preflight.notScannedTitle",
                  preflight.not_scanned.length,
                )}
              </h5>
              <p>{preflight.not_scanned.join(", ")}</p>
            </div>
          )}
        </section>
      ) : null}

      <section class="exp-history">
        <h4>{exportT("export.history.title")}</h4>
        {history.length === 0 ? (
          <p class="exp-empty">{exportT("export.history.empty")}</p>
        ) : (
          <ul class="exp-history-list">
            {history.map((row) => (
              <li key={row.id} class="exp-history-row" data-export-id={row.id}>
                <span>
                  {row.format.toUpperCase()} · {row.size} B
                </span>
                <button
                  type="button"
                  class="outline-btn small exp-download-btn"
                  onClick={() => void handleDownloadHistory(row)}
                >
                  {exportT("export.action.download")}
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
