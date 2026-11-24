/**
 * The activity projection: real timestamps land on real local days, and the
 * heatmap window never invents weeks a project's data does not cover —
 * including legacy projects whose only activity is far in the past.
 */
import { describe, expect, it } from "vitest";

import {
  activityClock,
  activityDayKey,
  activityHeatmap,
  activityTimestampMs,
  ARTIFACT_DAY_WALK_PAGES,
  filesOnDay,
  groupsOnDay,
  HEATMAP_MAX_WEEKS,
  projectActivityTimeline,
  type ActivityGroup,
} from "./activity";

/** Local milliseconds for a wall-clock date, independent of the test's zone. */
function localMs(y: number, m: number, d: number, hh = 12, mm = 30): number {
  return new Date(y, m - 1, d, hh, mm).getTime();
}

function group(day: number | string | null, id = "g"): ActivityGroup {
  return { group_id: id, created_at: day, title: "step" };
}

describe("activityTimestampMs", () => {
  it("reads epoch seconds, epoch milliseconds and ISO strings", () => {
    const seconds = 1_760_000_000;
    expect(activityTimestampMs(seconds)).toBe(seconds * 1000);
    expect(activityTimestampMs(seconds * 1000)).toBe(seconds * 1000);
    expect(activityTimestampMs("2025-01-02T03:04:05.000Z")).toBe(Date.parse("2025-01-02T03:04:05.000Z"));
    expect(activityTimestampMs(String(seconds))).toBe(seconds * 1000);
  });

  it("refuses to guess unusable values", () => {
    expect(activityTimestampMs(null)).toBeNull();
    expect(activityTimestampMs(undefined)).toBeNull();
    expect(activityTimestampMs("not a date")).toBeNull();
    expect(activityTimestampMs(Number.NaN)).toBeNull();
    expect(activityTimestampMs({ ms: 1 })).toBeNull();
  });
});

describe("projectActivityTimeline", () => {
  it("buckets groups onto their local day and keeps the real span", () => {
    const projection = projectActivityTimeline({
      groups: [
        group(localMs(2025, 3, 3, 9), "a"),
        group(localMs(2025, 3, 3, 22), "b"),
        group(localMs(2025, 3, 5, 1), "c"),
      ],
    });
    expect(projection.firstDay).toBe("2025-03-03");
    expect(projection.lastDay).toBe("2025-03-05");
    expect(projection.count).toBe(3);
    expect(projection.days.get("2025-03-03")?.count).toBe(2);
    expect(projection.days.get("2025-03-04")).toBeUndefined();
    expect(projection.unplaced).toBe(0);
  });

  it("reports events it cannot place instead of inventing a day", () => {
    const projection = projectActivityTimeline({
      groups: [group(localMs(2025, 3, 3), "a"), group(null, "bad"), group("garbage", "bad2")],
      truncated: true,
    });
    expect(projection.count).toBe(1);
    expect(projection.unplaced).toBe(2);
    expect(projection.truncated).toBe(true);
  });

  it("reads mixed epoch-second and ISO timestamps", () => {
    const projection = projectActivityTimeline({
      groups: [
        { created_at: Math.floor(localMs(2025, 3, 3) / 1000) },
        { created_at: new Date(localMs(2025, 3, 4)).toISOString() },
      ],
    });
    expect(projection.firstDay).toBe("2025-03-03");
    expect(projection.lastDay).toBe("2025-03-04");
  });
});

