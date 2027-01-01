// @vitest-environment jsdom
import { render } from "preact";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AutoRunRow } from "../../api/v2Types";
import { setLang } from "../../i18n/runtime";
import { currentId } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import {
  buildAutoStartPayload,
  cancelAuto,
  classifyAutoError,
  getAuto,
  getSessionAuto,
  pauseAuto,
  resumeAuto,
  setAutoState,
  startAuto,
} from "./api";
import { autoModeCopyKeys } from "./copy";
import {
  AUTO_MODE_HINT_TYPES,
  autoModeHint,
  registerAutoModeHandlers,
  resetAutoModeHints,
} from "./hints";
import { AutoModePanel } from "./panel";
import {
  autoError,
  autoPanelVisible,
  autoRun,
  pauseAutoRun,
  refreshAutoMode,
  resetAutoModeStore,
  resumeAutoRun,
  startAutoRun,
} from "./store";
import { hasWsHandler, onEvent, resetWsHandlers } from "../ws/registry";

function makeAutoRun(overrides: Partial<AutoRunRow> = {}): AutoRunRow {
  return {
    id: "auto_1",
    session_id: "sess_1",
    goal: "Run differential expression",
    done_when: "FDR table saved and verified",
    state: "running",
    reason: null,
    max_steps: 20,
    max_tokens: 1_500_000,
    max_active_ms: 120 * 60_000,
    max_spend_uusd: 5_000_000,
    max_same_error: 3,
    max_no_progress: 4,
    max_unverified: 3,
    steps: 2,
    tokens: 12_000,
    active_ms: 60_000,
    spent_uusd: 250_000,
    reserved_uusd: 0,
    same_error: 0,
    last_error_sig: null,
    no_progress: 0,
    unverified: 0,
    over_unverified: 0,
    heartbeat_at: 1700000000000,
    created_at: 1700000000000,
    ended_at: null,
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function errorResponse(status: number, code: string, message: string): Response {
  return jsonResponse({ error: { code, message } }, status);
}

describe("automode v2 API & copy", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
    resetAutoModeStore();
    resetAutoModeHints();
    resetWsHandlers();
  });

  it("has full EN/ZH copy key parity", () => {
    const keys = autoModeCopyKeys();
    expect(keys.en).toEqual(keys.zh);
  });

  it("builds strict AutoStart payloads omitting empty optional fields", () => {
    expect(
      buildAutoStartPayload({
        goal: "  Analyze RNA-seq  ",
        done_when: "  Report generated ",
        model: "   ",
        effort: null,
        thinking: null,
        speed: null,
      }),
    ).toEqual({
      goal: "Analyze RNA-seq",
      done_when: "Report generated",
    });

    expect(
      buildAutoStartPayload({
        goal: "Goal",
        done_when: "Done",
        model: "gpt-5",
        effort: "high",
        thinking: true,
        speed: "fast",
        accept_no_sandbox: true,
        caps: { max_steps: 10, max_spend_usd: 2.5 },
      }),
    ).toEqual({
      goal: "Goal",
      done_when: "Done",
      model: "gpt-5",
      effort: "high",
      thinking: true,
      speed: "fast",
      accept_no_sandbox: true,
      caps: { max_steps: 10, max_spend_usd: 2.5 },
    });
  });

  it("calls all lean v2 auto endpoints with CSRF header on mutations", async () => {
    const calls: Array<{ url: string; method: string; body: unknown; csrf: string | null }> = [];
    const run = makeAutoRun();
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({
        url: input,
        method: init?.method ?? "GET",
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
        csrf: headers.get("X-OSD"),
      });
      if (input.endsWith("/auto") && init?.method === "GET") return jsonResponse(run);
      return jsonResponse(run);
    });

    await getSessionAuto("sess_1", { fetchImpl: fetchMock });
    await startAuto(
      "sess_1",
      { goal: "G", done_when: "D", model: "m1", effort: "xhigh", thinking: false, speed: "priority" },
      { fetchImpl: fetchMock },
    );
    await getAuto("auto_1", { fetchImpl: fetchMock });
    await pauseAuto("auto_1", { interrupt_cell: true }, { fetchImpl: fetchMock });
    await resumeAuto("auto_1", { max_steps: 30 }, { fetchImpl: fetchMock });
    await cancelAuto("auto_1", { fetchImpl: fetchMock });
    await setAutoState("auto_1", { to: "paused", interrupt_cell: false }, { fetchImpl: fetchMock });

    expect(calls.map((c) => [c.method, c.url, c.csrf])).toEqual([
      ["GET", "/v2/sessions/sess_1/auto", null],
      ["POST", "/v2/sessions/sess_1/auto", "1"],
      ["GET", "/v2/auto/auto_1", null],
      ["POST", "/v2/auto/auto_1/pause", "1"],
      ["POST", "/v2/auto/auto_1/resume", "1"],
      ["POST", "/v2/auto/auto_1/cancel", "1"],
      ["POST", "/v2/auto/auto_1/state", "1"],
    ]);
    expect(calls[1]?.body).toEqual({
      goal: "G",
      done_when: "D",
      model: "m1",
      effort: "xhigh",
      thinking: false,
      speed: "priority",
    });
    expect(calls[3]?.body).toEqual({ interrupt_cell: true });
    expect(calls[4]?.body).toEqual({ max_steps: 30 });
    expect(calls[6]?.body).toEqual({ to: "paused", interrupt_cell: false });
  });

  it.each([
    ["budget_exhausted", "Budget exhausted"],
    ["auto_cancelled", "Cancelled"],
    ["turn_active", "Turn active"],
  ])("handles 409 %s without retrying", async (code, msg) => {
    const fetchMock = vi.fn(async () => errorResponse(409, code, msg));
    const res = await resumeAutoRun("auto_1", undefined, { fetchImpl: fetchMock });
    expect(res).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(autoError.value?.kind).toBe(code);
    expect(classifyAutoError(new Error("boom")).kind).toBe("unknown");
  });

  it("refreshes /v2/sessions/{sid}/auto when WS hints fire", async () => {
    vi.useFakeTimers();
    resetStoreFields();
    currentId.value = "sess_1";
    autoPanelVisible.value = true;
    const fetchMock = vi.fn(async (_input: string) => jsonResponse(makeAutoRun()));
    vi.stubGlobal("fetch", fetchMock);

    registerAutoModeHandlers();
    for (const type of AUTO_MODE_HINT_TYPES) {
      expect(hasWsHandler(type)).toBe(true);
    }
    onEvent({ type: "auto_run_started", root_frame_id: "sess_1" });
    autoModeHint({ type: "auto_run_terminal", root_frame_id: "sess_1" });
    await vi.advanceTimersByTimeAsync(80);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]?.[0]).toBe("/v2/sessions/sess_1/auto");
  });
});

