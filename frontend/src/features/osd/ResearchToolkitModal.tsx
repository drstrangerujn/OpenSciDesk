import type { ComponentChildren } from "preact";
import { useEffect, useRef, useState } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";
import { BibAuditTab } from "./toolkit/BibAuditTab";
import { ChecklistsTab } from "./toolkit/ChecklistsTab";
import {
  COPY,
  TAB_ORDER,
  tabLabel,
  type Copy,
  type LangCode,
  type ToolkitTab,
} from "./toolkit/copy";
import { JournalsTab, useJournals } from "./toolkit/JournalsTab";
import { ReproAuditTab } from "./toolkit/ReproAuditTab";
import { SampleSizeTab } from "./toolkit/SampleSizeTab";
import { StatAdvisorTab } from "./toolkit/StatAdvisorTab";
import { defaultToolkitRequest, type ToolkitRequest } from "./toolkit/useToolkitAction";
import { useCloseGuard } from "./useCloseGuard";

export type { ToolkitTab } from "./toolkit/copy";
export type { ToolkitRequest } from "./toolkit/useToolkitAction";

export interface ResearchToolkitModalProps {
  open: boolean;
  onClose: () => void;
  request?: ToolkitRequest;
  lang?: "zh" | "en";
  initialTab?: ToolkitTab;
}

let modalSequence = 0;

function useModalBaseId(prefix: string): string {
  const ref = useRef<string | null>(null);
  if (ref.current === null) {
    modalSequence += 1;
    ref.current = `${prefix}-${modalSequence}`;
  }
  return ref.current;
}

export function ResearchToolkitModal({
  open,
  onClose,
  request: requestProp,
  lang: langProp,
  initialTab = "sample_size",
}: ResearchToolkitModalProps) {
  void languageRevision.value;
  const lang: LangCode = langProp ?? (LANG === "en" ? "en" : "zh");
  const c: Copy = COPY[lang];
  const request = requestProp ?? defaultToolkitRequest;
  const dialogRef = useRef<HTMLDialogElement>(null);
  const guard = useCloseGuard(onClose, lang);
  const baseId = useModalBaseId("osd-toolkit");
  const titleId = `${baseId}-title`;
  const [activeTab, setActiveTab] = useState<ToolkitTab>(initialTab);
  const journals = useJournals(request, open && activeTab === "journals");
  const visitedTabs = useRef(new Set<ToolkitTab>());

  useEffect(() => {
    const node = dialogRef.current;
    if (!open || !node) return;
    if (typeof node.showModal === "function") node.showModal();
    else node.setAttribute("open", "");
    return () => {
      node.returnValue = "";
      if (typeof node.close === "function") node.close();
      else node.removeAttribute("open");
    };
  }, [open]);

  useEffect(() => {
    if (open) return;
    visitedTabs.current.clear();
    setActiveTab(initialTab);
  }, [open, initialTab]);

  if (!open) return null;

  visitedTabs.current.add(activeTab);

  function handleTabKey(event: KeyboardEvent): void {
    const index = TAB_ORDER.indexOf(activeTab);
    const last = TAB_ORDER.length - 1;
    const target = {
      ArrowRight: index === last ? 0 : index + 1,
      ArrowLeft: index === 0 ? last : index - 1,
      Home: 0,
      End: last,
    }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    const next = TAB_ORDER[target]!;
    setActiveTab(next);
    dialogRef.current?.querySelector<HTMLElement>(`#${baseId}-tab-${next}`)?.focus();
  }

  const tabProps = { request, lang, c, baseId };

  function renderTab(tab: ToolkitTab): ComponentChildren {
    switch (tab) {
      case "sample_size":
        return <SampleSizeTab {...tabProps} />;
      case "stat_advisor":
        return <StatAdvisorTab {...tabProps} />;
      case "journals":
        return <JournalsTab {...tabProps} journals={journals} />;
      case "checklists":
        return <ChecklistsTab {...tabProps} />;
      case "bib_audit":
        return <BibAuditTab {...tabProps} />;
      case "repro":
        return <ReproAuditTab {...tabProps} />;
    }
  }

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      class="osd osd-dialog"
      {...guard.dialogProps}
      onClose={(event) => {
        const node = event.currentTarget;
        void node.returnValue;
        node.returnValue = "";
      }}
    >
      <header class="osd-dialog-head">
        <h2 id={titleId}>{c.title}</h2>
        <button type="button" aria-label={c.close} onClick={() => onClose()}>
          <span aria-hidden="true">×</span>
        </button>
      </header>
      <div class="osd-dialog-body">
        <div class="osd-host-tabs" role="tablist" aria-label={c.tabsAria}>
          {TAB_ORDER.map((tab) => (
            <button
              key={tab}
              type="button"
              role="tab"
              id={`${baseId}-tab-${tab}`}
              aria-selected={activeTab === tab}
              aria-controls={`${baseId}-panel-${tab}`}
              tabindex={activeTab === tab ? 0 : -1}
              onClick={() => setActiveTab(tab)}
              onKeyDown={handleTabKey}
            >
              {tabLabel(tab, c)}
            </button>
          ))}
        </div>

        {TAB_ORDER.map((tab) => (
          <div
            key={tab}
            role="tabpanel"
            id={`${baseId}-panel-${tab}`}
            aria-labelledby={`${baseId}-tab-${tab}`}
            tabindex={0}
            hidden={activeTab !== tab}
          >
            {/* A visited tab stays mounted, so pasted text survives a switch. */}
            {visitedTabs.current.has(tab) && renderTab(tab)}
          </div>
        ))}

        <footer class="osd-actions">
          <button type="button" onClick={() => onClose()}>
            {c.close}
          </button>
        </footer>
      </div>
    </dialog>
  );
}
