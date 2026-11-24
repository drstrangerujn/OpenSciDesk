import { useMemo, useState } from "preact/hooks";
import { t } from "../../i18n/runtime";
import { projects } from "../../stores/session";
import { binds } from "../../features/sessions/binds";
import { dashFrames } from "../../features/sessions/dashboard";
import { ago } from "../../features/sessions/dom";
import type { ProjectLike } from "../../features/sessions/load";
import { runningDashboardFrames, type SessionLike } from "../../features/sessions/paging";
import { dashT } from "./copy";

const COMPLETED_STRIP_LIMIT = 3;

function frameTimestamp(f: SessionLike): number {
  const raw = f.updated_at || "";
  const ms = Date.parse(raw);
  return Number.isFinite(ms) ? ms : 0;
}

/**
 * Top dashboard run-activity strip (Plan A): surfaces currently running and
 * recently completed sessions right under the hero so their status is visible
 * at a glance without crowding the project folder deck below.
 */
export function DashRunStrip() {
  const frames = dashFrames.value;
  const projectList = projects.value as ProjectLike[];
  const [pickedTab, setPickedTab] = useState<"running" | "completed" | null>(null);

  const running = useMemo(() => runningDashboardFrames(frames), [frames]);
  const completed = useMemo(
    () =>
      frames
        .filter((f) => !f.running && !!f.id)
        .slice()
        .sort((a, b) => frameTimestamp(b) - frameTimestamp(a))
        .slice(0, COMPLETED_STRIP_LIMIT),
    [frames],
  );

  if (!running.length && !completed.length) return null;

  const activeTab: "running" | "completed" =
    pickedTab ?? (running.length > 0 ? "running" : "completed");
  const visible = activeTab === "running" ? running : completed;

  const projectName = (pid?: string): string => {
    if (!pid) return "";
    const match = projectList.find((p) => (p.project_id || p.id) === pid);
    return match?.name || "";
  };

  const openSession = (f: SessionLike) => {
    if (!f.id) return;
    void binds.openConversation(f.id, f.project_id, {
      initialTitle: f.name || f.task_summary || undefined,
      parallelDirectory: true,
    });
  };

  return (
    <section id="dash-run-strip" class="dash-run-strip" aria-label={dashT("dash.runs.title")}>
      <div class="dash-run-head">
        <div class="dash-run-title">
          <span class={"dash-run-indicator" + (running.length ? " live" : "")} aria-hidden="true" />
          <span>{dashT("dash.runs.title")}</span>
        </div>
        <div class="dash-run-tabs" role="tablist" aria-label={dashT("dash.runs.title")}>
          <button
            type="button"
            role="tab"
            class="dash-run-tab"
            aria-selected={activeTab === "running"}
            onClick={() => setPickedTab("running")}
          >
            <span>{dashT("dash.runs.running")}</span>
            <span class={"dash-run-pill" + (running.length ? " live" : "")}>{running.length}</span>
          </button>
          <button
            type="button"
            role="tab"
            class="dash-run-tab"
            aria-selected={activeTab === "completed"}
            onClick={() => setPickedTab("completed")}
          >
            <span>{dashT("dash.runs.completed")}</span>
            <span class="dash-run-pill">{completed.length}</span>
          </button>
        </div>
      </div>

      {visible.length === 0 ? (
        <div class="dash-run-empty">
          {activeTab === "running" ? dashT("dash.runs.emptyRunning") : dashT("dash.runs.emptyCompleted")}
        </div>
      ) : (
        <div class="dash-run-cards">
          {visible.map((f) => {
            const title = f.name || f.task_summary || t("session.untitled");
            const sub =
              f.task_summary && f.task_summary !== f.name
                ? f.task_summary
                : projectName(f.project_id);
            return (
              <button
                key={String(f.id)}
                type="button"
                class={"dash-run-item" + (f.running ? " is-running" : " is-done")}
                onClick={() => openSession(f)}
              >
                <div class="dash-run-item-top">
                  <span class="dash-run-item-title">{title}</span>
                  {f.running ? (
                    <span class="dash-run-state live">
                      <span class="dash-run-spin" aria-hidden="true" />
                      {t("dash.badge.running")}
                    </span>
                  ) : (
                    <span class="dash-run-state done">{dashT("dash.runs.doneBadge")}</span>
                  )}
                </div>
                <div class="dash-run-item-foot">
                  <span class="dash-run-item-sub">{sub || projectName(f.project_id)}</span>
                  <span class="dash-run-item-when">
                    {f.running ? t("dash.running.activeNow") : ago(f.updated_at)}
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}
