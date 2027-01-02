// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { i18nReady } from "../../i18n";
import { resetStoreFields } from "../../stores/signal-field";
import { currentId } from "../../stores/session";
import { PAL, palPick, resetPalette } from "../chrome/palette";
import { clearToasts } from "../chrome/toast";
import { notebookFetch, setNotebookApi } from "../notebook/cells";
import { downloadDiagnosticsBundle } from "../customize/api";
import { hint } from "../sessions/chrome";
import { installIslands } from "../../islands";
import { resetViewerSessionUi } from "../../islands/viewer";

const SRC = resolve(process.cwd(), "src");

function readSrc(rel: string): string {
  return readFileSync(resolve(SRC, rel), "utf8");
}

beforeAll(async () => {
  await i18nReady();
});

beforeEach(() => {
  document.body.innerHTML = "";
  clearToasts();
  resetStoreFields();
  resetPalette();
});

afterEach(() => {
  setNotebookApi(null);
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("v0.6.3 Branch 6 frontend regressions", () => {
  it("Bug #2: sessionOptionsMenu skips discarded /review-settings GET", async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({})));
    vi.stubGlobal("fetch", fetchMock);
    currentId.value = "f-1";
    const { sessionOptionsMenu } = await import("../sessions/actions");
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    await sessionOptionsMenu(anchor);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("Bug #5: palPick closes the palette overlay even when item.run omits closePalette()", () => {
    const ov = document.createElement("div");
    ov.className = "palette-ov";
    document.body.appendChild(ov);
    const run = vi.fn();
    PAL.open = true;
    PAL.el = ov;
    PAL.items = [{ group: "g", label: "custom", run }];
    palPick(0);
    expect(PAL.open).toBe(false);
    expect(ov.isConnected).toBe(false);
    expect(run).toHaveBeenCalledTimes(1);
  });

  it("Bug #7: sameSnapshot checks exact string content, multimodal arrays, and metadata fields", () => {
    const src = readSrc("features/messages/open.ts");
    expect(src).toContain("function sameField(");
    expect(src).toContain("a?.review_status ?? null");
    expect(src).toContain("a?.content ?? null");
    expect(src).toContain("a?.research_trace ?? null");
    expect(src).toContain("a?.failure ?? null");
    expect(src).toContain("a?.cancelled ?? null");
    expect(src).toContain("a?.artifact_refs ?? null");
    expect(src).toContain("JSON.stringify(a) === JSON.stringify(b)");
    expect(src).not.toContain("a.content.length !== b.content.length");
  });

  it("Bug #8: installIslands exposes resetViewerSessionUi and open.ts calls it on session reset", () => {
    const host: Record<string, unknown> = {};
    installIslands(host);
    expect(host.resetViewerSessionUi).toBe(resetViewerSessionUi);
    const openSrc = readSrc("features/messages/open.ts");
    expect(openSrc).toContain('callLane("resetViewerSessionUi")');
  });

  it("Bug #9: sessions/chrome.ts hint surfaces errors via toast even when #composer-hint is absent", () => {
    hint("network down", true);
    const toast = document.getElementById("workbench-toast");
    expect(toast).not.toBeNull();
    expect(toast?.hidden).toBe(false);
    expect(toast?.textContent).toContain("network down");

    clearToasts();
    hint("working…", false, true);
    expect(document.getElementById("workbench-toast")?.hidden ?? true).toBe(true);
  });

  it("Bug #10: annot.ts uses currentArt() rather than stale closure `a` in pointerup & failure callbacks", () => {
    const annotSrc = readSrc("islands/annot.ts");
    expect(annotSrc).toContain(
      "rendererFailure(body, currentArt(), url, error, () => renderAnnotatableImage(body, currentArt(), url));",
    );
    expect(annotSrc).toContain(
      "openAnnotDraft(stage, currentArt(), rel_x + rel_w / 2, rel_y + rel_h / 2, locator);",
    );
    expect(annotSrc).toContain("openAnnotDraft(stage, currentArt(), pin.rel_x, pin.rel_y, pin);");
  });

  it("Bug #12: notebook/cells and customize bundle enforce request timeouts", async () => {
    let nbSignal: AbortSignal | null | undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_url: unknown, init?: RequestInit) => {
        nbSignal = init?.signal;
        return new Response(JSON.stringify({ error: "bad", request_id: "req-9" }), { status: 422 });
      }),
    );
    await expect(notebookFetch("/frames/f1/execution-log")).rejects.toMatchObject({
      message: "bad",
      status: 422,
      requestId: "req-9",
    });
    expect(nbSignal).toBeInstanceOf(AbortSignal);

    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn(
        (_url: unknown, init?: RequestInit) =>
          new Promise<Response>((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
          }),
      ),
    );
    const bundlePromise = downloadDiagnosticsBundle();
    const caught = bundlePromise.catch((e: Error) => e);
    await vi.advanceTimersByTimeAsync(120_000);
    const err = await caught;
    expect(err).toBeInstanceOf(Error);
    expect((err as Error).message).toContain("超时");
  });
});
