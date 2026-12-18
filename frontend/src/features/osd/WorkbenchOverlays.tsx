import { signal } from "@preact/signals";
import { lazy, Suspense } from "preact/compat";
import { loadDashboard } from "../sessions/dashboard";

const ArchiveModal = lazy(() =>
  import("./ArchiveModal").then((m) => ({ default: m.ArchiveModal })),
);
const JobsDrawer = lazy(() =>
  import("./JobsDrawer").then((m) => ({ default: m.JobsDrawer })),
);
const OperonImportDialog = lazy(() =>
  import("./OperonImport").then((m) => ({ default: m.OperonImportDialog })),
);

export const osdOverlay = signal<"archive" | "jobs" | "import" | null>(null);

export function WorkbenchOverlays() {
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
    </Suspense>
  );
}
