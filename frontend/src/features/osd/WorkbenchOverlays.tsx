import { signal } from "@preact/signals";
import { loadDashboard } from "../sessions/dashboard";
import { ArchiveModal } from "./ArchiveModal";
import { JobsDrawer } from "./JobsDrawer";
import { OperonImportDialog } from "./OperonImport";

export const osdOverlay = signal<"archive" | "jobs" | "import" | null>(null);

export function WorkbenchOverlays() {
  const close = () => { osdOverlay.value = null; };
  switch (osdOverlay.value) {
    case "archive": return <ArchiveModal close={close} />;
    case "jobs": return <JobsDrawer close={close} />;
    case "import": return <OperonImportDialog close={close} onImported={() => { void loadDashboard(); }} />;
    default: return null;
  }
}
