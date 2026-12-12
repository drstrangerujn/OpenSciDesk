import { Component, type ComponentChildren } from "preact";
import { useEffect } from "preact/hooks";
import { useProductUpdateChecks } from "../../features/customize/product-update";
import { ReviewStyleTab } from "../../features/osd/ReviewStyleTab";
import { LANG, languageRevision, t } from "../../i18n";
import { closeCust, custTab } from "../../features/customize/actions";
import {
  backdropClicked,
  followCustomizeDom,
  installCustomizeEscape,
  notePress,
  onCustomizeKeydown,
} from "../../features/customize/dismiss";
import {
  CUST_LOAD_TIMEOUT_MS,
  markCustomizeTimedOut,
} from "../../features/customize/load";
import {
  customizeExpertMode,
  customizeGeneration,
  customizeLoad,
  customizeOpen,
  customizeTab,
  setCustomizeExpertMode,
} from "../../features/customize/state";
import {
  EXPERT_ONLY_TABS,
  SIMPLE_CUST_TABS,
  type CustTab,
} from "../../features/customize/tabs";
import { plainCopy } from "../../features/osd/plain-copy";
import { Icon } from "./icons";
import { GeneralTab } from "./GeneralTab";
import { SkillsTab } from "./SkillsTab";
import { SpecialistsTab } from "./SpecialistsTab";
import { ConnectorsTab } from "./ConnectorsTab";
import { ComputeTab } from "./ComputeTab";
import { PermissionsTab } from "./PermissionsTab";
import { NetworkTab } from "./NetworkTab";
import { MemoryTab } from "./MemoryTab";
import { ModelsTab } from "./ModelsTab";
import { NestedEditor } from "./NestedEditor";
import "./customize.css";

class TabErrorBoundary extends Component<
  { tab: CustTab; children: ComponentChildren },
  { error: string | null }
