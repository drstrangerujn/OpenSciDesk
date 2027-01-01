// @vitest-environment jsdom
/**
 * Full-width Veloce CommitHeatDrawer activity strip:
 * - defaults to all projects aggregated (`__all__`)
 * - renders the 52-week x 7-day strip and live hover readout
 * - lets the user switch color swatches (persisted) and filter by project
 * - expands the Top Projects ranking drawer and filters on click
 * - drills down into a day's sessions and files
 */
import { render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../api/v2Client", () => ({
  osd: vi.fn(),
  v2: vi.fn(),
  ApiError: class ApiError extends Error {},
}));
vi.mock("../../features/sessions/api", () => ({
  api: vi.fn(),
  apiErrorText: (e: unknown) => String(e),
}));
vi.mock("../../features/artifacts/api", () => ({
  bytes: (b: number | null | undefined) => (b == null ? "" : b + " B"),
  callWindow: vi.fn(),
}));

import { osd } from "../../api/v2Client";
import { callWindow } from "../../features/artifacts/api";
import { binds } from "../../features/sessions/binds";
import { setLang } from "../../i18n/runtime";
import { projects } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import { ALL_PROJECTS_SCOPE, DashActivity, dayLabel } from "./DashActivity";

const osdMock = vi.mocked(osd);
const apiMock = {
  mockImplementation: (fn: (path: string) => Promise<unknown>) =>
    osdMock.mockImplementation(async (path: string) => ({
      data: await fn(path),
      status: 200,
      etag: null,
      headers: new Headers(),
    })),
  mockResolvedValue: (val: unknown) =>
    osdMock.mockResolvedValue({
      data: val,
      status: 200,
      etag: null,
      headers: new Headers(),
    }),
  mockResolvedValueOnce: (val: unknown) =>
    osdMock.mockResolvedValueOnce({
      data: val,
      status: 200,
      etag: null,
      headers: new Headers(),
    }),
  mockRejectedValue: (err: unknown) => osdMock.mockRejectedValue(err),
  mockRejectedValueOnce: (err: unknown) => osdMock.mockRejectedValueOnce(err),
  mockClear: () => osdMock.mockClear(),
  mockReset: () => osdMock.mockReset(),
  get mock() {
    return osdMock.mock;
  },
};

// 52 weeks: Monday 2025-12-01 .. Sunday 2026-11-29 (364 days).
const ALL_HEATMAP = {
  ok: true,
  scope: "all",
  weeks: 52,
  start_day: "2025-12-01",
  end_day: "2026-11-29",
  summary: {
    total_count: 1428,
    total_messages: 600,
    total_steps: 700,
    total_artifacts: 128,
    total_actions: 0,
    active_days: 3,
    longest_streak: 2,
    current_streak: 0,
    peak_day: { day: "2026-10-12", count: 900 },
  },
  days: {
    "2026-10-12": { total: 900, messages: 380, steps: 420, artifacts: 100, actions: 0 },
    "2026-10-13": { total: 400, messages: 160, steps: 220, artifacts: 20, actions: 0 },
    "2026-11-20": { total: 128, messages: 60, steps: 60, artifacts: 8, actions: 0 },
  },
  top_projects: [
    { project_id: "p1", name: "alpha lab", total: 1000, messages: 420, steps: 500, artifacts: 80, actions: 0, sessions: 5, pct: 100 },
    { project_id: "p2", name: "beta lab", total: 428, messages: 180, steps: 200, artifacts: 48, actions: 0, sessions: 3, pct: 43 },
  ],
};

const BETA_HEATMAP = {
  ok: true,
  scope: "p2",
  weeks: 52,
  start_day: "2025-12-01",
  end_day: "2026-11-29",
  summary: {
    total_count: 428,
    total_messages: 180,
    total_steps: 200,
    total_artifacts: 48,
    total_actions: 0,
    active_days: 1,
    longest_streak: 1,
    current_streak: 0,
    peak_day: { day: "2026-06-09", count: 428 },
  },
  days: {
    "2026-06-09": { total: 428, messages: 180, steps: 200, artifacts: 48, actions: 0 },
  },
  top_projects: ALL_HEATMAP.top_projects,
};

