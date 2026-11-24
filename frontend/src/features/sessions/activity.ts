/**
 * Client-side projection of a project's activity onto calendar days.
 *
 * Sources are the two permission-scoped read models the server already
 * publishes — `GET /projects/{pid}/action-timeline` (action-ledger groups,
 * `created_at` in epoch seconds) and `GET /projects/{pid}/artifact-index`
 * (`created_at` as an ISO string, millisecond clock, `visible_to_user_id`
 * applied server-side). Nothing here invents dates: a group whose timestamp
 * cannot be parsed is reported as `unplaced`, and the heatmap window is cut
 * to the project's real first..last activity span — no fabricated weeks
 * around sparse or legacy data.
 */

/** One action-ledger group as `/projects/{pid}/action-timeline` publishes it. */
export type ActivityGroup = {
  group_id?: string;
  root_frame_id?: string;
  ordinal?: number;
  kind?: string;
  title?: string | null;
  status?: string;
  created_at?: number | string | null;
  session?: { root_frame_id?: string; name?: string | null } | null;
  [key: string]: unknown;
};

/** One row as `/projects/{pid}/artifact-index` publishes it. */
export type ActivityFile = {
  id?: string;
  artifact_id?: string;
  filename?: string | null;
  size_bytes?: number | null;
  created_at?: string | null;
  [key: string]: unknown;
};

/**
 * Epoch seconds (the action ledger), epoch milliseconds (the artifact index),
 * or either as a numeric string, resolved to milliseconds. Anything else is
 * unusable and reported, never guessed.
 */
export function activityTimestampMs(value: unknown): number | null {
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

/** Local `YYYY-MM-DD` for a millisecond instant. */
export function activityDayKey(ms: number): string {
  const d = new Date(ms);
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${month}-${day}`;
}

/** Local `HH:MM` for a millisecond instant. */
export function activityClock(ms: number): string {
  const d = new Date(ms);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/** The Monday 00:00 local that starts the week containing `day`. */
function weekStartOfDay(day: string): number {
  const [y, m, d] = day.split("-").map(Number) as [number, number, number];
  const date = new Date(y, (m || 1) - 1, d || 1);
  const shift = (date.getDay() + 6) % 7;
  date.setDate(date.getDate() - shift);
  return date.getTime();
}

export type DayBucket = {
  day: string;
  count: number;
  groups: ActivityGroup[];
};

export type ActivityProjection = {
  /** Only days with real activity; day key → its groups. */
  days: Map<string, DayBucket>;
  firstDay: string | null;
  lastDay: string | null;
  /** Groups placed on a calendar day. */
  count: number;
  /** Groups the payload carried but whose timestamp could not be read. */
  unplaced: number;
  /** The server said the payload was capped (`total_count` > returned). */
  truncated: boolean;
};

export function projectActivityTimeline(
  payload: { groups?: ActivityGroup[]; truncated?: boolean } | null | undefined,
): ActivityProjection {
  const days = new Map<string, DayBucket>();
  const groups = (payload && Array.isArray(payload.groups) ? payload.groups : []) as ActivityGroup[];
  let unplaced = 0;
  for (const group of groups) {
    const ms = activityTimestampMs(group && group.created_at);
    if (ms == null) {
      unplaced++;
      continue;
    }
    const day = activityDayKey(ms);
    const bucket = days.get(day);
    if (bucket) {
      bucket.count++;
      bucket.groups.push(group);
    } else {
      days.set(day, { day, count: 1, groups: [group] });
    }
  }
  const sorted = [...days.keys()].sort();
  return {
    days,
    firstDay: sorted[0] ?? null,
    lastDay: sorted[sorted.length - 1] ?? null,
    count: groups.length - unplaced,
    unplaced,
    truncated: !!(payload && payload.truncated),
  };
}

export const HEATMAP_MAX_WEEKS = 26;
const DAY_MS = 24 * 60 * 60 * 1000;
const WEEK_MS = 7 * DAY_MS;

export type HeatmapDay = { day: string; count: number };
export type HeatmapWeek = { days: HeatmapDay[] };

export type HeatmapWindow = {
  weeks: HeatmapWeek[];
  /** First day the window covers (always a Monday). */
  startDay: string;
  /** Last day the window covers (always a Sunday, the span's end week). */
  endDay: string;
  /** The real span was longer than the window: weeks before `startDay` were cut. */
  clippedStart: boolean;
};

/**
 * The heatmap grid over a projection's real span: from the Monday of the
 * first active week to the Sunday of the last active week, at most
 * `maxWeeks` of the most recent weeks. Weeks the project was silent about —
 * before its first activity or after its last — are not drawn at all, and
 * days inside the window without events are honest zeros, not fabrications.
 */
export function activityHeatmap(
  projection: ActivityProjection,
  opts?: { maxWeeks?: number },
): HeatmapWindow | null {
  if (!projection.firstDay || !projection.lastDay) return null;
  const maxWeeks = Math.max(1, Math.floor(opts?.maxWeeks ?? HEATMAP_MAX_WEEKS));
  let startMs = weekStartOfDay(projection.firstDay);
  const endMs = weekStartOfDay(projection.lastDay);
  let clippedStart = false;
  const spanWeeks = Math.floor((endMs - startMs) / WEEK_MS) + 1;
  if (spanWeeks > maxWeeks) {
    startMs = endMs - (maxWeeks - 1) * WEEK_MS;
    clippedStart = true;
  }
  const weeks: HeatmapWeek[] = [];
  for (let week = startMs; week <= endMs; week += WEEK_MS) {
    const days: HeatmapDay[] = [];
    for (let i = 0; i < 7; i++) {
      const dayMs = week + i * DAY_MS;
      const day = activityDayKey(dayMs);
      days.push({ day, count: projection.days.get(day)?.count ?? 0 });
    }
    weeks.push({ days });
  }
  return {
    weeks,
    startDay: activityDayKey(startMs),
    endDay: activityDayKey(endMs + 6 * DAY_MS),
    clippedStart,
  };
}

/** The groups of one calendar day, in the payload's own order. */
export function groupsOnDay(groups: ActivityGroup[], day: string): ActivityGroup[] {
  return groups.filter((group) => {
    const ms = activityTimestampMs(group && group.created_at);
    return ms != null && activityDayKey(ms) === day;
  });
}

/** The artifact-index rows captured on one calendar day. */
export function filesOnDay(files: ActivityFile[], day: string): ActivityFile[] {
  return files.filter((file) => {
    const ms = activityTimestampMs(file && file.created_at);
    return ms != null && activityDayKey(ms) === day;
  });
}

/**
 * How far the day drill-down walked the artifact index. Pages run newest
 * first, so the walk stops once a page's oldest row predates the day; a page
 * cap keeps a project with a huge index from walking forever, and the caller
 * says honestly that the cap stopped it.
 */
export const ARTIFACT_DAY_WALK_PAGES = 5;
