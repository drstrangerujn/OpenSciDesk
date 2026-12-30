// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { animateCount, resetAnimatedCount } from "../../components/dashboard/animatedCount";
import { PAL, palActions } from "../chrome/palette";
import { ApiError as SessionsApiError } from "../sessions/api";

const SRC = resolve(process.cwd(), "src");

function readSrc(rel: string): string {
  return readFileSync(resolve(SRC, rel), "utf8");
}

describe("2026-12-29 Wave 1 P1/P2 frontend audit regressions", () => {
  it("animateCount uses performance.now() rather than Date.now() when available", () => {
    const el = document.createElement("span");
    const perfNow = vi.spyOn(performance, "now").mockReturnValue(1000);
    const raf = vi.fn(() => 1);
    resetAnimatedCount(el);
    animateCount(el, 1, (n) => String(n), { requestFrame: raf, reducedMotion: () => false });
    animateCount(el, 5, (n) => String(n), { requestFrame: raf, reducedMotion: () => false });
    expect(perfNow).toHaveBeenCalled();
    expect(raf).toHaveBeenCalledTimes(1);
    perfNow.mockRestore();
  });

  it("palActions closes the palette overlay before executing commands", () => {
    const items = palActions();
    expect(items.length).toBeGreaterThanOrEqual(6);
    for (const item of items.slice(0, 6)) {
      const overlay = document.createElement("div");
      document.body.appendChild(overlay);
      PAL.el = overlay;
      PAL.open = true;
      item.run();
      expect(PAL.open).toBe(false);
      expect(PAL.el).toBeNull();
      expect(overlay.isConnected).toBe(false);
    }
  });

  it("project-files imports ApiError from sessions/api (same class thrown by api())", () => {
    const src = readSrc("features/sessions/project-files.ts");
    expect(src).toContain('from "./api"');
    expect(src).not.toContain('from "../artifacts/api"');
    expect(new SessionsApiError({ code: "local_project_folders_only" }, 403)).toBeInstanceOf(
      SessionsApiError,
    );
  });

  it("share dialog aborts hint and close when enable/update/revoke calls fail", () => {
    const src = readSrc("features/sessions/share.ts");
    expect(src).toMatch(/const res = await shareCall\("PUT", `\$\{API\}\/share\/settings`[\s\S]{0,120}if \(!res\) return;/);
    expect(src).toMatch(/const res = await shareCall\("PUT", `\$\{API\}\/shares\/[\s\S]{0,120}if \(!res\) return;/);
    expect(src).toMatch(/const res = await shareCall\("DELETE", `\$\{API\}\/shares\/[\s\S]{0,120}if \(!res\) return;/);
  });

  it("actions conda switcher targets frame-scoped routes instead of missing /kernel/switch", () => {
    const src = readSrc("features/sessions/actions.ts");
    expect(src).toContain("/frames/${encodeURIComponent(frameId)}/environments");
    expect(src).toContain("/frames/${encodeURIComponent(frameId)}/kernel/env");
    expect(src).not.toContain('"/kernel/switch"');
  });

  it("DocxViewerEditor preserves source.path on in_place saves", () => {
    const src = readSrc("features/osd/DocxViewerEditor.tsx");
    expect(src).toMatch(/const nextPath = mode === "copy"[\s\S]{0,120}: source\.path;/);
  });

  it("LatexSplitEditor emits conflict markers instead of silently discarding disk edits", () => {
    const src = readSrc("features/osd/LatexSplitEditor.tsx");
    expect(src).toContain("<<<<<<< LOCAL");
    expect(src).toContain("=======");
    expect(src).toContain(">>>>>>> DISK");
  });

  it("ModelSettings keeps polling loopback login while state is completing", () => {
    const src = readSrc("features/osd/ModelSettings.tsx");
    expect(src).toContain('loginStatus?.state !== "completing"');
  });

  it("AsideDrawer falls back cleanly when crypto.randomUUID is unavailable", () => {
    const src = readSrc("features/aside/AsideDrawer.tsx");
    expect(src).toContain('typeof crypto.randomUUID === "function"');
  });

  it("dashboard folder preview opens project before viewer so viewer is not wiped", () => {
    const src = readSrc("features/sessions/dashboard-folders.ts");
    expect(src).toContain("void openProject(pid).then(() => openViewer(row)).catch(reportFailure);");
  });

  it("sameSnapshot compares review_status and non-string content", () => {
    const src = readSrc("features/messages/open.ts");
    expect(src).toContain("sameField(a?.review_status ?? null, b?.review_status ?? null)");
    expect(src).toContain("sameField(a?.content ?? null, b?.content ?? null)");
    expect(src).toContain("JSON.stringify(a) === JSON.stringify(b)");
  });
});