const DAY_DETAIL = {
  ok: true,
  date: "2026-10-12",
  scope: "all",
  sessions: [
    {
      root_frame_id: "f1",
      project_id: "p1",
      project_name: "alpha lab",
      session_name: "Alignment run",
      messages: 12,
      steps: 18,
      actions: 0,
      total: 30,
      last_at: new Date(2026, 9, 12, 9, 15).toISOString(),
    },
  ],
  files: [
    {
      id: "a1",
      artifact_id: "a1",
      filename: "result.csv",
      size_bytes: 12,
      created_at: new Date(2026, 9, 12, 10, 0).toISOString(),
    },
  ],
};

const root = document.createElement("div");

beforeEach(() => {
  document.body.replaceChildren(root);
  localStorage.clear();
  vi.mocked(callWindow).mockClear();
  apiMock.mockReset();
  apiMock.mockImplementation((path: string) => {
    if (String(path).startsWith("/osd/activity/day")) return Promise.resolve(DAY_DETAIL) as never;
    if (String(path).includes("project_id=p2")) return Promise.resolve(BETA_HEATMAP) as never;
    return Promise.resolve(ALL_HEATMAP) as never;
  });
  resetStoreFields();
  projects.value = [
    { project_id: "p1", name: "alpha lab" },
    { project_id: "p2", name: "beta lab" },
  ];
});

afterEach(async () => {
  await act(() => render(null, root));
  document.body.replaceChildren();
});

