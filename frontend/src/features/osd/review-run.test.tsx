// @vitest-environment jsdom
import { h, render } from "preact";
import { act } from "preact/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLang } from "../../i18n/runtime";
import { historyContent } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";
import type { ReviewReceipt } from "./api";
import { plainCopy } from "./plain-copy";
import { ReviewPane } from "./ReviewPane";

describe("ReviewPane re-review of the latest output", () => {
  let host: HTMLElement;

  beforeEach(async () => {
    host = document.createElement("div");
    document.body.appendChild(host);
    await setLang("zh");
    resetStoreFields();
  });

  afterEach(async () => {
    await act(() => render(null, host));
    resetStoreFields();
    host.remove();
    vi.unstubAllGlobals();
  });

  const scope = { project_id: "p-1", session_id: "sess-run" };

  function mountPane(
    result: ReviewReceipt | undefined,
    onResult: (receipt: ReviewReceipt) => void,
    options: { onJump?: () => void; visible?: boolean; skipInitialFetch?: boolean } = {},
  ): void {
    act(() => {
      render(
        h(ReviewPane, {
          scope,
          result,
          onResult,
          onJump: options.onJump ?? (() => undefined),
          files: ["report.docx"],
          visible: options.visible ?? false,
          skipInitialFetch: options.skipInitialFetch,
        }),
        host,
      );
    });
  }

  it("calls onResult immediately with the run receipt and paints findings, gate and audited deliverables", async () => {
    const seen: { receipt?: ReviewReceipt } = {};
    const runReceipt = {
      ok: true,
      session_id: "sess-run",
      status: "completed_with_issues",
      tier: "T2",
      version: "v1",
      findings: [{
        severity: "high",
        category: "row_count_mismatch",
        evidence: "Declared N=10 but the table has 5 rows.",
        anchor: { kind: "markdown_line", target: "report.md", index: 2 },
      }],
      actionable: [],
      needs_user_input: [],
      revision_round: 0,
      revision_notice: "",
      reviewed_artifacts: ["report.docx", "cohort.csv"],
      gate_receipt: { passed: true, tokens_used: 64 },
    };
    const fetchMock = vi.fn(async (input: string) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/review/run")) return Response.json(runReceipt);
      return Response.json({});
    });
    vi.stubGlobal("fetch", fetchMock);
    historyContent.value = {
      fid: "sess-run",
      messages: [{ role: "assistant", content: "最新回答。", message_id: "msg-9" }],
      steps: [],
    };
    mountPane(undefined, (receipt) => { seen.receipt = receipt; });

    const button = [...host.querySelectorAll("button")].find(
      (node) => node.textContent?.trim() === plainCopy("osd.asyncReview.runLatest"),
    )!;
    expect(button).toBeTruthy();
    expect(button.textContent).toContain("重新审阅最新成果");

    await act(async () => { void button.click(); });
    await vi.waitFor(() => expect(seen.receipt).toBeDefined());
    // The receipt reached the parent at once, findings and all.
    expect(seen.receipt?.status).toBe("completed_with_issues");
    expect(seen.receipt?.findings).toHaveLength(1);
    expect(seen.receipt?.reviewed_artifacts).toEqual(["report.docx", "cohort.csv"]);

    // Repaint as the inspector would, and the verdict rows are all there.
    mountPane(seen.receipt, (receipt) => { seen.receipt = receipt; });
    expect(host.textContent).toContain("Declared N=10 but the table has 5 rows.");
    expect(host.textContent).toContain(plainCopy("osd.review.reviewedArtifacts"));
    expect(host.textContent).toContain("report.docx");
    expect(host.textContent).toContain("cohort.csv");
    expect(host.querySelector(".osd-reviewed-artifacts-list li code")?.textContent).toBe("report.docx");

    // The manual copy-paste form stays folded below the automatic verdict.
    const fold = host.querySelector<HTMLDetailsElement>("details.osd-manual-review-fold")!;
    expect(fold).toBeTruthy();
    expect(fold.querySelector("summary")!.textContent).toBe(plainCopy("osd.review.manualSection"));
    expect(fold.open).toBeFalsy();
    // GateChecks render before the fold in the pane order.
    expect(fold.nextElementSibling).toBeNull();
    expect(host.textContent).toContain(plainCopy("osd.gate.section"));
  });

  it("tops the receipt up from sessionLatest when the run skipped the gate", async () => {
    const seen: { receipt?: ReviewReceipt } = {};
    const runReceipt = {
      ok: true,
      session_id: "sess-run",
      status: "verified",
      tier: "T1",
      version: "v1",
      findings: [],
      actionable: [],
      needs_user_input: [],
      revision_round: 0,
      revision_notice: "",
      reviewed_artifacts: ["report.docx"],
    };
    const persisted = {
      status: "verified",
      session_id: "sess-run",
      gate_receipt: { passed: true, tokens_used: 32, findings: [] },
      reviewed_artifacts: ["report.docx"],
    };
    const fetchMock = vi.fn(async (input: string) => {
      const path = String(input).split("?")[0]!;
      if (path.endsWith("/review/run")) return Response.json(runReceipt);
      if (path.endsWith("/review/session-latest")) return Response.json(persisted);
      return Response.json({});
    });
    vi.stubGlobal("fetch", fetchMock);
    historyContent.value = {
      fid: "sess-run",
      messages: [{ role: "assistant", content: "最新回答。", message_id: "msg-9" }],
      steps: [],
    };
    mountPane(undefined, (receipt) => { seen.receipt = receipt; });

    const button = [...host.querySelectorAll("button")].find(
      (node) => node.textContent?.trim() === plainCopy("osd.asyncReview.runLatest"),
    )!;
    await act(async () => { void button.click(); });
    await vi.waitFor(() =>
      expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/review/session-latest"))).toBe(true),
    );
    await vi.waitFor(() => expect(seen.receipt?.gate_receipt?.passed).toBe(true));
    expect(seen.receipt?.status).toBe("verified");
  });

  it("makes linked finding cards keyboard accessible without double-firing child locator buttons", () => {
    const anchor = { kind: "markdown_line" as const, target: "report.md", index: 2 };
    const onJump = vi.fn();
    const result: ReviewReceipt = {
      status: "completed_with_issues",
      findings: [{
        severity: "high",
        category: "unsupported_claim",
        evidence: "Check this.",
        anchor,
      }],
    };
    mountPane(result, () => undefined, { onJump });
    const card = host.querySelector<HTMLElement>(".osd-finding")!;
    expect(card.getAttribute("role")).toBe("button");
    expect(card.tabIndex).toBe(0);
    act(() => {
      card.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(onJump).toHaveBeenCalledTimes(1);
    expect(onJump).toHaveBeenLastCalledWith(expect.objectContaining(anchor), undefined);
    act(() => {
      card.dispatchEvent(new KeyboardEvent("keydown", { key: " ", bubbles: true }));
    });
    expect(onJump).toHaveBeenCalledTimes(2);

    const link = card.querySelector<HTMLButtonElement>(".osd-anchor-link")!;
    act(() => {
      link.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    });
    expect(onJump).toHaveBeenCalledTimes(2);
    act(() => link.click());
    expect(onJump).toHaveBeenCalledTimes(3);
  });

  it("skips the initial sessionLatest read only when asked to", async () => {
    const fetchMock = vi.fn(async (_input?: unknown) => Response.json({ status: "verified", session_id: "sess-run" }));
    vi.stubGlobal("fetch", fetchMock);
    const onResult = vi.fn();
    mountPane(undefined, onResult, { visible: true, skipInitialFetch: true });
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/review/session-latest"))).toBe(false);
    expect(onResult).not.toHaveBeenCalled();

    await act(() => render(null, host));
    fetchMock.mockClear();
    mountPane(undefined, onResult, { visible: true });
    await vi.waitFor(() =>
      expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/review/session-latest"))).toBe(true),
    );
    await vi.waitFor(() => expect(onResult).toHaveBeenCalledWith(expect.objectContaining({ status: "verified" })));
  });
});
