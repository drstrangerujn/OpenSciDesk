import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { contractStub } from "../../compat/stub";
import { skillsCatalog } from "../../stores/customize";
import { currentId } from "../../stores/session";
import { resetStoreFields } from "../../stores/signal-field";

const here = dirname(fileURLToPath(import.meta.url));

describe("F-20 command palette", () => {
  beforeEach(() => {
    resetStoreFields();
    vi.unstubAllGlobals();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("parseArtifactQuery keeps exact version_id and treats a missing one as latest", async () => {
    const { parseArtifactQuery } = await import("./palette");
    expect(parseArtifactQuery("")).toBeNull();
    expect(parseArtifactQuery("q=foo")).toBeNull();
    expect(parseArtifactQuery("?artifact=art_1")).toEqual({
      artifactId: "art_1",
      versionId: null,
    });
    expect(parseArtifactQuery("artifact=art_1&version_id=ver_9")).toEqual({
      artifactId: "art_1",
      versionId: "ver_9",
    });
    expect(parseArtifactQuery("?artifact=art_1&version_id=")).toEqual({
      artifactId: "art_1",
      versionId: null,
    });
  });

  it("M-03: opens the owning session then openViewer, forwarding version_id", async () => {
    const openConversation = vi.fn().mockResolvedValue(undefined);
    const openViewer = vi.fn();
    vi.stubGlobal("window", { openConversation, openViewer, setActiveTab: vi.fn() });
    currentId.value = "other";
    const { openPaletteArtifact, PAL } = await import("./palette");
    PAL.open = true;
    openPaletteArtifact({
      id: "art_1",
      filename: "table.csv",
      root_frame_id: "frame_9",
      project_id: "proj_1",
      version_id: "ver_exact",
    });
    expect(PAL.open).toBe(false);
    expect(openConversation).toHaveBeenCalledWith("frame_9", "proj_1");
    await Promise.resolve();
    await Promise.resolve();
    expect(openViewer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "art_1",
        version_id: "ver_exact",
        root_frame_id: "frame_9",
      }),
    );
    const view = openViewer.mock.calls[0]?.[0] as { version_id?: string };
    expect(view.version_id).toBe("ver_exact");
  });

  it("M-03: does not rewrite a missing version_id into latest", async () => {
    const openViewer = vi.fn();
    vi.stubGlobal("window", { openViewer });
    currentId.value = "frame_9";
    const { openPaletteArtifact } = await import("./palette");
    openPaletteArtifact({
      id: "art_1",
      root_frame_id: "frame_9",
    });
    expect(openViewer).toHaveBeenCalled();
    const view = openViewer.mock.calls[0]?.[0] as Record<string, unknown>;
    expect(view).not.toHaveProperty("version_id");
  });

  it("falls back to Files tab when openViewer is a F-05 stub (typeof-function would throw)", async () => {
    const setActiveTab = vi.fn();
    const stub = contractStub("openViewer");
    vi.stubGlobal("window", {
      openViewer: stub,
      setActiveTab,
    });
    currentId.value = "frame_9";
    const { openPaletteArtifact } = await import("./palette");
    expect(() =>
      openPaletteArtifact({ id: "art_1", root_frame_id: "frame_9" }),
    ).not.toThrow();
    expect(setActiveTab).toHaveBeenCalledWith("files");
  });

  it("a session that fails to open is handled, not left as an unhandled rejection", async () => {
    const unhandled: unknown[] = [];
    const onUnhandled = (reason: unknown): void => {
      unhandled.push(reason);
    };
    process.on("unhandledRejection", onUnhandled);
    try {
      const openConversation = vi.fn().mockRejectedValue(new Error("session gone"));
      const openViewer = vi.fn();
      vi.stubGlobal("window", { openConversation, openViewer });
      currentId.value = "other";
      const { openPaletteArtifact } = await import("./palette");
      openPaletteArtifact({ id: "art_1", root_frame_id: "frame_9" });
      await new Promise((resolve) => setTimeout(resolve, 0));
      expect(openConversation).toHaveBeenCalledTimes(1);
      expect(unhandled).toEqual([]);
      expect(openViewer).not.toHaveBeenCalled();
    } finally {
      process.off("unhandledRejection", onUnhandled);
    }
  });

  it("same-session hit skips openConversation", async () => {
    const openConversation = vi.fn();
    const openViewer = vi.fn();
    vi.stubGlobal("window", { openConversation, openViewer });
    currentId.value = "frame_9";
    const { openPaletteArtifact } = await import("./palette");
    openPaletteArtifact({ id: "art_1", root_frame_id: "frame_9" });
    expect(openConversation).not.toHaveBeenCalled();
    expect(openViewer).toHaveBeenCalled();
  });

  it("discards an out-of-order palSearch response (PAL.gen)", async () => {
    resetStoreFields();
    skillsCatalog.value = [];
    const list = {
      innerHTML: "keep",
      replaceChildren: () => {},
      appendChild: vi.fn(),
      querySelectorAll: () => [],
    };
    vi.stubGlobal("window", {});
    vi.stubGlobal(
      "document",
      {
        createElement: (tag: string) => {
          const node: Record<string, unknown> = {
            tagName: tag.toUpperCase(),
            className: "",
            textContent: "",
            innerHTML: "",
            replaceChildren: () => {},
            style: {},
            appendChild: vi.fn(),
            setAttribute: vi.fn(),
            addEventListener: vi.fn(),
            querySelectorAll: () => [],
          };
          return node;
        },
        body: { appendChild: vi.fn() },
      },
    );
    let finishFirst: (v: unknown) => void = () => undefined;
    const first = new Promise((resolve) => {
      finishFirst = resolve;
    });
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(() => first.then((body) => ({
        ok: true,
        text: async () => JSON.stringify(body),
      })))
      .mockImplementationOnce(async () => ({
        ok: true,
        text: async () =>
          JSON.stringify({ sessions: [], artifacts: [] }),
      }));
    vi.stubGlobal("fetch", fetchMock);

    const { PAL, palSearch } = await import("./palette");
    PAL.listEl = list as unknown as HTMLElement;
    const slow = palSearch("alpha");
    const fast = palSearch("beta");
    await fast;
    finishFirst({
      sessions: [],
      artifacts: [{ id: "stale", filename: "stale.csv" }],
    });
    await slow;
    expect(PAL.items.some((it) => it.label === "stale.csv")).toBe(false);
  });

  it("does not cache a failed skills catalog; the next search retries it", async () => {
    stubPaletteDom();
    const fetchMock = vi
      .fn()
      .mockImplementationOnce(async () => ({ ok: false, status: 503, text: async () => "{}" }))
      .mockImplementationOnce(async () => ({
        ok: true,
        text: async () => JSON.stringify({ skills: [{ name: "plotting", displayName: "Plotting" }] }),
      }));
    vi.stubGlobal("fetch", fetchMock);
    const { PAL, palSearch } = await import("./palette");
    PAL.listEl = paletteList() as unknown as HTMLElement;
    await palSearch("");
    expect(skillsCatalog.value).toBeNull();
    expect(PAL.items.some((it) => it.label === "Plotting")).toBe(false);
    await palSearch("");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(PAL.items.some((it) => it.label === "Plotting")).toBe(true);
  });

  it("Enter acts on the typed query's rows while /search is still in flight", async () => {
    const inputs: Array<{ value: string; listeners: Record<string, (e: unknown) => void> }> = [];
    vi.stubGlobal("document", {
      createElement: (tag: string) => {
        const listeners: Record<string, (e: unknown) => void> = {};
        const node = {
          tagName: tag.toUpperCase(),
          className: "",
          textContent: "",
          innerHTML: "",
          replaceChildren: () => {},
          value: "",
          style: {},
          listeners,
          appendChild: vi.fn(),
          setAttribute: vi.fn(),
          remove: vi.fn(),
          focus: vi.fn(),
          querySelectorAll: () => [],
          addEventListener: (type: string, fn: (e: unknown) => void) => {
            listeners[type] = fn;
          },
        };
        if (tag === "input") inputs.push(node);
        return node;
      },
      body: { appendChild: vi.fn() },
    });
    const openCust = vi.fn();
    const newSession = vi.fn();
    const openConversation = vi.fn();
    vi.stubGlobal("window", { openCust, newSession, openConversation });
    skillsCatalog.value = [];
    let answer: (body: unknown) => void = () => undefined;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        () =>
          new Promise((resolve) => {
            answer = (body) => resolve({ ok: true, text: async () => JSON.stringify(body) });
          }),
      ),
    );
    const { t } = await import("../../i18n/runtime");
    const { PAL, closePalette, openPalette } = await import("./palette");
    closePalette();
    openPalette();
    const input = inputs[inputs.length - 1]!;
    const type = (value: string): void => {
      input.value = value;
      input.listeners.input!({});
    };
    const enter = (): void => {
      input.listeners.keydown!({ key: "Enter", isComposing: false, keyCode: 13, preventDefault: vi.fn() });
    };

    // The empty query lists "New session" first. Typing a command and
    // pressing Enter before /search answers must run that command and close.
    type(t("palette.action.customize").toLowerCase());
    enter();
    expect(openCust).toHaveBeenCalledTimes(1);
    expect(newSession).not.toHaveBeenCalled();
    expect(PAL.open).toBe(false);

    // Reopen palette; no local match: Enter waits for this query's own results.
    openPalette();
    const input2 = inputs[inputs.length - 1]!;
    input2.value = "zzz";
    input2.listeners.input!({});
    input2.listeners.keydown!({ key: "Enter", isComposing: false, keyCode: 13, preventDefault: vi.fn() });
    await Promise.resolve();
    expect(openConversation).not.toHaveBeenCalled();
    answer({ sessions: [{ id: "frame_z", name: "zzz notes" }], artifacts: [] });
    await vi.waitFor(() => expect(openConversation).toHaveBeenCalledWith("frame_z", null));
    expect(newSession).not.toHaveBeenCalled();
    expect(PAL.open).toBe(false);
  });

  it("source gates later-lane names with isReady and never imports window-exports", () => {
    const src = readFileSync(join(here, "palette.ts"), "utf8");
    expect(src).toContain("isReady");
    expect(src).not.toContain("window-exports");
    expect(src).not.toMatch(/typeof\s+\w+\s*===\s*["']function["']/);
  });

  it("debounces rapid palette input events to a single /search call", async () => {
    vi.useFakeTimers();
    try {
      const inputs: Array<{ value: string; listeners: Record<string, (e: unknown) => void> }> = [];
      vi.stubGlobal("document", {
        createElement: (tag: string) => {
          const listeners: Record<string, (e: unknown) => void> = {};
          const node = {
            tagName: tag.toUpperCase(),
            className: "",
            textContent: "",
            innerHTML: "",
            replaceChildren: () => {},
            value: "",
            style: {},
            listeners,
            appendChild: vi.fn(),
            setAttribute: vi.fn(),
            remove: vi.fn(),
            focus: vi.fn(),
            querySelectorAll: () => [],
            addEventListener: (type: string, fn: (e: unknown) => void) => {
              listeners[type] = fn;
            },
          };
          if (tag === "input") inputs.push(node);
          return node;
        },
        body: { appendChild: vi.fn() },
      });
      vi.stubGlobal("window", { openConversation: vi.fn() });
      skillsCatalog.value = [];
      const fetchMock = vi.fn().mockResolvedValue({
        ok: true,
        text: async () => JSON.stringify({ items: [], sessions: [], artifacts: [] }),
      });
      vi.stubGlobal("fetch", fetchMock);
      const { closePalette, openPalette } = await import("./palette");
      closePalette();
      openPalette();
      const inp = inputs[inputs.length - 1]!;
      inp.value = "v";
      inp.listeners.input!({});
      inp.value = "vo";
      inp.listeners.input!({});
      inp.value = "volc";
      inp.listeners.input!({});
      expect(fetchMock).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(160);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(String(fetchMock.mock.calls[0]?.[0])).toContain("q=volc");
      closePalette();
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders clickable transcript hits when /v2/search returns only items", async () => {
    const openConversation = vi.fn();
    stubPaletteDom();
    vi.stubGlobal("window", { openConversation });
    skillsCatalog.value = [];
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        text: async () =>
          JSON.stringify({
            items: [{ id: 1, session_id: "sess_tr_1", seq: 3, text: "Observed HR = 0.72\nacross cohorts." }],
          }),
      }),
    );
    const { PAL, palSearch } = await import("./palette");
    PAL.listEl = paletteList() as unknown as HTMLElement;
    await palSearch("observed");
    const hit = PAL.items.find((it) => it.label.includes("Observed HR = 0.72"));
    expect(hit).toBeDefined();
    hit!.run();
    expect(openConversation).toHaveBeenCalledWith("sess_tr_1", null);
  });
});