describe("DashActivity", () => {
  it("defaults to all projects and renders the full 52-week strip with hover readout", async () => {
    await act(() => render(<DashActivity />, root));
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-grid")).toBeTruthy());
    expect(osdMock).toHaveBeenCalledWith("/osd/activity/heatmap?project_id=all&weeks=52");
    const select = root.querySelector<HTMLSelectElement>(".dash-activity-select")!;
    expect(select.value).toBe(ALL_PROJECTS_SCOPE);
    expect(select.textContent).toContain("All projects");
    expect(root.querySelector(".dash-heat-total")!.textContent).toContain("1,428");
    expect(root.querySelectorAll(".dash-heat-col")).toHaveLength(52);
    expect(root.querySelectorAll(".dash-heat-cell")).toHaveLength(364);
    expect(root.querySelectorAll("button.dash-heat-cell")).toHaveLength(3);

    const activeCell = root.querySelectorAll<HTMLButtonElement>("button.dash-heat-cell")[0]!;
    await act(() => {
      activeCell.dispatchEvent(new MouseEvent("mouseenter", { bubbles: false }));
    });
    expect(root.querySelector(".dash-heat-readout")!.textContent).toContain("Oct 12, 2026");
    expect(root.querySelector(".dash-heat-readout")!.textContent).toContain("900");
  });

  it("supports switching heat color swatches and persists selection", async () => {
    await act(() => render(<DashActivity />, root));
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-grid")).toBeTruthy());
    const amberBtn = root.querySelector<HTMLButtonElement>('.dash-heat-swatch[aria-label="Amber"]')!;
    await act(() => amberBtn.click());
    expect(amberBtn.getAttribute("aria-pressed")).toBe("true");
    expect(localStorage.getItem("osd-heat-accent")).toBe("amber");
    expect(root.querySelector<HTMLElement>("#dash-activity")!.style.getPropertyValue("--heat-accent")).toBe("#f59e0b");
  });

  it("expands the Top Projects ranking drawer and filters the heatmap on click", async () => {
    await act(() => render(<DashActivity />, root));
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-drawer")).toBeTruthy());
    const expand = root.querySelector<HTMLElement>(".dash-heat-expand")!;
    expect(expand.getAttribute("data-open")).toBe("false");

    const toggle = root.querySelector<HTMLButtonElement>(".dash-heat-drawer-toggle")!;
    await act(() => toggle.click());
    expect(expand.getAttribute("data-open")).toBe("true");
    const rows = [...root.querySelectorAll<HTMLButtonElement>(".dash-heat-rank-row")];
    expect(rows).toHaveLength(2);
    expect(rows[0]!.textContent).toContain("alpha lab");
    expect(rows[0]!.textContent).toContain("1,000 actions");

    await act(() => rows[1]!.click());
    await vi.waitFor(() =>
      expect(osdMock).toHaveBeenCalledWith("/osd/activity/heatmap?project_id=p2&weeks=52"),
    );
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-total")!.textContent).toContain("428"));
  });

  it("drills into a day's real sessions and permitted files", async () => {
    await act(() => render(<DashActivity />, root));
    await vi.waitFor(() => expect(root.querySelectorAll("button.dash-heat-cell")).toHaveLength(3));
    const open = vi.spyOn(binds, "openConversation").mockImplementation(() => undefined);
    await act(() => (root.querySelectorAll("button.dash-heat-cell")[0] as HTMLElement).click());
    await vi.waitFor(() => expect(root.querySelector(".dash-activity-day-head")?.textContent).toContain("Sessions that day: 1"));
    const events = [...root.querySelectorAll<HTMLButtonElement>(".dash-activity-event")];
    expect(events).toHaveLength(2);
    expect(root.querySelector(".dash-activity-day")!.textContent).toContain("Alignment run");
    expect(root.querySelector(".dash-activity-day")!.textContent).toContain("result.csv");

    await act(() => events[0]!.click());
    expect(open).toHaveBeenCalledWith("f1", "p1", {
      initialTitle: "Alignment run",
      parallelDirectory: true,
    });
    await act(() => events[1]!.click());
    expect(callWindow).toHaveBeenCalledWith("openViewer", expect.objectContaining({ id: "a1" }));
    open.mockRestore();
  });

  it("says activity is unavailable when the read fails and honest empty state when zero", async () => {
    apiMock.mockRejectedValueOnce(new Error("403"));
    await act(() => render(<DashActivity />, root));
    await vi.waitFor(() =>
      expect(root.querySelector('[role="alert"]')!.textContent).toContain("Activity unavailable"),
    );

    apiMock.mockResolvedValueOnce({
      ok: true,
      scope: "all",
      weeks: 52,
      start_day: "2025-12-01",
      end_day: "2026-11-29",
      summary: {
        total_count: 0,
        total_messages: 0,
        total_steps: 0,
        total_artifacts: 0,
        total_actions: 0,
        active_days: 0,
        longest_streak: 0,
        current_streak: 0,
        peak_day: null,
      },
      days: {},
      top_projects: [],
    } as never);
    const retryBtn = root.querySelector<HTMLButtonElement>('button[aria-label="Retry"]')!;
    await act(() => retryBtn.click());
    await vi.waitFor(() =>
      expect(root.querySelector(".dash-card")!.textContent).toContain("No activity yet"),
    );
    expect(root.querySelector(".dash-heat-grid")).toBeNull();
  });

  it("never flashes stale span when switching scopes or retiring the selected project", async () => {
    let resolveBeta: ((value: unknown) => void) | null = null;
    apiMock.mockImplementation((path: string) => {
      if (String(path).includes("project_id=p2")) {
        return new Promise((resolve) => {
          resolveBeta = resolve;
        }) as never;
      }
      return Promise.resolve(ALL_HEATMAP) as never;
    });
    await act(() => render(<DashActivity />, root));
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-total")!.textContent).toContain("1,428"));

    const select = root.querySelector<HTMLSelectElement>(".dash-activity-select")!;
    await act(() => {
      select.value = "p2";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(root.querySelector(".dash-heat-grid")).toBeNull();
    expect(root.querySelector(".dash-activity-day")).toBeNull();
    await act(async () => {
      resolveBeta?.(BETA_HEATMAP);
      await Promise.resolve();
    });
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-total")!.textContent).toContain("428"));

    await act(async () => {
      projects.value = [{ project_id: "p1", name: "alpha lab" }];
      await Promise.resolve();
    });
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-total")!.textContent).toContain("1,428"));
  });

  it("updates month labels immediately when switching language between en and zh", async () => {
    await act(() => render(<DashActivity />, root));
    await vi.waitFor(() => expect(root.querySelector(".dash-heat-months")).toBeTruthy());
    const readMonths = () =>
      [...root.querySelectorAll(".dash-heat-month")]
        .map((el) => (el.textContent || "").trim())
        .filter(Boolean);
    expect(readMonths()).toContain("Dec");
    expect(readMonths()).toContain("Jan");

    try {
      await act(async () => {
        await setLang("zh");
      });
      await vi.waitFor(() => {
        const zhMonths = readMonths();
        expect(zhMonths).toContain("12月");
        expect(zhMonths).toContain("1月");
      });
    } finally {
      await act(async () => {
        await setLang("en");
      });
    }
  });
});

describe("dayLabel", () => {
  it("labels a day key in the current language", () => {
    expect(dayLabel("2025-03-03")).toMatch(/2025/);
    expect(dayLabel("bad")).toBe("bad");
  });
});
