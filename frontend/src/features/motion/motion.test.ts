// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { h, render } from "preact";
import { afterEach, describe, expect, it, vi } from "vitest";
import { clearToasts, showToast } from "../chrome/toast";
import { AnimatedNumber } from "./AnimatedNumber";
import { clampPreviewBox, installHoverPreview } from "./hover-preview";
import { installWorkbenchMotion } from "./install";
import { captureFlipRects, createSpring, hexToHsl, playFlipRects } from "./kernel";
import {
  ReadingRingMenu,
  resetReadingMenuState,
  updateReadingProgress,
} from "./ReadingRingMenu";
import { syncSlideContainer, syncSlidingGroup } from "./sliding";

describe("motion sliding primitives", () => {
  afterEach(() => {
    clearToasts();
    resetReadingMenuState();
    document.body.innerHTML = "";
    document.documentElement.removeAttribute("data-reduced-motion");
    delete (globalThis as { peekArtifactRef?: unknown }).peekArtifactRef;
    vi.restoreAllMocks();
  });

  it("sets slide geometry variables on the container from the active child", () => {
    const container = document.createElement("div");
    const a = document.createElement("button");
    const b = document.createElement("button");
    b.className = "is-active";
    container.append(a, b);
    document.body.appendChild(container);

    container.getBoundingClientRect = () =>
      ({ left: 100, top: 20, width: 240, height: 40, right: 340, bottom: 60 } as DOMRect);
    b.getBoundingClientRect = () =>
      ({ left: 184, top: 24, width: 72, height: 32, right: 256, bottom: 56 } as DOMRect);

    const active = syncSlidingGroup(container, ".is-active");
    expect(active).toBe(b);
    expect(container.style.getPropertyValue("--osd-slide-x")).toBe("84px");
    expect(container.style.getPropertyValue("--osd-slide-y")).toBe("4px");
    expect(container.style.getPropertyValue("--osd-slide-w")).toBe("72px");
    expect(container.style.getPropertyValue("--osd-slide-h")).toBe("32px");
    expect(container.style.getPropertyValue("--osd-slide-opacity")).toBe("1");

    syncSlideContainer(container, null);
    expect(container.style.getPropertyValue("--osd-slide-opacity")).toBe("0");
  });

  it("respects selector priority arrays in syncSlidingGroup over DOM order", () => {
    const container = document.createElement("div");
    const firstCurrent = document.createElement("button");
    firstCurrent.className = "is-current";
    const secondActive = document.createElement("button");
    secondActive.className = "is-active";
    container.append(firstCurrent, secondActive);
    document.body.appendChild(container);

    container.getBoundingClientRect = () =>
      ({ left: 0, top: 0, width: 200, height: 120, right: 200, bottom: 120 } as DOMRect);
    firstCurrent.getBoundingClientRect = () =>
      ({ left: 0, top: 2, width: 180, height: 40, right: 180, bottom: 42 } as DOMRect);
    secondActive.getBoundingClientRect = () =>
      ({ left: 0, top: 54, width: 180, height: 40, right: 180, bottom: 94 } as DOMRect);

    const chosen = syncSlidingGroup(container, [".is-active", ".is-current"]);
    expect(chosen).toBe(secondActive);
    expect(container.style.getPropertyValue("--osd-slide-y")).toBe("54px");
  });

  it("renders AnimatedNumber deterministically under jsdom and falls back cleanly on null", () => {
    const host = document.createElement("div");
    document.body.appendChild(host);
    render(
      h("div", null, h(AnimatedNumber, { value: 36.5, decimals: 1, suffix: "%" }), h(AnimatedNumber, { value: null })),
      host,
    );
    expect(host.textContent).toBe("36.5%—");
    render(null, host);
  });

  it("installs sliding coordinators and assigns stagger indices cleanly before tearing down", () => {
    const list = document.createElement("div");
    list.className = "dash-folders";
    for (let i = 0; i < 3; i++) {
      const card = document.createElement("div");
      card.className = "folder-card";
      list.appendChild(card);
    }
    document.body.appendChild(list);

    const teardown = installWorkbenchMotion();
    const cards = Array.from(list.querySelectorAll<HTMLElement>(".folder-card"));
    expect(cards.map((c) => c.style.getPropertyValue("--osd-stagger"))).toEqual(["0", "1", "2"]);
    teardown();
  });

  it("supports Veloce kernel spring, FLIP rects, and hexToHsl safely under reduced motion", () => {
    document.documentElement.dataset.reducedMotion = "true";
    const values: number[] = [];
    const spring = createSpring(0);
    const unsub = spring.subscribe((v) => values.push(v));
    spring.set(120);
    expect(values.at(-1)).toBe(120);
    unsub();
    spring.destroy();

    const box = document.createElement("div");
    const chip = document.createElement("span");
    chip.setAttribute("data-flip-id", "c1");
    chip.getBoundingClientRect = () => ({ left: 10, top: 20, width: 40, height: 20 } as DOMRect);
    box.appendChild(chip);
    const prev = captureFlipRects(box);
    expect(prev.get("c1")?.left).toBe(10);
    expect(() => playFlipRects(box, prev)).not.toThrow();

    expect(hexToHsl("#1d4ed8")).toEqual({ h: 224, s: 76, l: 48 });
  });

  it("clamps hover preview boxes within viewport bounds and previews citations and artifacts", () => {
    expect(
      clampPreviewBox(
        { left: 960, top: 8, right: 1010, bottom: 28 },
        { width: 280, height: 120 },
        { width: 1024, height: 768 },
      ),
    ).toEqual({ x: 732, y: 36 });

    const teardown = installHoverPreview();
    const cite = document.createElement("button");
    cite.className = "research-inline-citation";
    cite.dataset.previewTitle = "Cartilage repair trial";
    cite.dataset.previewMeta = "Nature · 2025";
    cite.dataset.previewRetracted = "true";
    cite.getBoundingClientRect = () => ({ left: 100, top: 200, right: 180, bottom: 220 } as DOMRect);
    document.body.appendChild(cite);

    cite.dispatchEvent(new MouseEvent("pointerover", { bubbles: true }));
    const tip = document.getElementById("osd-hover-preview")!;
    expect(tip.hidden).toBe(false);
    expect(tip.textContent).toContain("Cartilage repair trial");
    expect(tip.textContent).toContain("Nature · 2025");

    (globalThis as { peekArtifactRef?: (id: string) => unknown }).peekArtifactRef = () => ({
      id: "art-1",
      filename: "volcano.png",
      contentType: "image/png",
      sizeBytes: 2048,
    });
    const art = document.createElement("button");
    art.className = "osd-art-ref";
    art.dataset.artifactRef = "art-1";
    art.getBoundingClientRect = () => ({ left: 150, top: 220, right: 210, bottom: 240 } as DOMRect);
    document.body.appendChild(art);

    art.dispatchEvent(new MouseEvent("pointerover", { bubbles: true }));
    expect(tip.textContent).toContain("volcano.png");

    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    expect(tip.hidden).toBe(true);
    teardown();
  });

  it("stacks multiple toasts inside #workbench-toast and hides cleanly when dismissed", () => {
    showToast("First notice");
    showToast("Second error", true, { label: "Retry", run: vi.fn() });
    const host = document.getElementById("workbench-toast")!;
    expect(host.hidden).toBe(false);
    expect(host.dataset.count).toBe("2");
    expect(host.getAttribute("role")).toBe("alert");
    const cards = host.querySelectorAll(".osd-toast-card");
    expect(cards).toHaveLength(2);
    expect(cards[0]?.textContent).toContain("Second error");
    expect(cards[1]?.textContent).toContain("First notice");

    clearToasts();
    expect(host.hidden).toBe(true);
  });

  it("renders ReadingRingMenu only on scrollable sessions and opens the outline popover", () => {
    const msgs = document.createElement("div");
    msgs.id = "messages";
    const prompt = document.createElement("div");
    prompt.className = "msg user";
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.textContent = "Analyze RNA-seq counts";
    const scrolledTo = vi.fn();
    bubble.scrollIntoView = scrolledTo;
    prompt.appendChild(bubble);
    msgs.appendChild(prompt);
    document.body.appendChild(msgs);

    const mount = document.createElement("div");
    document.body.appendChild(mount);
    render(h(ReadingRingMenu, {}), mount);
    expect(document.getElementById("osd-reading-ring")).toBeNull();

    updateReadingProgress(0.42, true);
    render(h(ReadingRingMenu, {}), mount);
    const ring = document.getElementById("osd-reading-ring")!;
    expect(ring.textContent).toContain("42%");
    ring.click();
    render(h(ReadingRingMenu, {}), mount);
    const outlineBtn = mount.querySelector<HTMLButtonElement>(".osd-reading-menu-item")!;
    expect(outlineBtn.textContent).toContain("Analyze RNA-seq counts");
    outlineBtn.click();
    expect(scrolledTo).toHaveBeenCalledOnce();
    render(null, mount);
  });

  it("keeps .model-options-pop positioned absolutely without relative override in motion.css", () => {
    const cssPath = resolve(__dirname, "../../styles/motion.css");
    const css = readFileSync(cssPath, "utf8");
    const relativeBlockMatch = css.match(/\.model-picker-list[\s\S]*?\{[^}]*position:\s*relative/m);
    expect(relativeBlockMatch).not.toBeNull();
    expect(relativeBlockMatch?.[0]).not.toContain(".model-options-pop");
  });

  it("sets spring fallback slide geometry variables cleanly under jsdom", () => {
    const container = document.createElement("div");
    const item = document.createElement("button");
    item.getBoundingClientRect = () => ({ left: 20, top: 8, width: 64, height: 28, right: 84, bottom: 36 } as DOMRect);
    container.getBoundingClientRect = () => ({ left: 10, top: 2, width: 200, height: 40, right: 210, bottom: 42 } as DOMRect);
    container.appendChild(item);
    document.body.appendChild(container);

    syncSlideContainer(container, item);
    expect(container.style.getPropertyValue("--osd-slide-x")).toBe("10px");
    expect(container.style.getPropertyValue("--osd-slide-y")).toBe("6px");
    expect(container.style.getPropertyValue("--osd-slide-w")).toBe("64px");
    expect(container.style.getPropertyValue("--osd-slide-h")).toBe("28px");
    expect(container.style.getPropertyValue("--osd-slide-sx")).toBe("1");
    expect(container.style.getPropertyValue("--osd-slide-sy")).toBe("1");
  });

  it("wires 3D folder flap tilt and full-width workspace #conv-title rules", () => {
    const motionCss = readFileSync(resolve(__dirname, "../../styles/motion.css"), "utf8");
    const osdCss = readFileSync(resolve(__dirname, "../../styles/osd.css"), "utf8");
    expect(motionCss).toMatch(/\.folder-card:hover\s+\.folder-flap[\s\S]*rotateX\(/m);
    expect(osdCss).toMatch(/#workspace\s+#tab-session\s*\{[^}]*max-width:\s*none/m);
    expect(osdCss).toMatch(/#workspace\s+#tab-session\s+#conv-title\s*\{[^}]*width:\s*100%/m);
  });

  it("ignores unrelated DOM mutations inside #messages in installWorkbenchMotion", async () => {
    const msgs = document.createElement("div");
    msgs.id = "messages";
    const nav = document.createElement("nav");
    nav.className = "side-nav";
    const sidebar = document.createElement("div");
    sidebar.id = "sidebar";
    const navBtn = document.createElement("button");
    navBtn.className = "side-nav-item active";
    navBtn.getBoundingClientRect = () => ({ left: 0, top: 0, width: 80, height: 32, right: 80, bottom: 32 } as DOMRect);
    nav.getBoundingClientRect = () => ({ left: 0, top: 0, width: 200, height: 200, right: 200, bottom: 200 } as DOMRect);
    nav.appendChild(navBtn);
    sidebar.appendChild(nav);
    document.body.append(sidebar, msgs);

    const teardown = installWorkbenchMotion();
    const spy = vi.spyOn(navBtn, "getBoundingClientRect");
    spy.mockClear();

    const p = document.createElement("p");
    p.className = "stream-chunk";
    msgs.appendChild(p);
    await new Promise((r) => setTimeout(r, 40));
    expect(spy).not.toHaveBeenCalled();

    teardown();
  });

  it("translates .osd-odo-track by --osd-digit in motion.css and supports grouped formatting", () => {
    const motionCss = readFileSync(resolve(__dirname, "../../styles/motion.css"), "utf8");
    const odoTrackMatch = motionCss.match(/\.osd-odo-track\s*\{[^}]*\}/m);
    expect(odoTrackMatch).not.toBeNull();
    expect(odoTrackMatch?.[0]).toContain("translateY(calc(var(--osd-digit");

    const host = document.createElement("div");
    document.body.appendChild(host);
    render(
      h(
        "div",
        null,
        h(AnimatedNumber, { value: 24840, grouped: true }),
        "|",
        h(AnimatedNumber, { value: 1234.5, decimals: 1, grouped: true }),
      ),
      host,
    );
    expect(host.textContent).toBe("24,840|1,234.5");
    render(null, host);
  });

  it("suppresses dual-layer :hover background on sliding sidebar nav and avoids overshooting color transitions", () => {
    const motionCss = readFileSync(resolve(__dirname, "../../styles/motion.css"), "utf8");
    expect(motionCss).toContain("#sidebar .side-nav[data-slide-ready=\"true\"] .side-nav-item:hover");
    expect(motionCss).toContain("#session-list[data-slide-ready=\"true\"] .session:hover");
    expect(motionCss).toContain(".dash-run-tabs::before");
    expect(motionCss).toContain(".osd-segments::before");
    expect(motionCss).not.toMatch(/transition:\s*[^;]*background-color\s+[\d.]+m?s\s+var\(--osd-spring-snappy/);
    expect(motionCss).not.toMatch(/\.side-nav-item:hover\s*\{\s*transform:\s*translateX/);

    const container = document.createElement("div");
    const btn = document.createElement("button");
    btn.getBoundingClientRect = () => ({ left: 0, top: 40, width: 120, height: 32, right: 120, bottom: 72 } as DOMRect);
    container.getBoundingClientRect = () => ({ left: 0, top: 0, width: 140, height: 200, right: 140, bottom: 200 } as DOMRect);
    container.appendChild(btn);
    document.body.appendChild(container);
    syncSlideContainer(container, null);
    expect(container.style.getPropertyValue("--osd-slide-opacity")).toBe("0");
    syncSlideContainer(container, btn);
    expect(container.style.getPropertyValue("--osd-slide-opacity")).toBe("1");
    expect(container.style.getPropertyValue("--osd-slide-y")).toBe("40px");

    const prevMatchMedia = window.matchMedia;
    window.matchMedia = ((query: string) =>
      ({ matches: query.includes("prefers-reduced-motion") }) as MediaQueryList);
    try {
      const idle = document.createElement("div");
      document.body.appendChild(idle);
      syncSlideContainer(idle, null);
      expect(idle.dataset.slideReady).toBe("true");
      expect(idle.style.getPropertyValue("--osd-slide-opacity")).toBe("0");
    } finally {
      window.matchMedia = prevMatchMedia;
    }
  });
});
