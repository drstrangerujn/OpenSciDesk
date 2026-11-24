/**
 * Color palettes, orthogonal to light/dark mode (`theme.ts`).
 *
 * `data-palette` on <html> selects a token set in `styles/palettes.css`; each
 * palette defines both a light and a `[data-theme="dark"]` variant. The
 * default palette writes no attribute, so the built-in tokens in `osd.css`
 * stay the single source for it. `theme-bootstrap.js` applies the saved
 * palette before first paint with the same storage key.
 */

export type PaletteId = "default" | "paper" | "grove" | "ocean" | "ember" | "iris";

/** Preference key shared with `theme-bootstrap.js`. Do not rename. */
export const PALETTE_STORAGE_KEY = "os-palette";

export type PaletteInfo = {
  id: PaletteId;
  zh: string;
  en: string;
  /** Preview swatch: [canvas, sidebar, accent] for light mode. */
  swatch: readonly [string, string, string];
};

export const PALETTES: readonly PaletteInfo[] = [
  { id: "default", zh: "默认", en: "Default", swatch: ["#ffffff", "#f8f9fa", "#1d4ed8"] },
  { id: "paper", zh: "暖纸", en: "Paper", swatch: ["#fdfcf9", "#f4f1ea", "#2c4a78"] },
  { id: "grove", zh: "林荫", en: "Grove", swatch: ["oklch(0.972 0.005 157)", "oklch(0.936 0.015 164)", "oklch(0.523 0.112 158)"] },
  { id: "ocean", zh: "海洋", en: "Ocean", swatch: ["oklch(0.974 0.003 242)", "oklch(0.939 0.012 242)", "oklch(0.537 0.120 247)"] },
  { id: "ember", zh: "余烬", en: "Ember", swatch: ["oklch(0.977 0.003 61)", "oklch(0.942 0.012 51)", "oklch(0.553 0.129 45)"] },
  { id: "iris", zh: "鸢尾", en: "Iris", swatch: ["oklch(0.977 0.004 303)", "oklch(0.941 0.015 300)", "oklch(0.525 0.154 294)"] },
];

const IDS = new Set<string>(PALETTES.map((p) => p.id));

export function isPaletteId(value: unknown): value is PaletteId {
  return typeof value === "string" && IDS.has(value);
}

let palette: PaletteId | undefined;

function storedPalette(): PaletteId {
  try {
    const saved = localStorage.getItem(PALETTE_STORAGE_KEY);
    if (isPaletteId(saved)) return saved;
  } catch {
    /* private-mode / denied storage */
  }
  return "default";
}

export function getPalette(): PaletteId {
  if (palette === undefined) palette = storedPalette();
  return palette;
}

export function applyPalette(id: string = getPalette()): void {
  palette = isPaletteId(id) ? id : "default";
  try {
    const root = document.documentElement;
    if (palette === "default") root.removeAttribute("data-palette");
    else root.setAttribute("data-palette", palette);
  } catch {
    /* no document (SSR/tests) */
  }
}

export function setPalette(id: string): void {
  const next: PaletteId = isPaletteId(id) ? id : "default";
  try {
    if (next === "default") localStorage.removeItem(PALETTE_STORAGE_KEY);
    else localStorage.setItem(PALETTE_STORAGE_KEY, next);
  } catch {
    /* private-mode / denied storage */
  }
  applyPalette(next);
}

/** Test hook: forget the cached choice so the next read hits storage again. */
export function resetPaletteCache(): void {
  palette = undefined;
}
