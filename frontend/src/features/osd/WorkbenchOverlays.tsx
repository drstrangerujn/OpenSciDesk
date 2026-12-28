import { signal } from "@preact/signals";
import { lazy, Suspense, useEffect, useState } from "preact/compat";
import { currentId, project } from "../../stores/session";
import { loadDashboard } from "../sessions/dashboard";
import { osd } from "./api";
import type { DeliverableExportResult } from "./DeliverableExportModal";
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

export type OsdOverlayKind = "archive" | "jobs" | "import" | "usage" | "deliverable" | null;
export const osdOverlay = signal<OsdOverlayKind>(null);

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

export function WorkbenchOverlays() {
  useEffect(() => {
    const onOpen = (event: Event) => {
      const detail = (event as CustomEvent<OsdOverlayKind>).detail;
      if (detail === "archive" || detail === "jobs" || detail === "import" || detail === "usage" || detail === "deliverable" || detail === null) {
        osdOverlay.value = detail;
      }
    };
    window.addEventListener("osd:overlay", onOpen);
    return () => window.removeEventListener("osd:overlay", onOpen);
  }, []);
  const close = () => { osdOverlay.value = null; };
  const overlay = osdOverlay.value;
  if (!overlay) return null;
  return (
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
    </Suspense>
  );
}
