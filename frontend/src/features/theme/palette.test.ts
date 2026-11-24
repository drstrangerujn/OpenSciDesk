// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it } from "vitest";
import {
  PALETTES,
  PALETTE_STORAGE_KEY,
  applyPalette,
  getPalette,
  isPaletteId,
  resetPaletteCache,
  setPalette,
} from "./palette";

const here = dirname(fileURLToPath(import.meta.url));
const css = readFileSync(join(here, "../../styles/palettes.css"), "utf8");
const bootstrap = readFileSync(join(here, "../../../../openai4s/server/webui/theme-bootstrap.js"), "utf8");

afterEach(() => {
  localStorage.clear();
  document.documentElement.removeAttribute("data-palette");
  resetPaletteCache();
});

describe("color palettes", () => {
  it("defaults to the built-in palette without writing an attribute", () => {
    expect(getPalette()).toBe("default");
    applyPalette();
    expect(document.documentElement.hasAttribute("data-palette")).toBe(false);
  });

  it("persists a pick and applies it to <html>", () => {
    setPalette("grove");
    expect(localStorage.getItem(PALETTE_STORAGE_KEY)).toBe("grove");
    expect(document.documentElement.getAttribute("data-palette")).toBe("grove");
    resetPaletteCache();
    expect(getPalette()).toBe("grove");
    setPalette("default");
    expect(localStorage.getItem(PALETTE_STORAGE_KEY)).toBeNull();
    expect(document.documentElement.hasAttribute("data-palette")).toBe(false);
  });

  it("rejects unknown ids", () => {
    localStorage.setItem(PALETTE_STORAGE_KEY, "neon");
    expect(getPalette()).toBe("default");
    expect(isPaletteId("neon")).toBe(false);
    setPalette("neon");
    expect(document.documentElement.hasAttribute("data-palette")).toBe(false);
  });

  it("rejects the removed t3-chat id instead of trusting an old stored pick", () => {
    expect(PALETTES.some((row) => (row.id as string) === "t3-chat")).toBe(false);
    expect(isPaletteId("t3-chat")).toBe(false);
    localStorage.setItem(PALETTE_STORAGE_KEY, "t3-chat");
    expect(getPalette()).toBe("default");
    setPalette("t3-chat");
    expect(localStorage.getItem(PALETTE_STORAGE_KEY)).toBeNull();
    expect(document.documentElement.hasAttribute("data-palette")).toBe(false);
  });

  it("every non-default palette has light and dark token sets in CSS and in the bootstrap allow-list", () => {
    for (const p of PALETTES.filter((row) => row.id !== "default")) {
      expect(css).toContain(`html[data-palette="${p.id}"] {`);
      expect(css).toContain(`html[data-palette="${p.id}"][data-theme="dark"] {`);
      expect(bootstrap).toContain(p.id);
    }
    expect(css).not.toMatch(/@import|https:\/\//);
  });
});
