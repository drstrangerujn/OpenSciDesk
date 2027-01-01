// @vitest-environment jsdom
import { render } from "preact";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { FindingRow, ReviewPayload } from "../../api/v2Types";
import { setLang } from "../../i18n/runtime";
import {
  createReview,
  fixReview,
  getReview,
  listSessionReviews,
  patchFinding,
} from "./api";
import { canAutoFixReview, countOpenFindings, getBadgeMeta } from "./badge";
import { reviewCopyKeys } from "./copy";
import { ReviewPanel } from "./panel";
import {
  resetReviewStore,
  reviewError,
  reviews,
  runReviewFix,
  updateFindingStatus,
} from "./store";

function makeFinding(overrides: Partial<FindingRow> = {}): FindingRow {
  return {
    id: "f_1",
    review_id: "rv_1",
    source: "gate",
    rule: "cross_sectional_causal",
    severity: "blocker",
    item_id: 1,
    run_id: null,
    artifact_version_id: null,
    quote: "X causes Y",
    evidence: [],
    problem: "Causal language used on cross-sectional cohort.",
    fix: "Use association phrasing.",
    fingerprint: "fp_1",
    status: "open",
    ...overrides,
  };
}

function makeReview(overrides: Partial<ReviewPayload> = {}): ReviewPayload {
  return {
    id: "rv_1",
    session_id: "sess_1",
    turn_id: "turn_1",
    subject_sha256: "b".repeat(64),
    cause: "click",
    attempt: 0,
    gate_status: "fail",
    gates: [{ gate: "cross_sectional_causal", severity: "blocker", quote: "X causes Y" }],
    llm_status: "done",
    model: "gemini-helium",
    latency_ms: 420,
    cost_uusd: 1500,
    dropped: [],
    created_at: 1700000000000,
    findings: [makeFinding()],
    badge: "needs_attention",
    badge_note: "1 blocker open",
    ...overrides,
  };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("review API, badges, and copy", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    resetReviewStore();
  });

  it("has full EN/ZH copy key parity", () => {
    const keys = reviewCopyKeys();
    expect(keys.en).toEqual(keys.zh);
  });

  it("maps review badges and fix eligibility cleanly", () => {
    expect(getBadgeMeta("checks_passed").tone).toBe("ok");
    expect(getBadgeMeta("needs_attention").tone).toBe("warn");
    expect(getBadgeMeta("not_checked").tone).toBe("neutral");

    const rev = makeReview({
      findings: [
        makeFinding({ id: "f_1", severity: "blocker", status: "open" }),
        makeFinding({ id: "f_2", severity: "advisory", status: "open" }),
        makeFinding({ id: "f_3", severity: "major_methodological", status: "dismissed" }),
      ],
    });
    expect(countOpenFindings(rev.findings)).toEqual({
      total: 2,
      blocker: 1,
      major: 0,
      advisory: 1,
    });
    expect(canAutoFixReview(rev)).toBe(true);
    expect(canAutoFixReview({ ...rev, attempt: 2 })).toBe(false);
    expect(
      canAutoFixReview({
        ...rev,
        findings: [makeFinding({ severity: "advisory", status: "open" })],
      }),
    ).toBe(false);
  });

  it("calls all five /v2 review & finding routes", async () => {
    const calls: Array<{ url: string; method: string; body: unknown }> = [];
    const rev = makeReview();
    const fetchMock = vi.fn(async (input: string, init?: RequestInit) => {
      calls.push({
        url: input,
        method: init?.method ?? "GET",
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
      });
      if (input.endsWith("/fix")) {
        return jsonResponse({
          review_id: "rv_1",
          attempt: 1,
          findings_targeted: 1,
          turn_id: "turn_fix_1",
          turn_status: "running",
        }, 202);
      }
      if (input.includes("/findings/")) {
        return jsonResponse(makeFinding({ status: "dismissed" }));
      }
      if (input.endsWith("/reviews") && (!init?.method || init.method === "GET")) {
        return jsonResponse({ items: [rev], next: null });
      }
      return jsonResponse(rev, init?.method === "POST" ? 201 : 200);
    });

    await createReview("sess_1", { turn_id: "turn_1" }, { fetchImpl: fetchMock });
    await createReview("sess_1", { artifact_version_id: "av_1" }, { fetchImpl: fetchMock });
    await listSessionReviews("sess_1", { fetchImpl: fetchMock });
    await getReview("rv_1", { fetchImpl: fetchMock });
    await fixReview("rv_1", { fetchImpl: fetchMock });
    await patchFinding("f_1", "dismissed", { fetchImpl: fetchMock });

    expect(calls.map((c) => [c.method, c.url])).toEqual([
      ["POST", "/v2/sessions/sess_1/reviews"],
      ["POST", "/v2/sessions/sess_1/reviews"],
      ["GET", "/v2/sessions/sess_1/reviews"],
      ["GET", "/v2/reviews/rv_1"],
      ["POST", "/v2/reviews/rv_1/fix"],
      ["PATCH", "/v2/findings/f_1"],
    ]);
    expect(calls[0]?.body).toEqual({ turn_id: "turn_1" });
    expect(calls[1]?.body).toEqual({ artifact_version_id: "av_1" });
    expect(calls[5]?.body).toEqual({ status: "dismissed" });
  });

  it("handles 409 fix_limit without retry and updates dismissed findings in store", async () => {
    reviews.value = [makeReview()];
    const limitFetch = vi.fn(async () =>
      jsonResponse(
        { error: { code: "fix_limit", message: "Max attempts reached" } },
        409,
      ),
    );
    expect(await runReviewFix("rv_1", { fetchImpl: limitFetch })).toBeNull();
    expect(limitFetch).toHaveBeenCalledTimes(1);
    expect(reviewError.value?.kind).toBe("fix_limit");

    const patchFetch = vi.fn(async () =>
      jsonResponse(makeFinding({ status: "dismissed" })),
    );
    await updateFindingStatus("f_1", "dismissed", { fetchImpl: patchFetch });
    expect(reviews.value[0]?.findings[0]?.status).toBe("dismissed");
  });
});