describe("AutoModePanel", () => {
  let host: HTMLDivElement;

  beforeEach(async () => {
    await setLang("en");
    resetStoreFields();
    resetAutoModeStore();
    host = document.createElement("div");
    document.body.appendChild(host);
  });

  afterEach(() => {
    render(null, host);
    host.remove();
    vi.unstubAllGlobals();
  });

  it("exposes model, effort, thinking, and speed selectors and posts them", async () => {
    const posted: unknown[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        if (init?.method === "POST") {
          posted.push(JSON.parse(String(init.body)));
          return jsonResponse(makeAutoRun(), 202);
        }
        expect(input).toBe("/v2/sessions/sess_1/auto");
        return jsonResponse(null);
      }),
    );

    render(
      <AutoModePanel sessionId="sess_1" models={["gemini-4-neon", "gemini-helium"]} />,
      host,
    );
    await vi.waitFor(() => expect(host.querySelector("form.am-start-form")).not.toBeNull());

    const goalEl = host.querySelector('textarea[name="goal"]') as HTMLTextAreaElement;
    const doneEl = host.querySelector('input[name="done_when"]') as HTMLInputElement;
    const modelEl = host.querySelector('select[name="model"]') as HTMLSelectElement;
    const effortEl = host.querySelector('select[name="effort"]') as HTMLSelectElement;
    const thinkingEl = host.querySelector('select[name="thinking"]') as HTMLSelectElement;
    const speedEl = host.querySelector('select[name="speed"]') as HTMLSelectElement;

    goalEl.value = "Compare cohorts";
    goalEl.dispatchEvent(new Event("input", { bubbles: true }));
    doneEl.value = "Table verified";
    doneEl.dispatchEvent(new Event("input", { bubbles: true }));
    modelEl.value = "gemini-helium";
    modelEl.dispatchEvent(new Event("change", { bubbles: true }));
    effortEl.value = "high";
    effortEl.dispatchEvent(new Event("change", { bubbles: true }));
    thinkingEl.value = "on";
    thinkingEl.dispatchEvent(new Event("change", { bubbles: true }));
    speedEl.value = "fast";
    speedEl.dispatchEvent(new Event("change", { bubbles: true }));
    await new Promise((r) => setTimeout(r, 0));

    host
      .querySelector("form.am-start-form")!
      .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));

    await vi.waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toMatchObject({
      goal: "Compare cohorts",
      done_when: "Table verified",
      model: "gemini-helium",
      effort: "high",
      thinking: true,
      speed: "fast",
      accept_no_sandbox: false,
    });
  });

  it("renders dedicated copy for 409 budget_exhausted and calls pause/start cleanly", async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse(makeAutoRun({ state: "paused", reason: "budget_exhausted" })),
    );
    vi.stubGlobal("fetch", fetchMock);
    await refreshAutoMode("sess_1");
    expect(autoRun.value?.state).toBe("paused");

    const failFetch = vi.fn(async () =>
      errorResponse(409, "budget_exhausted", "Budget hit"),
    );
    expect(await startAutoRun("sess_1", { goal: "G", done_when: "D" }, { fetchImpl: failFetch })).toBeNull();
    expect(autoError.value?.kind).toBe("budget_exhausted");

    const pauseFetch = vi.fn(async () => jsonResponse(makeAutoRun({ state: "paused" })));
    expect(await pauseAutoRun("auto_1", false, { fetchImpl: pauseFetch })).not.toBeNull();

    render(<AutoModePanel sessionId="sess_1" />, host);
    await vi.waitFor(() => expect(host.querySelector(".am-run-card")).not.toBeNull());
    expect(host.querySelector(".am-resume-btn")).not.toBeNull();
  });
});
