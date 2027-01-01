import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { LANG, t } from "../../i18n/runtime";
import { projects } from "../../stores/session";
import { osd } from "../../api/v2Client";
import { apiErrorText } from "../../features/sessions/api";
import { binds } from "../../features/sessions/binds";
import { bytes, callWindow } from "../../features/artifacts/api";
import { AnimatedNumber } from "../../features/motion/AnimatedNumber";
import { dashT } from "./copy";

type ActivityFile = {
  id?: string;
  artifact_id?: string;
  filename?: string | null;
  size_bytes?: number | null;
  created_at?: string | null;
  [key: string]: unknown;
};

function activityTimestampMs(value: unknown): number | null {
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return null;
    return value >= 1e12 ? value : value * 1000;
  }
  if (typeof value === "string") {
    const raw = value.trim();
    if (!raw) return null;
    if (/^-?\d+(\.\d+)?$/.test(raw)) return activityTimestampMs(Number(raw));
    const parsed = Date.parse(raw);
    return Number.isNaN(parsed) ? null : parsed;
  }
  return null;
}

function activityClock(ms: number): string {
  const d = new Date(ms);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

export const ALL_PROJECTS_SCOPE = "__all__";
const HEATMAP_WEEKS = 52;
const HEAT_ACCENT_STORAGE_KEY = "osd-heat-accent";

export type HeatSwatchId = "emerald" | "cobalt" | "amber" | "rose";

export const HEAT_SWATCHES: ReadonlyArray<{
  id: HeatSwatchId;
  swatchColor: string;
  cssAccent: string;
  labelZh: string;
  labelEn: string;
}> = [
  { id: "emerald", swatchColor: "#10b981", cssAccent: "#10b981", labelZh: "翠绿", labelEn: "Emerald" },
  { id: "cobalt", swatchColor: "#2563eb", cssAccent: "var(--osd-cobalt, #1d4ed8)", labelZh: "主题蓝", labelEn: "Theme blue" },
  { id: "amber", swatchColor: "#f59e0b", cssAccent: "#f59e0b", labelZh: "琥珀", labelEn: "Amber" },
  { id: "rose", swatchColor: "#ec4899", cssAccent: "#ec4899", labelZh: "玫红", labelEn: "Rose" },
];

function readSavedAccent(): HeatSwatchId {
  try {
    const saved =
      typeof localStorage !== "undefined" ? localStorage.getItem(HEAT_ACCENT_STORAGE_KEY) : null;
    if (saved && HEAT_SWATCHES.some((s) => s.id === saved)) return saved as HeatSwatchId;
  } catch {
    // Ignore restricted storage in private browsing or tests.
  }
  return "emerald";
}

function saveAccent(id: HeatSwatchId): void {
  try {
    if (typeof localStorage !== "undefined") localStorage.setItem(HEAT_ACCENT_STORAGE_KEY, id);
  } catch {
    // Ignore storage failures.
  }
}

export type HeatmapDayBucket = {
  total: number;
  messages: number;
  steps: number;
  artifacts: number;
  actions: number;
};

export type HeatmapSummary = {
  total_count: number;
  total_messages: number;
  total_steps: number;
  total_artifacts: number;
  total_actions: number;
  active_days: number;
  longest_streak: number;
  current_streak: number;
  peak_day?: { day: string; count: number } | null;
};

export type TopProjectRank = {
  project_id: string;
  name: string;
  total: number;
  messages: number;
  steps: number;
  artifacts: number;
  actions: number;
  sessions: number;
  pct: number;
};

export type HeatmapPayload = {
  ok?: boolean;
  scope?: string;
  weeks?: number;
  start_day?: string;
  end_day?: string;
  summary?: HeatmapSummary;
  days?: Record<string, HeatmapDayBucket>;
  top_projects?: TopProjectRank[];
};

export type DaySessionRow = {
  root_frame_id: string;
  project_id: string;
  project_name?: string;
  session_name?: string;
  status?: string;
  messages: number;
  steps: number;
  actions: number;
  total: number;
  last_at?: string | null;
};

type DayDetailState =
  | { status: "idle" }
  | { status: "loading"; scope: string; day: string }
  | { status: "ready"; scope: string; day: string; sessions: DaySessionRow[]; files: ActivityFile[] }
  | { status: "error"; scope: string; day: string; error: string };

type ReadState =
  | { status: "loading"; scope: string }
  | { status: "ready"; scope: string; data: HeatmapPayload }
  | { status: "error"; scope: string; error: string };

type GridCell = {
  day: string;
  bucket: HeatmapDayBucket;
  level: number;
};

type GridWeek = {
  colIndex: number;
  monthNum: number | null;
  days: GridCell[];
};

function pidOf(p: { project_id?: string; id?: string }): string {
  return String(p.project_id || p.id || "");
}

function formatCount(value: number | null | undefined): string {
  const num = Number(value ?? 0);
  return Number.isFinite(num) ? Math.round(num).toLocaleString("en-US") : "0";
}

/** Deterministic, locale-aware day label without pulling a formatter polyfill. */
export function dayLabel(day: string): string {
  const [y, m, d] = day.split("-").map(Number) as [number, number, number];
  if (!y || !m || !d) return day;
  if (LANG === "zh") return `${y}年${m}月${d}日`;
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${months[m - 1]} ${d}, ${y}`;
}

function monthShortLabel(month1Based: number): string {
  if (LANG === "zh") return `${month1Based}月`;
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return months[(month1Based - 1) % 12] || String(month1Based);
}

function parseIsoNoon(day: string): Date | null {
  const parts = day.split("-").map(Number);
  if (parts.length !== 3 || !parts[0] || !parts[1] || !parts[2]) return null;
  return new Date(parts[0], parts[1] - 1, parts[2], 12, 0, 0, 0);
}

function formatIsoDay(d: Date): string {
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}

function computeCutoffs(days: Record<string, HeatmapDayBucket>): [number, number, number] {
  const vals = Object.values(days)
    .map((d) => Number(d?.total || 0))
    .filter((v) => v > 0)
    .sort((a, b) => a - b);
  if (!vals.length) return [1, 2, 3];
  const at = (q: number) => vals[Math.min(vals.length - 1, Math.floor((vals.length - 1) * q))]!;
  const c1 = at(0.25);
  const c2 = Math.max(c1 + 1, at(0.55));
  const c3 = Math.max(c2 + 1, at(0.8));
  return [c1, c2, c3];
}

function heatLevel(count: number, cutoffs: [number, number, number]): number {
  if (count <= 0) return 0;
  if (count <= cutoffs[0]) return 1;
  if (count <= cutoffs[1]) return 2;
  if (count <= cutoffs[2]) return 3;
  return 4;
}

const EMPTY_BUCKET: HeatmapDayBucket = {
  total: 0,
  messages: 0,
  steps: 0,
  artifacts: 0,
  actions: 0,
};

function buildCalendarWeeks(data: HeatmapPayload): GridWeek[] {
  const start = data.start_day ? parseIsoNoon(data.start_day) : null;
  const end = data.end_day ? parseIsoNoon(data.end_day) : null;
  if (!start || !end || start.getTime() > end.getTime()) return [];

  const daysMap = data.days || {};
  const cutoffs = computeCutoffs(daysMap);
  const weeks: GridWeek[] = [];
  const cursor = new Date(start.getTime());
  let lastLabeledCol = -10;
  let lastMonth = -1;

  while (cursor.getTime() <= end.getTime()) {
    const colIndex = weeks.length;
    const weekCells: GridCell[] = [];
    let firstMonthChangeInCol: number | null = null;
    for (let dow = 0; dow < 7; dow++) {
      const iso = formatIsoDay(cursor);
      const month = cursor.getMonth() + 1;
      if (colIndex === 0 && dow === 0) {
        lastMonth = month;
        firstMonthChangeInCol = month;
      } else if (month !== lastMonth) {
        lastMonth = month;
        if (firstMonthChangeInCol === null) firstMonthChangeInCol = month;
      }
      const bucket = daysMap[iso] || EMPTY_BUCKET;
      weekCells.push({
        day: iso,
        bucket,
        level: heatLevel(bucket.total, cutoffs),
      });
      cursor.setDate(cursor.getDate() + 1);
    }
    let monthNum: number | null = null;
    if (firstMonthChangeInCol !== null && colIndex - lastLabeledCol >= 3) {
      monthNum = firstMonthChangeInCol;
      lastLabeledCol = colIndex;
    }
    weeks.push({ colIndex, monthNum, days: weekCells });
  }
  return weeks;
}

/**
 * Full-width 52-week dashboard contribution strip modeled on Veloce UI
 * `CommitHeatDrawer`: aggregates all visible projects by default, supports
 * per-project filtering, live hover readout & cell magnification, selectable
 * heat swatches, a spring-animated Top Projects ranking drawer, and day
 * drill-down into real sessions and files.
 */
export function DashActivity() {
  const rows = projects.value as Array<{ project_id?: string; id?: string; name?: string }>;
  const [scope, setScope] = useState<string>(ALL_PROJECTS_SCOPE);
  const [accentId, setAccentId] = useState<HeatSwatchId>(readSavedAccent);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [hoveredCell, setHoveredCell] = useState<GridCell | null>(null);
  const [read, setRead] = useState<ReadState>({ status: "loading", scope: ALL_PROJECTS_SCOPE });
  const [selectedDay, setSelectedDay] = useState<string | null>(null);
  const [dayDetail, setDayDetail] = useState<DayDetailState>({ status: "idle" });
  const [visibleTick, setVisibleTick] = useState(0);
  const [revision, setRevision] = useState(0);
  const section = useRef<HTMLElement | null>(null);

  const effectiveScope =
    scope === ALL_PROJECTS_SCOPE || rows.some((p) => pidOf(p) === scope)
      ? scope
      : ALL_PROJECTS_SCOPE;
  const apiProjectParam = effectiveScope === ALL_PROJECTS_SCOPE ? "all" : effectiveScope;

  const readForScope: ReadState =
    read.scope === effectiveScope ? read : { status: "loading", scope: effectiveScope };

  useEffect(() => {
    const node = section.current;
    if (!node) return;
    if (typeof IntersectionObserver !== "function") {
      setVisibleTick(1);
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          observer.disconnect();
          setVisibleTick(1);
        }
      },
      { threshold: 0 },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    if (!visibleTick) return;
    const currentScope = effectiveScope;
    const queryPid = currentScope === ALL_PROJECTS_SCOPE ? "all" : encodeURIComponent(currentScope);
    let alive = true;
    setRead({ status: "loading", scope: currentScope });
    osd(`/osd/activity/heatmap?project_id=${queryPid}&weeks=${HEATMAP_WEEKS}`)
      .then((res) => {
        if (!alive) return;
        setRead({
          status: "ready",
          scope: currentScope,
          data: (res.data || {}) as HeatmapPayload,
        });
      })
      .catch((error: unknown) => {
        if (alive) setRead({ status: "error", scope: currentScope, error: apiErrorText(error) });
      });
    return () => {
      alive = false;
    };
  }, [effectiveScope, visibleTick, revision]);

  useEffect(() => {
    setSelectedDay(null);
    setHoveredCell(null);
    setDayDetail({ status: "idle" });
  }, [effectiveScope]);

  useEffect(() => {
    if (!selectedDay) {
      setDayDetail({ status: "idle" });
      return;
    }
    const currentScope = effectiveScope;
    const forDay = selectedDay;
    const queryPid = currentScope === ALL_PROJECTS_SCOPE ? "all" : encodeURIComponent(currentScope);
    let alive = true;
    setDayDetail({ status: "loading", scope: currentScope, day: forDay });
    osd(`/osd/activity/day?date=${encodeURIComponent(forDay)}&project_id=${queryPid}`)
      .then((res) => {
        if (!alive) return;
        const rec = (res.data || {}) as { sessions?: DaySessionRow[]; files?: ActivityFile[] };
        setDayDetail({
          status: "ready",
          scope: currentScope,
          day: forDay,
          sessions: Array.isArray(rec.sessions) ? rec.sessions : [],
          files: Array.isArray(rec.files) ? rec.files : [],
        });
      })
      .catch((error: unknown) => {
        if (alive) {
          setDayDetail({
            status: "error",
            scope: currentScope,
            day: forDay,
            error: apiErrorText(error),
          });
        }
      });
    return () => {
      alive = false;
    };
  }, [selectedDay, effectiveScope]);

  const weeks = useMemo(
    () => (readForScope.status === "ready" ? buildCalendarWeeks(readForScope.data) : []),
    [readForScope],
  );

  const summary = readForScope.status === "ready" ? readForScope.data.summary : undefined;
  const topProjects =
    readForScope.status === "ready" && Array.isArray(readForScope.data.top_projects)
      ? readForScope.data.top_projects
      : [];
  const hasActivity = (summary?.total_count ?? 0) > 0 && weeks.length > 0;

  const activeSwatch = HEAT_SWATCHES.find((s) => s.id === accentId) ?? HEAT_SWATCHES[0]!;
  const weekdayLabels = LANG === "zh" ? ["一", "", "三", "", "五", "", ""] : ["Mon", "", "Wed", "", "Fri", "", ""];

  const dayDetailFor =
    dayDetail.status !== "idle" &&
    dayDetail.scope === effectiveScope &&
    dayDetail.day === selectedDay
      ? dayDetail
      : null;

  const onPickScope = (event: Event) => {
    setScope((event.target as HTMLSelectElement).value);
    setSelectedDay(null);
  };

  const onPickSwatch = (id: HeatSwatchId) => {
    setAccentId(id);
    saveAccent(id);
  };

  const hoverBreakdownText = (cell: GridCell): string => {
    const b = cell.bucket;
    if (b.total <= 0) return dashT("dash.activity.hoverEmpty", dayLabel(cell.day));
    const head = dashT("dash.activity.hoverDetail", dayLabel(cell.day), formatCount(b.total));
    const parts = dashT(
      "dash.activity.hoverBreakdown",
      formatCount(b.messages),
      formatCount(b.steps),
      formatCount(b.artifacts),
    );
    return `${head} (${parts})`;
  };

  return (
    <section
      id="dash-activity"
      ref={section}
      aria-label={dashT("dash.activity.title")}
      style={{ "--heat-accent": activeSwatch.cssAccent } as Record<string, string>}
    >
      <div class="dash-activity-head">
        <div class="col-title">
          <span>{dashT("dash.activity.title")}</span>
        </div>
        <div class="dash-activity-controls">
          <div class="dash-heat-swatches" role="group" aria-label={dashT("dash.activity.swatchLabel")}>
            {HEAT_SWATCHES.map((sw) => {
              const title = LANG === "zh" ? sw.labelZh : sw.labelEn;
              return (
                <button
                  key={sw.id}
                  type="button"
                  class={"dash-heat-swatch" + (accentId === sw.id ? " is-active" : "")}
                  style={{ "--swatch-color": sw.swatchColor } as Record<string, string>}
                  aria-label={title}
                  aria-pressed={accentId === sw.id}
                  title={title}
                  onClick={() => onPickSwatch(sw.id)}
                />
              );
            })}
          </div>
          <select
            class="dash-activity-select"
            aria-label={dashT("dash.activity.select")}
            value={effectiveScope}
            onChange={onPickScope}
          >
            <option value={ALL_PROJECTS_SCOPE}>{dashT("dash.activity.allProjects")}</option>
            {rows.map((p) => (
              <option key={pidOf(p)} value={pidOf(p)}>
                {p.name || t("dash.project.untitled")}
              </option>
            ))}
          </select>
          <button
            class="icon-ghost"
            type="button"
            aria-label={dashT("dash.activity.retry")}
            title={dashT("dash.activity.retry")}
            onClick={() => setRevision((v) => v + 1)}
          >
            <span class="ic" data-icon="refresh" data-icon-size="16" />
          </button>
        </div>
      </div>

      <div class="dash-card dash-activity-card">
        {readForScope.status === "loading" && <div class="dash-empty">{t("common.loading")}</div>}
        {readForScope.status === "error" && (
          <div class="dash-empty" role="alert">
            {dashT("dash.activity.unavailable")}
            {readForScope.error ? <div class="dash-activity-err">{readForScope.error}</div> : null}
          </div>
        )}
        {readForScope.status === "ready" && !hasActivity && (
          <div class="dash-empty">{dashT("dash.activity.empty")}</div>
        )}
        {readForScope.status === "ready" && hasActivity && summary && (
          <div class="dash-activity-body">
            <div class="dash-heat-bar">
              <div class="dash-heat-stats">
                <span class="dash-heat-total">
                  <AnimatedNumber value={summary.total_count} grouped />
                  <span class="dash-heat-unit">{dashT("dash.activity.totalUnit")}</span>
                </span>
                <span class="dash-heat-chip">{dashT("dash.activity.activeDays", summary.active_days)}</span>
                {summary.longest_streak > 1 && (
                  <span class="dash-heat-chip">
                    {dashT("dash.activity.longestStreak", summary.longest_streak)}
                  </span>
                )}
                <span class="dash-heat-chip">
                  {dashT("dash.activity.artifactsTotal", formatCount(summary.total_artifacts))}
                </span>
              </div>
              <div class="dash-heat-readout" aria-live="polite">
                {hoveredCell ? hoverBreakdownText(hoveredCell) : dashT("dash.activity.hoverPrompt")}
              </div>
            </div>

            <div class="dash-heat-shell">
              <div class="dash-heat-scroll">
                <div
                  class="dash-heat-months"
                  style={{ "--heat-weeks": weeks.length } as Record<string, number>}
                  aria-hidden="true"
                >
                  {weeks.map((week) => (
                    <span key={week.colIndex} class="dash-heat-month">
                      {week.monthNum != null ? monthShortLabel(week.monthNum) : ""}
                    </span>
                  ))}
                </div>
                <div class="dash-heat-matrix">
                  <div class="dash-heat-weekdays" aria-hidden="true">
                    {weekdayLabels.map((lbl, idx) => (
                      <span key={idx}>{lbl}</span>
                    ))}
                  </div>
                  <div
                    class="dash-heat-grid"
                    role="group"
                    aria-label={dashT("dash.activity.title")}
                    style={{ "--heat-weeks": weeks.length } as Record<string, number>}
                    onMouseLeave={() => setHoveredCell(null)}
                    onPointerLeave={() => setHoveredCell(null)}
                  >
                    {weeks.map((week) => (
                      <div
                        class="dash-heat-col"
                        key={week.colIndex}
                        style={{ "--col-idx": week.colIndex } as Record<string, number>}
                      >
                        {week.days.map((cell) =>
                          cell.bucket.total > 0 ? (
                            <button
                              key={cell.day}
                              type="button"
                              class={"dash-heat-cell" + (selectedDay === cell.day ? " on" : "")}
                              data-level={cell.level}
                              aria-label={dashT("dash.activity.cellAria", dayLabel(cell.day), formatCount(cell.bucket.total))}
                              aria-pressed={selectedDay === cell.day}
                              title={hoverBreakdownText(cell)}
                              onMouseEnter={() => setHoveredCell(cell)}
                              onPointerEnter={() => setHoveredCell(cell)}
                              onFocus={() => setHoveredCell(cell)}
                              onClick={() => setSelectedDay(selectedDay === cell.day ? null : cell.day)}
                            />
                          ) : (
                            <span
                              key={cell.day}
                              class="dash-heat-cell"
                              data-level="0"
                              aria-hidden="true"
                              onMouseEnter={() => setHoveredCell(cell)}
                              onPointerEnter={() => setHoveredCell(cell)}
                            />
                          ),
                        )}
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            </div>

            <div class="dash-heat-foot">
              <span class="dash-heat-span">
                {readForScope.data.start_day ? dayLabel(readForScope.data.start_day) : ""} –{" "}
                {readForScope.data.end_day ? dayLabel(readForScope.data.end_day) : ""}
              </span>
              <span class="dash-heat-legend" aria-hidden="true">
                <span>{dashT("dash.activity.less")}</span>
                {[0, 1, 2, 3, 4].map((lvl) => (
                  <span key={lvl} class="dash-heat-legend-cell" data-level={lvl} />
                ))}
                <span>{dashT("dash.activity.more")}</span>
              </span>
            </div>

            {selectedDay && (
              <div class="dash-activity-day">
                <div class="dash-activity-day-head">
                  <strong>{dayLabel(selectedDay)}</strong>
                  {dayDetailFor?.status === "ready" && (
                    <span>
                      {dashT("dash.activity.sessionsHead")}: {dayDetailFor.sessions.length}
                    </span>
                  )}
                  <button
                    class="icon-ghost"
                    type="button"
                    aria-label="Close"
                    onClick={() => setSelectedDay(null)}
                  >
                    <span class="ic" data-icon="x" data-icon-size="14" />
                  </button>
                </div>

                {dayDetailFor?.status === "loading" && (
                  <div class="dash-activity-empty-inline">{t("common.loading")}</div>
                )}
                {dayDetailFor?.status === "error" && (
                  <div class="dash-activity-empty-inline" role="alert">
                    {dayDetailFor.error}
                  </div>
                )}
                {dayDetailFor?.status === "ready" && (
                  <>
                    {dayDetailFor.sessions.length ? (
                      <ul class="dash-activity-list">
                        {dayDetailFor.sessions.map((s) => (
                          <li key={s.root_frame_id}>
                            <button
                              type="button"
                              class="dash-activity-event"
                              title={dashT("dash.activity.openTip")}
                              onClick={() => {
                                if (s.root_frame_id) {
                                  void binds.openConversation(s.root_frame_id, s.project_id, {
                                    initialTitle: s.session_name || undefined,
                                    parallelDirectory: true,
                                  });
                                }
                              }}
                            >
                              <span class="dash-activity-when">
                                {(() => {
                                  const ms = activityTimestampMs(s.last_at);
                                  return ms != null ? activityClock(ms) : "";
                                })()}
                              </span>
                              <span class="dash-activity-what">
                                {s.session_name || t("session.untitled")}
                                <em>{formatCount(s.total)}</em>
                              </span>
                              {apiProjectParam === "all" && s.project_name ? (
                                <span class="dash-activity-session">{s.project_name}</span>
                              ) : null}
                            </button>
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <div class="dash-activity-empty-inline">{dashT("dash.activity.daySessionsEmpty")}</div>
                    )}

                    <div class="dash-activity-day-head dash-activity-subhead">
                      <strong>{dashT("dash.activity.filesHead")}</strong>
                    </div>
                    {dayDetailFor.files.length ? (
                      <ul class="dash-activity-list">
                        {dayDetailFor.files.map((f) => {
                          const ms = activityTimestampMs(f.created_at);
                          return (
                            <li key={String(f.id || f.artifact_id)}>
                              <button
                                type="button"
                                class="dash-activity-event"
                                onClick={() => callWindow("openViewer", f)}
                              >
                                <span class="dash-activity-when">{ms != null ? activityClock(ms) : ""}</span>
                                <span class="dash-activity-what">{f.filename || dashT("dash.folder.file")}</span>
                                <span class="dash-activity-session">{bytes(f.size_bytes)}</span>
                              </button>
                            </li>
                          );
                        })}
                      </ul>
                    ) : (
                      <div class="dash-activity-empty-inline">{dashT("dash.activity.filesEmpty")}</div>
                    )}
                  </>
                )}
              </div>
            )}
          </div>
        )}

        {readForScope.status === "ready" && topProjects.length > 0 && (
          <div class="dash-heat-drawer">
            <button
              type="button"
              class="dash-heat-drawer-toggle"
              aria-expanded={drawerOpen}
              onClick={() => setDrawerOpen((v) => !v)}
            >
              <span>
                {dashT("dash.activity.rankingTitle")} (Top {topProjects.length})
              </span>
              <span class="dash-heat-drawer-trail">
                {!drawerOpen && topProjects[0] ? (
                  <span class="dash-heat-drawer-peek">
                    #1 {topProjects[0].name} · {dashT("dash.activity.rankingCount", formatCount(topProjects[0].total))}
                  </span>
                ) : null}
                <span class={"dash-heat-chev" + (drawerOpen ? " is-open" : "")} aria-hidden="true">
                  ▾
                </span>
              </span>
            </button>
            <div class="dash-heat-expand" data-open={drawerOpen ? "true" : "false"}>
              <div class="dash-heat-expand-inner">
                <div class="dash-heat-rank-list">
                  {topProjects.map((proj, idx) => {
                    const isSelected = effectiveScope === proj.project_id;
                    return (
                      <button
                        key={proj.project_id}
                        type="button"
                        class={"dash-heat-rank-row" + (isSelected ? " is-selected" : "")}
                        title={dashT("dash.activity.rankingFilterTip")}
                        onClick={() =>
                          setScope(isSelected ? ALL_PROJECTS_SCOPE : proj.project_id)
                        }
                      >
                        <div class="dash-heat-rank-meta">
                          <span class="dash-heat-rank-name">
                            <span class="dash-heat-rank-num">{String(idx + 1).padStart(2, "0")}</span>
                            <span>{proj.name}</span>
                          </span>
                          <span class="dash-heat-rank-val">
                            {dashT("dash.activity.rankingCount", formatCount(proj.total))}
                          </span>
                        </div>
                        <div class="dash-heat-rank-track">
                          <div
                            class="dash-heat-rank-fill"
                            style={{ width: drawerOpen ? `${proj.pct}%` : "0%" }}
                          />
                        </div>
                      </button>
                    );
                  })}
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