describe("activityHeatmap", () => {
  it("draws only the weeks the project's data spans — no fabricated weeks", () => {
    const projection = projectActivityTimeline({
      groups: [group(localMs(2025, 3, 5, 10), "a"), group(localMs(2025, 3, 19, 10), "b")],
    });
    const window = activityHeatmap(projection)!;
    // Mar 5 2025 is a Wednesday; Mar 19 the Wednesday two weeks later.
    expect(window.startDay).toBe("2025-03-03");
    expect(window.endDay).toBe("2025-03-23");
    expect(window.weeks).toHaveLength(3);
    expect(window.clippedStart).toBe(false);
    // Empty days inside the real span are honest zeros; nothing outside it.
    const flat = window.weeks.flatMap((w) => w.days);
    expect(flat.find((d) => d.day === "2025-03-05")?.count).toBe(1);
    expect(flat.find((d) => d.day === "2025-03-04")?.count).toBe(0);
    expect(flat.find((d) => d.day === "2025-03-02")).toBeUndefined();
    expect(flat.find((d) => d.day === "2025-03-24")).toBeUndefined();
  });

  it("keeps a legacy project's own window instead of padding to today", () => {
    const projection = projectActivityTimeline({
      groups: [group(localMs(2024, 6, 10, 8), "old"), group(localMs(2024, 6, 18, 9), "old2")],
    });
    const window = activityHeatmap(projection)!;
    expect(window.weeks).toHaveLength(2);
    expect(window.startDay).toBe("2024-06-10");
    expect(window.endDay).toBe("2024-06-23");
  });

  it("caps a long span to the most recent weeks and says it clipped", () => {
    const groups: ActivityGroup[] = [];
    for (let i = 0; i < HEATMAP_MAX_WEEKS + 6; i++) {
      const ms = localMs(2025, 1, 6) + i * 7 * 24 * 60 * 60 * 1000;
      groups.push({ created_at: Math.floor(ms / 1000), group_id: "w" + i });
    }
    const projection = projectActivityTimeline({ groups });
    const window = activityHeatmap(projection)!;
    expect(window.weeks).toHaveLength(HEATMAP_MAX_WEEKS);
    expect(window.clippedStart).toBe(true);
  });

  it("caps to an explicitly smaller window", () => {
    const projection = projectActivityTimeline({
      groups: [group(localMs(2025, 3, 3), "a"), group(localMs(2025, 4, 14), "b")],
    });
    const window = activityHeatmap(projection, { maxWeeks: 2 })!;
    expect(window.weeks).toHaveLength(2);
    expect(window.clippedStart).toBe(true);
    expect(window.startDay).toBe("2025-04-07");
  });

  it("is null for a project with no placeable activity", () => {
    expect(activityHeatmap(projectActivityTimeline({ groups: [] }))).toBeNull();
    expect(activityHeatmap(projectActivityTimeline(null))).toBeNull();
  });
});

describe("day drill-down", () => {
  const groups = [
    group(localMs(2025, 3, 3, 9, 15), "a"),
    group(localMs(2025, 3, 3, 21, 45), "b"),
    group(localMs(2025, 3, 4, 9), "c"),
  ];

  it("picks exactly the groups of one day", () => {
    const day = groupsOnDay(groups, "2025-03-03");
    expect(day.map((g) => g.group_id)).toEqual(["a", "b"]);
    expect(groupsOnDay(groups, "2025-03-05")).toEqual([]);
  });

  it("formats a group's local clock", () => {
    expect(activityClock(activityTimestampMs(localMs(2025, 3, 3, 9, 15))!)).toBe("09:15");
  });

  it("picks the artifact-index rows captured that day", () => {
    const files = [
      { id: "f1", created_at: new Date(localMs(2025, 3, 3, 8)).toISOString() },
      { id: "f2", created_at: new Date(localMs(2025, 3, 2, 23, 30)).toISOString() },
      { id: "f3", created_at: null },
    ];
    expect(filesOnDay(files, "2025-03-03").map((f) => f.id)).toEqual(["f1"]);
  });

  it("keeps the page cap a bounded walk must respect", () => {
    expect(ARTIFACT_DAY_WALK_PAGES).toBe(5);
  });
});

describe("activityDayKey", () => {
  it("is the local calendar day, zero-padded", () => {
    expect(activityDayKey(localMs(2025, 1, 2))).toBe("2025-01-02");
    expect(activityDayKey(localMs(2025, 12, 31))).toBe("2025-12-31");
  });
});