function paletteList(): { innerHTML: string; replaceChildren: () => void; appendChild: ReturnType<typeof vi.fn>; querySelectorAll: () => never[] } {
  return { innerHTML: "", replaceChildren: () => {}, appendChild: vi.fn(), querySelectorAll: () => [] };
}

function stubPaletteDom(): void {
  vi.stubGlobal("window", {});
  vi.stubGlobal("document", {
    createElement: (tag: string) => ({
      tagName: tag.toUpperCase(),
      className: "",
      textContent: "",
      innerHTML: "",
      replaceChildren: () => {},
      style: {},
      appendChild: vi.fn(),
      setAttribute: vi.fn(),
      addEventListener: vi.fn(),
      querySelectorAll: () => [],
    }),
    body: { appendChild: vi.fn() },
  });
}

describe("Wave 3A palette actions & dock keyboard shortcuts", () => {
  beforeEach(() => {
    resetStoreFields();
    vi.unstubAllGlobals();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    resetStoreFields();
  });

  it("includes Follow-latest, Compare, Split, Review, Docs and open tabs in palette actions", async () => {
    const { dockArtifact } = await import("../../stores/artifacts");
    const { openTabs } = await import("../../stores/ui");
    const toggleFollowLatest = vi.fn();
    const compareCurrentArtifact = vi.fn();
    const toggleSplitCanvas = vi.fn();
    const setActiveTab = vi.fn();
    vi.stubGlobal("window", {
      toggleFollowLatest,
      compareCurrentArtifact,
      toggleSplitCanvas,
      setActiveTab,
    });
    stubPaletteDom();
    vi.stubGlobal("window", {
      toggleFollowLatest,
      compareCurrentArtifact,
      toggleSplitCanvas,
      setActiveTab,
    });
    dockArtifact.value = { id: "fig-1", filename: "volcano.png", version_id: "v2" };
    openTabs.value = [
      { id: "fig-1", filename: "volcano.png", version_id: "v2" },
      { id: "tbl-1", filename: "counts.csv" },
    ];
    skillsCatalog.value = [];
    const { PAL, palSearch } = await import("./palette");
    PAL.listEl = paletteList() as unknown as HTMLElement;
    await palSearch("");
    expect(PAL.items[0]!.label.length).toBeGreaterThan(0);

    await palSearch("volcano.png");
    const tabItem = PAL.items.find((it) => it.label === "volcano.png");
    expect(tabItem).toBeDefined();
    tabItem!.run();
    expect(setActiveTab).toHaveBeenCalledWith("fig-1");

    const allActions = (await import("./palette")).palActions();
    allActions.find((it) => /Follow-latest|跟随最新/.test(it.label))!.run();
    expect(toggleFollowLatest).toHaveBeenCalledTimes(1);
    allActions.find((it) => /Compare artifact|对比当前/.test(it.label))!.run();
    expect(compareCurrentArtifact).toHaveBeenCalledTimes(1);
    allActions.find((it) => /split preview|双栏分屏/.test(it.label))!.run();
    expect(toggleSplitCanvas).toHaveBeenCalledTimes(1);
    allActions.find((it) => /Review|审校/.test(it.label))!.run();
    expect(setActiveTab).toHaveBeenCalledWith("osd-review");
  });

  it("handles Ctrl+Tab tab cycling, Ctrl+W close inside dock, and [ / ] PDF page navigation", async () => {
    const { activeTab, dock, openTabs } = await import("../../stores/ui");
    const { handleDockKeyboard } = await import("./index");
    const pageInput = {
      value: "3",
      dispatchEvent: vi.fn(),
    };
    const viewerNode = {
      classList: { contains: () => false, toggle: () => false, add: () => {}, remove: () => {} },
      querySelector: () => pageInput,
      closest: (sel: string) => (sel.includes("#dock-viewer") ? viewerNode : null),
    };
    const fakeDoc = {
      activeElement: viewerNode,
      body: {},
      getElementById: (id: string) => (id === "dock-viewer" ? viewerNode : null),
      createElement: (tag: string) => ({
        tagName: tag.toUpperCase(),
        className: "",
        textContent: "",
        innerHTML: "",
        children: [],
        dataset: {},
        style: {},
        appendChild: vi.fn(),
        replaceChildren: vi.fn(),
        setAttribute: vi.fn(),
        toggleAttribute: vi.fn(),
      }),
    };
    vi.stubGlobal("document", fakeDoc);
    dock.value = { open: true, tab: "a1" };
    openTabs.value = [{ id: "a1", filename: "a.pdf" }, { id: "a2", filename: "b.csv" }];
    activeTab.value = "a1";

    const nextEvt = {
      ctrlKey: true, metaKey: false, altKey: false, shiftKey: false,
      key: "Tab", isComposing: false, keyCode: 9, target: viewerNode,
      preventDefault: vi.fn(),
    } as unknown as KeyboardEvent;
    expect(handleDockKeyboard(nextEvt)).toBe(true);
    expect(activeTab.value).toBe("a2");

    const bracketRight = {
      ctrlKey: false, metaKey: false, altKey: false, shiftKey: false,
      key: "]", isComposing: false, keyCode: 0, target: viewerNode,
      preventDefault: vi.fn(),
    } as unknown as KeyboardEvent;
    expect(handleDockKeyboard(bracketRight)).toBe(true);
    expect(pageInput.value).toBe("4");
    expect(pageInput.dispatchEvent).toHaveBeenCalled();

    const closeEvt = {
      ctrlKey: true, metaKey: false, altKey: false, shiftKey: false,
      key: "w", isComposing: false, keyCode: 87, target: viewerNode,
      preventDefault: vi.fn(),
    } as unknown as KeyboardEvent;
    expect(handleDockKeyboard(closeEvt)).toBe(true);
    expect(openTabs.value).toHaveLength(1);
    expect((openTabs.value[0] as { id: string }).id).toBe("a1");
  });
});