describe("ReviewPanel", () => {
  let host: HTMLDivElement;

  beforeEach(async () => {
    await setLang("en");
    resetReviewStore();
    host = document.createElement("div");
    document.body.appendChild(host);
  });

  afterEach(() => {
    render(null, host);
    host.remove();
    vi.unstubAllGlobals();
  });

  it("renders findings, dismiss toggle, and triggers one-click repair", async () => {
    const rev = makeReview();
    const onFixStarted = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string, init?: RequestInit) => {
        if (input.endsWith("/reviews")) return jsonResponse({ items: [rev], next: null });
        if (input.endsWith("/fix")) {
          return jsonResponse(
            {
              review_id: "rv_1",
              attempt: 1,
              findings_targeted: 1,
              turn_id: "turn_repair",
              turn_status: "running",
            },
            202,
          );
        }
        if (input.endsWith("/findings/f_1") && init?.method === "PATCH") {
          return jsonResponse(makeFinding({ status: "dismissed" }));
        }
        return jsonResponse({});
      }),
    );

    render(<ReviewPanel sessionId="sess_1" onFixStarted={onFixStarted} />, host);
    await vi.waitFor(() => expect(host.querySelector(".rv-finding")).not.toBeNull());
    expect(host.querySelector(".rv-badge-needs_attention")).not.toBeNull();

    (host.querySelector(".rv-fix-btn") as HTMLButtonElement).click();
    await vi.waitFor(() => expect(onFixStarted).toHaveBeenCalledWith("turn_repair"));

    (host.querySelector(".rv-toggle-btn") as HTMLButtonElement).click();
    await vi.waitFor(() =>
      expect(host.querySelector(".rv-finding")?.getAttribute("data-status")).toBe(
        "dismissed",
      ),
    );
  });
});