> {
  override state = { error: null as string | null };
  static override getDerivedStateFromError(error: Error) {
    return { error: error?.message || "Render failed" };
  }
  override render() {
    if (this.state.error) {
      return (
        <div class="cust-load-status" role="alert">
          <div class="timeline-error">{this.state.error}</div>
          <div class="form-actions">
            <button
              type="button"
              class="outline-btn small"
              onClick={() => {
                this.setState({ error: null });
                custTab(this.props.tab);
              }}
            >
              {t("common.retry")}
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

function ActiveTab({ expert }: { expert: boolean }) {
  switch (customizeTab.value) {
    case "general":
      return <GeneralTab expert={expert} />;
    case "skills":
      return <SkillsTab />;
    case "specialists":
      return <SpecialistsTab />;
    case "connectors":
      return <ConnectorsTab expert={expert} />;
    case "compute":
      return <ComputeTab expert={expert} />;
    case "permissions":
      return <PermissionsTab />;
    case "network":
      return <NetworkTab />;
    case "memory":
      return <MemoryTab />;
    case "models":
      return <ModelsTab expert={expert} />;
    case "review":
      return <ReviewStyleTab expert={expert} />;
  }
}

/**
 * `#cust-content`. The only part of the modal that follows the load state
 * (`aria-busy`); Customize itself does not read it, so a load settling does
 * not re-render the tab below.
 */
function Content({ open, children }: { open: boolean; children: ComponentChildren }) {
  const load = customizeLoad.value;
  const busy = open && load.generation === customizeGeneration.value && load.state === "loading";
  return (
    <div id="cust-content" class="cust-content" role="tabpanel" aria-busy={busy ? "true" : "false"}>
      {children}
    </div>
  );
}

/**
 * The bounded-load annotation above the tab body. "Loading…" while the tab's
 * first fetch is pending; after CUST_LOAD_TIMEOUT_MS with no answer, or when
 * the fetch failed, a Retry that reloads the tab (a new generation). The tab
 * body stays mounted underneath: a control the user is already using is
 * annotated, never discarded.
 */
function LoadStatus({ tab, generation }: { tab: CustTab; generation: number }) {
  const load = customizeLoad.value;
  useEffect(() => {
    const timer = setTimeout(() => markCustomizeTimedOut(generation), CUST_LOAD_TIMEOUT_MS);
    return () => clearTimeout(timer);
  }, [generation]);
  if (load.generation !== generation || load.state === "ready") return null;
  if (load.state === "loading") {
    return (
      <div class="cust-load-status" role="status" aria-live="polite">
        {t("common.loading")}
      </div>
    );
  }
  return (
    <div class="cust-load-status" role="alert">
      {load.state === "timeout" && load.error ? (
        <div class="timeline-error">{load.error}</div>
      ) : null}
      <div class="form-actions">
        <button type="button" class="outline-btn small" onClick={() => custTab(tab)}>
          {t("common.retry")}
        </button>
      </div>
    </div>
  );
}

export function Customize() {
  useProductUpdateChecks();
  void languageRevision.value;
  void LANG;
  const open = customizeOpen.value;
  const tab = customizeTab.value;
  const gen = customizeGeneration.value;
  const expert = customizeExpertMode.value;
  const simpleTabs = SIMPLE_CUST_TABS;
  const expertTabs = expert ? EXPERT_ONLY_TABS : [];

  useEffect(() => {
    installCustomizeEscape();
    document.addEventListener("keydown", onCustomizeKeydown);
    const modal = document.getElementById("cust");
    const unfollow = modal ? followCustomizeDom(modal) : () => {};
    return () => {
      document.removeEventListener("keydown", onCustomizeKeydown);
      unfollow();
    };
  }, []);

  return (
    <div
      id="cust"
      class={"modal" + (open ? "" : " hidden")}
      role="dialog"
      aria-modal="true"
      aria-label={t("common.settings")}
      onPointerDown={notePress}
      onClick={(e) => {
        if (backdropClicked(e)) closeCust();
      }}
    >
      <div class="modal-box cust-box">
        <div class="modal-head">
          <span data-i18n="common.settings">{t("common.settings")}</span>
          <button
            id="cust-close"
            class="icon-ghost"
            data-icon="x"
            data-icon-size="16"
            aria-label="Close"
            type="button"
            onClick={() => closeCust()}
          >
            <Icon name="x" size={16} />
          </button>
        </div>
        <div class="cust-body">
          <nav class="cust-tabs" role="tablist" aria-label="Settings sections">
            <div id="cust-mode-switch" class="cust-mode-switch">
              <div class="cust-mode-seg" role="group" aria-label="Settings mode">
                <button
                  type="button"
                  data-cust-mode="simple"
                  class={"cust-mode-btn" + (!expert ? " active" : "")}
                  aria-pressed={!expert ? "true" : "false"}
                  onClick={() => setCustomizeExpertMode(false)}
                >
                  {plainCopy("settings.mode.simple")}
                </button>
                <button
                  type="button"
                  data-cust-mode="expert"
                  class={"cust-mode-btn" + (expert ? " active" : "")}
                  aria-pressed={expert ? "true" : "false"}
                  onClick={() => setCustomizeExpertMode(true)}
                >
                  {plainCopy("settings.mode.expert")}
                </button>
              </div>
            </div>
            {simpleTabs.map((id) => (
              <button
                key={id}
                type="button"
                class={"cust-tab" + (id === tab ? " active" : "")}
                data-tab={id}
                role="tab"
                aria-selected={id === tab ? "true" : "false"}
                onClick={() => custTab(id)}
              >
                {plainCopy(`settings.tab.${id}`)}
              </button>
            ))}
            {expertTabs.length ? (
              <div class="cust-tabs-divider">{plainCopy("settings.mode.advancedDivider")}</div>
            ) : null}
            {expertTabs.map((id) => (
              <button
                key={id}
                type="button"
                class={"cust-tab" + (id === tab ? " active" : "")}
                data-tab={id}
                role="tab"
                aria-selected={id === tab ? "true" : "false"}
                onClick={() => custTab(id)}
              >
                {plainCopy(`settings.tab.${id}`)}
              </button>
            ))}
          </nav>
          <Content open={open}>
            {open ? <LoadStatus key={`status-${gen}`} tab={tab} generation={gen} /> : null}
            {open ? (
              <TabErrorBoundary key={`eb-${gen}`} tab={tab}>
                <ActiveTab key={gen} expert={expert} />
              </TabErrorBoundary>
            ) : null}
          </Content>
        </div>
        <NestedEditor />
      </div>
    </div>
  );
}
