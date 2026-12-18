/**
 * 3Dmol structure viewer. Port of app.js:9610-9673.
 *
 * Lazy script-tag injection of the vendored copy. If it is unavailable,
 * the same bounded coordinate read supplies a text preview.
 */

import { _molView, _molViewer } from "../stores/artifacts";
import { currentId } from "../stores/session";
import { api, ApiError, fetchArtifactText, isArtifactReadAborted, previewReadSignal } from "../features/artifacts/api";
import { artifactBinding } from "../features/artifacts/cache";
import { addComposerStructuredRef } from "../features/send/composer-context";
import type { ArtifactRow } from "../features/artifacts/types";
import { filesT, readFailureText } from "../features/artifacts/copy";
import { loadArtifacts } from "../features/artifacts/load";
import { esc } from "../features/md/esc";
import { hint } from "../features/sessions/chrome";
import { themeIsDark } from "../features/theme/theme";
import { el } from "./dom";
import { translate } from "./host";
import "../styles/canvas-tools.css";

export const MOL_VENDOR_SRC = "/static/vendor/3Dmol-min.js";

export type MolAtom = {
  atom?: string; name?: string; resn?: string; resi?: string | number; chain?: string;
  hetflag?: boolean; x?: number; y?: number; z?: number;
  elem?: string; altLoc?: string; icode?: string; model?: string | number; b?: number;
};

type MolSelection = Record<string, unknown>;

type MolModel = {
  selectedAtoms?: (sel: MolSelection) => MolAtom[];
};

type MolViewer = {
  clear?: () => void;
  getRenderer?: () => { getContext?: () => WebGLRenderingContext | WebGL2RenderingContext | null };
  setBackgroundColor?: (color: string) => void;
  addModel: (data: string, fmt: string) => MolModel;
  removeAllSurfaces?: () => void;
  setStyle: (sel: MolSelection, style: Record<string, unknown>) => void;
  addSurface?: (typ: unknown, opts: Record<string, unknown>, sel?: MolSelection) => void | PromiseLike<unknown>;
  getView?: () => number[];
  setView?: (view: number[]) => void;
  pngURI?: () => string;
  addLabel?: (text: string, style: Record<string, unknown>) => unknown;
  removeAllLabels?: () => void;
  setClickable?: (sel: MolSelection, clickable: boolean, pick: (atom: MolAtom) => void) => void;
  zoomTo: (selection?: MolSelection) => void;
  render: () => void;
};

type Mol3D = {
  createViewer: (el: HTMLElement, opts: { backgroundColor: string }) => MolViewer;
  SurfaceType?: { VDW?: unknown };
};

const WATER = ["HOH", "WAT", "DOD"];

type Coordinate = MolAtom & { x: number; y: number; z: number };
type Contact = { residue: Coordinate; ligand: Coordinate; distance: number };
const POCKET_RADIUS = 5;

function validCoordinate(atom: MolAtom): atom is Coordinate {
  return Number.isFinite(atom.x) && Number.isFinite(atom.y) && Number.isFinite(atom.z);
}

function isLigand(atom: MolAtom): boolean {
  return !!atom.hetflag && !WATER.includes(atom.resn?.trim().toUpperCase() ?? "");
}

function isHeavy(atom: MolAtom): boolean {
  const element = atom.elem?.trim().toUpperCase();
  if (element) return !["H", "D", "T"].includes(element);
  return !/^\d*[HDT]/i.test((atom.atom || atom.name || "").trim());
}

function residueKey(atom: MolAtom): string {
  return JSON.stringify([atom.model, atom.chain, atom.resi, atom.icode, atom.resn]);
}

function atomName(atom: MolAtom): string {
  return atom.atom || atom.name || "—";
}

function residueName(atom: MolAtom): string {
  return `${atom.resn?.trim() ?? ""}${atom.resi ?? ""}${atom.icode?.trim() ?? ""}` || "—";
}

function chainName(atom: MolAtom): string { return atom.chain?.trim() || "—"; }

export function atomDistance(a: MolAtom, b: MolAtom): number | null {
  return validCoordinate(a) && validCoordinate(b) ? Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z) : null;
}

/** Minimum heavy-atom distance per receptor residue in the selected model. */
export function pocketContacts(atoms: MolAtom[], ligands: MolAtom[]): Contact[] {
  const grid = new Map<string, Coordinate[]>();
  const eligible = (a: MolAtom) => validCoordinate(a) && isHeavy(a) &&
    (!a.altLoc || ["", "A", "."].includes(a.altLoc.trim()));
  const coordinate = (value: number) => Math.floor(value / POCKET_RADIUS);
  for (const atom of atoms) {
    if (atom.hetflag || !validCoordinate(atom) || !eligible(atom)) continue;
    const key = [atom.model ?? "", coordinate(atom.x), coordinate(atom.y), coordinate(atom.z)].join(":");
    const bucket = grid.get(key);
    if (bucket) bucket.push(atom);
    else grid.set(key, [atom]);
  }
  const nearest = new Map<string, Contact>();
  for (const ligand of ligands) {
    if (!isLigand(ligand) || !validCoordinate(ligand) || !eligible(ligand)) continue;
    const x = coordinate(ligand.x), y = coordinate(ligand.y), z = coordinate(ligand.z);
    for (let dx = -1; dx <= 1; dx++) for (let dy = -1; dy <= 1; dy++) for (let dz = -1; dz <= 1; dz++) {
      const bucket = grid.get([ligand.model ?? "", x + dx, y + dy, z + dz].join(":"));
      if (!bucket) continue;
      for (const residue of bucket) {
        const distance = atomDistance(residue, ligand)!;
        if (distance >= POCKET_RADIUS) continue;
        const key = residueKey(residue);
        if (distance < (nearest.get(key)?.distance ?? POCKET_RADIUS)) nearest.set(key, { residue, ligand, distance });
      }
    }
  }
  return [...nearest.values()].sort((a, b) => a.distance - b.distance);
}

export function structureScoreLabel(source: string): "pLDDT" | "B-factor (Å²)" {
  // Numerical overlap with [0,100] is common in crystallographic temperature factors.
  const header = source.slice(0, 24000).split(/\r?\n/).filter((line) =>
    /^(?:HEADER|TITLE |REMARK|COMPND|AUTHOR|EXPDTA|data_|_software\.|_struct\.title)/i.test(line));
  const explicit = header.some((line) => /\b(?:AlphaFold(?:2|3)?|ColabFold|Boltz(?:-[12])?|ESMFold)\b/i.test(line));
  const cif = /(?:^|\n)_ma_qa_metric\.(?:type|name)\s+['"]?pLDDT\b/i.test(source.slice(0, 24000));
  return explicit || cif ? "pLDDT" : "B-factor (Å²)";
}

export function formatDockingViewPrompt(filename: string, view: number[], pickedResidue?: string): string {
  return [
    `请参考 ${filename} 的当前 3D 视角，调整观察角度或重绘对接图。`,
    view.length ? `相机参数（3Dmol getView）${JSON.stringify(view)}` : "",
    pickedResidue ? `选中残基 ${pickedResidue}` : "",
  ].filter(Boolean).join("\n");
}

async function uploadDockingSnapshot(frameId: string, filename: string, uri: string): Promise<void> {
  const data = /^data:(image\/[\w.+-]+);base64,(.+)$/i.exec(uri);
  if (!data?.[1] || !data[2]) return;
  const mime = data[1], base64 = data[2];
  const bytes = Uint8Array.from(atob(base64), (character) => character.charCodeAt(0));
  const name = `${filename.replace(/\.[^.]+$/, "")}-view-${Date.now()}.png`;
  const form = new FormData();
  form.append("file", new Blob([bytes], { type: mime }), name);
  try {
    await api(`/frames/${encodeURIComponent(frameId)}/uploads`, { method: "POST", headers: {}, body: form });
  } catch (error) {
    // Older servers accept session uploads through the shared JSON endpoint.
    if (!(error instanceof ApiError) || ![404, 405, 415].includes(error.status)) throw error;
    await api("/uploads", {
      method: "POST",
      body: JSON.stringify({ frame_id: frameId, filename: name, content_base64: base64 }),
    });
  }
  await loadArtifacts(frameId);
}

function molApi(): Mol3D | undefined {
  const g = globalThis as unknown as { $3Dmol?: Mol3D; window?: { $3Dmol?: Mol3D } };
  return g.$3Dmol || (g.window && g.window.$3Dmol);
}

function preFallback(view: HTMLElement, text: string): void {
  view.innerHTML = "<pre style='padding:16px'>" + esc(text.slice(0, 8000)) + "</pre>";
}

type MolSession = {
  view: HTMLElement;
  controller: AbortController;
  viewer: MolViewer | null;
  detach: () => void;
  /** The artifact whose structure this scene shows; "" for anonymous mounts. */
  artifactId: string;
  /** Closure over the live style/visibility state, for teardown capture. */
  captureState?: () => MolViewState;
};
/** Dock and fullscreen own separate reads and scenes. */
const molSessions = new Map<HTMLElement, MolSession>();

// ─── per-artifact view persistence (Wave 3A) ────────────────────────────────

/** What a returning structure should look like when the user reopens it. */
export type MolViewState = {
  camera?: number[];
  style?: string;
  chosenStyle?: boolean;
  hiddenChains?: string[];
  hiddenLigands?: string[];
  activeLigand?: string;
  coloring?: boolean;
};

/** Bounded per-artifact cache: reopening a structure restores the last view. */
const MOL_VIEW_LIMIT = 24;
const molViews = new Map<string, MolViewState>();

export function rememberMolView(artifactId: string, state: MolViewState): void {
  if (!artifactId || !state) return;
  molViews.delete(artifactId);
  molViews.set(artifactId, state);
  while (molViews.size > MOL_VIEW_LIMIT) {
    const oldest = molViews.keys().next().value;
    if (oldest === undefined) break;
    molViews.delete(oldest);
  }
}

export function molViewFor(artifactId: string): MolViewState | undefined {
  return molViews.get(artifactId);
}

/** Tests and session resets drop the remembered views. */
export function forgetMolViews(): void {
  molViews.clear();
}

function syncMolBridge(): void {
  // Opening order, not asynchronous completion order, selects the bridge.
  const latest = [...molSessions.values()].filter((session) => session.viewer).at(-1);
  _molViewer.value = latest?.viewer ?? null;
  _molView.value = latest?.view ?? null;
}

export function molRetheme(dark: boolean): void {
  for (const session of molSessions.values()) {
    if (!session.view.isConnected || session.controller.signal.aborted) continue;
    try {
      session.viewer?.setBackgroundColor?.(dark ? "#1c1c19" : "white");
      session.viewer?.render();
    } catch {
      /* one disposed renderer must not prevent the other view updating */
    }
  }
}
/** The one in-flight load of the vendored script, shared by every caller. */
let molScript: Promise<boolean> | null = null;

function loadMolScript(): Promise<boolean> {
  if (!molScript) {
    molScript = new Promise<boolean>((resolve) => {
      // Vendored copy only. This frame has access to the session cookie.
      const s = el("script");
      s.src = MOL_VENDOR_SRC;
      s.onload = () => resolve(true);
      s.onerror = () => {
        // A later structure may try again; this one falls back to text.
        molScript = null;
        resolve(false);
      };
      document.head.appendChild(s);
    });
  }
  return molScript;
}

/* Release only the closing view's WebGL context. An omitted root closes all
   viewers for the legacy session-switch hook; null means no matching view. */
export function molTeardown(root?: Element | null): void {
  if (root === null) return;
  for (const [container, session] of molSessions) {
    if (root && container.isConnected && root !== container && !root.contains(container)) continue;
    molSessions.delete(container);
    // Capture the live view BEFORE clearing: reopening the same artifact
    // restores camera, style and visibility instead of resetting them.
    if (session.artifactId) {
      try {
        const camera = session.viewer?.getView?.();
        const state = session.captureState?.() ?? {};
        rememberMolView(session.artifactId, {
          ...state,
          ...(Array.isArray(camera) && camera.length ? { camera } : {}),
        });
      } catch {
        /* capture is best-effort; teardown must always proceed */
      }
    }
    session.detach();
    session.controller.abort();
    try {
      session.viewer?.clear?.();
    } catch {
      /* already gone */
    }
    try {
      const cvs = session.view.querySelector("canvas");
      // Current 3Dmol can render through an OffscreenCanvas; its visible
      // canvas then only has a bitmaprenderer, not the owning GL context.
      const gl = session.viewer?.getRenderer?.().getContext?.() ||
        cvs?.getContext("webgl2") || cvs?.getContext("webgl") || cvs?.getContext("experimental-webgl");
      const ext = gl && (gl as WebGLRenderingContext).getExtension("WEBGL_lose_context");
      // 3Dmol shares its offscreen context across renderers. Its remaining
      // viewers still need that context even after this scene was cleared.
      const shared = gl && [...molSessions.values()].some(
        (other) => other.viewer?.getRenderer?.().getContext?.() === gl,
      );
      if (ext && !shared) ext.loseContext();
    } catch {
      /* canvas gone */
    }
  }
  // Keep the compatibility bridge pointed at a surviving viewer.
  syncMolBridge();
}

/** app.js:9622-9673 — container-agnostic, style selector, atom count, download, label. */
export function molecule(container: HTMLElement, url: string, nm: string, artifact?: ArtifactRow): void {
  molTeardown(container);
  const controller = new AbortController();
  const signal = controller.signal;
  container.replaceChildren();
  const wrap = el("div", "mol-wrap");
  const bar = el("div", "mol-bar");
  let cur = "cartoon";
  let chosenStyle = false;
  const pills: Record<string, HTMLButtonElement> = {};
  const selectStyle = (style: string): void => {
    cur = style;
    for (const [value, pill] of Object.entries(pills)) {
      pill.className = "mol-style" + (value === style ? " on" : "");
      pill.setAttribute("aria-pressed", String(value === style));
    }
    applyStyle(style);
  };
  (
    [
      ["docking", "对接口袋"],
      ["cartoon", "Cartoon"],
      ["stick", "Stick"],
      ["sphere", "Sphere"],
      ["surface", "Surface"],
      ["line", "Line"],
    ] as Array<[string, string]>
  ).forEach(([val, lab]) => {
    const b = el("button", "mol-style" + (val === cur ? " on" : ""), lab);
    b.type = "button";
    b.setAttribute("aria-pressed", String(val === cur));
    b.onclick = () => {
      chosenStyle = true;
      selectStyle(val);
    };
    pills[val] = b;
    bar.appendChild(b);
  });
  const cnt = el("span", "mol-count", "");
  bar.appendChild(cnt);
  const capture = el("button", "mol-capture", "引用视角调整");
  capture.type = "button";
  capture.title = "捕获当前 3D 视角与截图，交给 AI 调整角度或重绘对接图";
  capture.disabled = true;
  bar.appendChild(capture);
  const visibility = el("div", "mol-bar");
  const chains = el("div", "renderer-controls");
  const ligands = el("div", "renderer-controls");
  const measures = el("ol", "mol-measurements");
  const contacts = el("div", "mol-contacts");
  const measure = el("button", "mol-style", "测距 (Å)");
  const score = el("button", "mol-style");
  const scoreNote = el("span", "renderer-note");
  measure.type = score.type = "button";
  measure.disabled = score.disabled = true;
  measure.setAttribute("aria-pressed", "false");
  score.setAttribute("aria-pressed", "false");
  visibility.appendChild(chains);
  visibility.appendChild(ligands);
  visibility.appendChild(measure);
  visibility.appendChild(score);
  visibility.appendChild(scoreNote);
  const view = el("div", "mol-view");
  const foot = el("div", "mol-foot", translate("mol.foot"));
  const picked = el("span", "mol-picked");
  picked.setAttribute("aria-live", "polite");
  const clearLabel = el("button", "mol-clear-label", "清标签");
  clearLabel.type = "button";
  clearLabel.hidden = true;
  foot.appendChild(picked);
  foot.appendChild(clearLabel);
  wrap.appendChild(bar);
  wrap.appendChild(visibility);
  wrap.appendChild(view);
  wrap.appendChild(foot);
  wrap.appendChild(measures);
  wrap.appendChild(contacts);
  container.appendChild(wrap);
  const parentSignal = previewReadSignal(container);
  const onClose = () => molTeardown(container);
  const artifactId = (artifact && artifact.id) || "";
  const captureState = (): MolViewState => ({
    style: cur,
    chosenStyle,
    hiddenChains: [...hiddenChains],
    hiddenLigands: [...hiddenLigands],
    activeLigand,
    coloring,
  });
  const session: MolSession = {
    view, controller, viewer: null,
    detach: () => parentSignal?.removeEventListener("abort", onClose),
    artifactId,
    captureState,
  };
  molSessions.set(container, session);
  parentSignal?.addEventListener("abort", onClose, { once: true });
  if (parentSignal?.aborted) {
    onClose();
    return;
  }
  const fmt = nm.split(".").pop()?.toLowerCase() || "pdb";
  let viewer: MolViewer | null = null;
  let caOnly = false;
  let hasLigand = false;
  const hiddenChains = new Set<string>();
  const hiddenLigands = new Set<string>();
  const ligandGroups = new Map<string, MolAtom[]>();
  let atoms: MolAtom[] = [];
  let activeLigand = "";
  let pickedAtom: MolAtom | undefined;
  let measuredAtom: Coordinate | undefined;
  let measuring = false;
  let coloring = false;
  let scoreLabel: ReturnType<typeof structureScoreLabel> = "B-factor (Å²)";
  let bMin = 0, bMax = 0;
  let measurementCount = 0;
  let surfaceRequest = 0;
  const receptorVisible = (a: MolAtom) => !a.hetflag && !hiddenChains.has(chainName(a));
  const ligandVisible = (a: MolAtom) => isLigand(a) && !hiddenLigands.has(residueKey(a)) && !hiddenChains.has(chainName(a));
  const ligand = { predicate: (a: MolAtom) => ligandVisible(a) && (!activeLigand || residueKey(a) === activeLigand) };
  const receptor = { hetflag: false, predicate: receptorVisible };

  function selectAtom(atom: MolAtom, distance?: number): void {
    if (!viewer) return;
    pickedAtom = atom;
    const label = residueName(atom);
    picked.textContent = `链 ${chainName(atom)} · ${label} · ${atomName(atom)}${distance == null ? "" : " · " + distance.toFixed(2) + " Å"}`;
    clearLabel.hidden = false;
    if (measurementCount === 0) viewer.removeAllLabels?.();
    viewer.addLabel?.(label, { position: atom, fontSize: 12, backgroundOpacity: 0.85, inFront: true });
    viewer.render();
  }

  function paintContacts(): void {
    contacts.replaceChildren();
    if (!activeLigand) return;
    const group = (ligandGroups.get(activeLigand) ?? []).filter(ligandVisible);
    if (!group.length) return;
    const rows = pocketContacts(atoms.filter(receptorVisible), group);
    const details = el("details");
    details.appendChild(el("summary", null, `口袋接触 < 5.0 Å · ${rows.length} 个残基 · ${residueName(group[0]!)}`));
    const body = el("div");
    body.style.maxHeight = "260px";
    body.style.overflow = "auto";
    const table = el("table", "sheet");
    const header = el("tr");
    for (const heading of ["Chain", "Resn Resi", "Atom", "Dist Å"]) header.appendChild(el("th", null, heading));
    table.appendChild(header);
    rows.slice(0, 200).forEach(({ residue, ligand, distance }) => {
      const tr = el("tr");
      const select = el("button", "outline-btn small", residueName(residue));
      select.onclick = () => {
        selectAtom(residue, distance);
        const key = residueKey(residue);
        viewer?.zoomTo({ predicate: (a: MolAtom) => residueKey(a) === key });
        applyStyle(cur);
      };
      tr.appendChild(el("td", null, chainName(residue)));
      const cell = el("td"); cell.appendChild(select); tr.appendChild(cell);
      tr.appendChild(el("td", null, atomName(residue) + " ↔ " + atomName(ligand)));
      tr.appendChild(el("td", null, distance.toFixed(2)));
      table.appendChild(tr);
    });
    if (rows.length > 200) body.appendChild(el("div", "renderer-note", "显示距离最近的 200 个残基。"));
    body.appendChild(table);
    details.appendChild(body);
    contacts.appendChild(details);
  }

  function scoreColor(atom: MolAtom): string {
    const b = atom.b;
    if (b == null || !Number.isFinite(b)) return "#777777";
    if (scoreLabel === "pLDDT") return b >= 90 ? "#0053D6" : b >= 70 ? "#65CBF3" : b >= 50 ? "#FFDB13" : "#FF7D45";
    return `hsl(${225 - 205 * (b - bMin) / (bMax - bMin || 1)} 72% 44%)`;
  }

  measure.onclick = () => {
    measuring = !measuring;
    measuredAtom = undefined;
    measure.setAttribute("aria-pressed", String(measuring));
    measure.className = "mol-style" + (measuring ? " on" : "");
    measure.textContent = measuring ? "测距 (Å) · 选择两个原子" : "测距 (Å)";
  };
  score.onclick = () => {
    coloring = !coloring;
    score.setAttribute("aria-pressed", String(coloring));
    score.className = "mol-style" + (coloring ? " on" : "");
    scoreNote.textContent = !coloring ? "" : scoreLabel === "pLDDT"
      ? "≥90 深蓝 · 70–90 浅蓝 · 50–70 黄 · <50 橙"
      : `${bMin.toFixed(1)} Å²（蓝）至 ${bMax.toFixed(1)} Å²（红）`;
    applyStyle(cur);
  };

  clearLabel.onclick = () => {
    viewer?.removeAllLabels?.();
    picked.textContent = "";
    pickedAtom = undefined;
    measuredAtom = undefined;
    measurementCount = 0;
    measures.replaceChildren();
    applyStyle(cur);
    clearLabel.hidden = true;
    viewer?.render();
  };
  capture.onclick = () => {
    if (!viewer) return;
    const composer = document.getElementById("composer") as HTMLTextAreaElement | null;
    if (!composer) return;
    const frameId = currentId.value;
    let camera: number[] = [];
    try { camera = viewer.getView?.() ?? []; } catch { /* reference the structure by name */ }
    const binding = artifact && artifactBinding(artifact);
    const prompt = [
      formatDockingViewPrompt(nm, camera, picked.textContent || undefined),
      binding?.version_id ? `结构版本 ${binding.version_id}` : "",
    ].filter(Boolean).join("\n");
    composer.value += (composer.value.trim() ? "\n\n" : "") + prompt;
    composer.dispatchEvent(new Event("input", { bubbles: true }));
    composer.focus();
    hint("已将 3D 视角加入输入框");
    // Wave 3A: the quote also lands as a structured chip, so clicking it
    // reopens this exact structure (and `mol:` view) via openArtifactAt.
    if (artifactId && binding?.artifact_id) {
      const locator: Record<string, unknown> = { kind: "mol" };
      if (pickedAtom) {
        locator.chain = chainName(pickedAtom);
        locator.residue = residueName(pickedAtom);
      }
      if (camera.length) locator.view = camera;
      addComposerStructuredRef({
        key: `mol:${artifactId}:${binding.version_id ?? ""}:${camera.join(",")}:${picked.textContent || ""}`,
        artifact_id: binding.artifact_id,
        version_id: binding.version_id ?? null,
        filename: nm,
        locator,
        label: pickedAtom ? `3D 视角 · ${residueName(pickedAtom)}` : "3D 视角",
        excerpt: prompt,
      });
    }
    if (!frameId) return;
    // Snapshot support is optional. Insert the reference before starting the upload.
    void (async () => {
      const uri = viewer?.pngURI?.() ?? "";
      if (uri.startsWith("data:image/")) await uploadDockingSnapshot(frameId, nm, uri);
    })().catch(() => { /* camera context remains in the composer */ });
  };
  // For coarse / CA-only models (e.g. synthetic backbones) plain cartoon renders
  // nothing, so we draw a trace tube + CA spheres so the structure is never blank.
  const spec = (style: string): Record<string, unknown> => {
    const color = coloring ? { colorfunc: scoreColor } : { colorscheme: "Jmol" };
    if (style === "cartoon") {
      const cartoon = { ...(coloring ? color : { color: "spectrum" }), ...(caOnly ? { style: "trace" } : {}) };
      return caOnly ? { cartoon, sphere: { ...color, radius: 0.5 } } : { cartoon };
    }
    return { [style]: color };
  };
  const applyStyle = (style: string): void => {
    if (!viewer) return;
    const gen = ++surfaceRequest;
    try { viewer.removeAllSurfaces?.(); } catch { /* Surface support is optional. */ }
    const runtime = molApi();
    const docking = style === "docking" && hasLigand;
    viewer.setStyle({}, {});
    viewer.setStyle(receptor, spec(style === "surface" || style === "docking" ? "cartoon" : style));
    const visibleLigand = hiddenChains.size || hiddenLigands.size
      ? { predicate: ligandVisible } : { hetflag: true, not: { resn: WATER } };
    viewer.setStyle(visibleLigand, { stick: { colorscheme: docking ? "greenCarbon" : "Jmol", radius: 0.22 } });
    try {
      const selected = docking && activeLigand && (ligandGroups.get(activeLigand) ?? []).some(ligandVisible);
      if (selected || style === "surface") {
        const selection = selected ? { ...receptor, within: { distance: POCKET_RADIUS, sel: ligand } } : receptor;
        const surface = viewer.addSurface?.(runtime?.SurfaceType?.VDW ?? "VDW", {
          opacity: selected ? 0.52 : 0.85, ...(coloring ? { colorfunc: scoreColor } : {}),
        }, selection);
        void Promise.resolve(surface).then(() => {
          if (surfaceRequest === gen && !stale()) viewer?.render();
        }).catch(() => { /* Surface support is optional. */ });
      }
    } catch { /* Surface support is optional. */ }
    if (pickedAtom && receptorVisible(pickedAtom)) {
      const key = residueKey(pickedAtom);
      viewer.setStyle({ predicate: (atom: MolAtom) => residueKey(atom) === key && receptorVisible(atom) },
        { ...spec("cartoon"), stick: { color: "#E69F00", radius: 0.23 } });
    }
    viewer.render();
  };
  // Superseded by a later structure, or its view was replaced meanwhile.
  const stale = (): boolean => signal.aborted || !view.isConnected;
  /** The bounded read failed (over limit / timeout / HTTP): say so, keep download. */
  const showFailure = (error: unknown): void => {
    if (stale() || isArtifactReadAborted(error)) return;
    view.replaceChildren();
    const card = el("div", "renderer-fallback");
    const text = el("div", "renderer-fallback-text", readFailureText(error));
    text.setAttribute("role", "alert");
    card.appendChild(text);
    const again = el("button", "outline-btn small", filesT("viewer.read.retry"));
    again.onclick = () => {
      molecule(container, url, nm, artifact);
    };
    card.appendChild(again);
    const download = el("a", "outline-btn small", translate("common.download"));
    download.href = url;
    download.setAttribute("download", nm || "artifact");
    card.appendChild(download);
    view.appendChild(card);
  };
  const boot = (): Promise<void> => {
    if (stale()) return Promise.resolve();
    return fetchArtifactText(url, { signal })
      .then((data) => {
        if (stale()) return;
        try {
          const runtime = molApi();
          if (!runtime) {
            preFallback(view, data);
            return;
          }
          viewer = runtime.createViewer(view, {
            backgroundColor: themeIsDark() ? "#1c1c19" : "white",
          });
          session.viewer = viewer;
          syncMolBridge();
          const model = viewer.addModel(data, fmt);
          atoms = [];
          try {
            atoms = model.selectedAtoms ? model.selectedAtoms({}) : [];
          } catch {
            atoms = [];
          }
          const n = atoms.length;
          for (const atom of atoms) {
            if (!isLigand(atom)) continue;
            const key = residueKey(atom);
            const group = ligandGroups.get(key);
            if (group) group.push(atom);
            else ligandGroups.set(key, [atom]);
          }
          activeLigand = ligandGroups.keys().next().value || "";
          hasLigand = !!activeLigand;
          // Wave 3A: a returning structure reopens with its previous style,
          // chain/ligand visibility, coloring and camera — not the defaults.
          const saved = artifactId ? molViewFor(artifactId) : undefined;
          if (saved) {
            if (saved.style && pills[saved.style]) {
              cur = saved.style;
              chosenStyle = !!saved.chosenStyle;
            }
            for (const chain of saved.hiddenChains ?? []) hiddenChains.add(chain);
            for (const key of saved.hiddenLigands ?? []) hiddenLigands.add(key);
            if (saved.activeLigand && ligandGroups.has(saved.activeLigand)) {
              activeLigand = saved.activeLigand;
            }
            coloring = !!saved.coloring;
          }
          const polymer = atoms.filter((atom) => !atom.hetflag);
          const ca = polymer.filter((a) => a.atom === "CA" || a.name === "CA").length;
          caOnly = polymer.length > 0 && ca / polymer.length > 0.8;
          cnt.textContent = n ? n.toLocaleString() + " atoms" : "";
          const chainChips: Array<{ chain: string; el: HTMLElement }> = [];
          for (const chain of [...new Set(atoms.map(chainName))].slice(0, 100)) {
            const chip = el("button", "mol-style on", "链 " + chain);
            chip.setAttribute("aria-pressed", "true");
            chip.onclick = () => {
              if (hiddenChains.has(chain)) hiddenChains.delete(chain);
              else hiddenChains.add(chain);
              chip.setAttribute("aria-pressed", String(!hiddenChains.has(chain)));
              chip.className = "mol-style" + (hiddenChains.has(chain) ? "" : " on");
              applyStyle(cur); paintContacts();
            };
            chains.appendChild(chip);
            chainChips.push({ chain, el: chip });
          }
          for (const { chain, el: chip } of chainChips) {
            if (!hiddenChains.has(chain)) continue;
            chip.setAttribute("aria-pressed", "false");
            chip.className = "mol-style";
          }
          if (hasLigand) {
            const label = el("label", null, "口袋配体 ");
            const select = el("select");
            label.appendChild(select);
            ligands.appendChild(label);
            const ligandChips: Array<{ key: string; el: HTMLElement }> = [];
            for (const [key, group] of [...ligandGroups].slice(0, 100)) {
              const first = group[0]!;
              const name = `${chainName(first)} · ${residueName(first)}`;
              const option = el("option", null, name);
              option.value = key;
              select.appendChild(option);
              const chip = el("button", "mol-style on", name);
              chip.setAttribute("aria-pressed", "true");
              chip.onclick = () => {
                if (hiddenLigands.has(key)) hiddenLigands.delete(key);
                else hiddenLigands.add(key);
                chip.setAttribute("aria-pressed", String(!hiddenLigands.has(key)));
                chip.className = "mol-style" + (hiddenLigands.has(key) ? "" : " on");
                applyStyle(cur); paintContacts();
              };
              ligands.appendChild(chip);
              ligandChips.push({ key, el: chip });
            }
            for (const { key, el: chip } of ligandChips) {
              if (!hiddenLigands.has(key)) continue;
              chip.setAttribute("aria-pressed", "false");
              chip.className = "mol-style";
            }
            select.value = activeLigand;
            select.onchange = () => { activeLigand = select.value; applyStyle(cur); paintContacts(); };
            paintContacts();
          }
          scoreLabel = structureScoreLabel(data);
          score.textContent = scoreLabel;
          let scores = 0;
          for (const atom of polymer) {
            if (typeof atom.b !== "number" || !Number.isFinite(atom.b)) continue;
            if (!scores++) bMin = bMax = atom.b;
            else { bMin = Math.min(bMin, atom.b); bMax = Math.max(bMax, atom.b); }
          }
          score.disabled = scores === 0;
          if (coloring) {
            // Restored coloring state paints the toggle as the user left it.
            score.setAttribute("aria-pressed", "true");
            score.className = "mol-style on";
            scoreNote.textContent = scoreLabel === "pLDDT"
              ? "≥90 深蓝 · 70–90 浅蓝 · 50–70 黄 · <50 橙"
              : `${bMin.toFixed(1)} Å²（蓝）至 ${bMax.toFixed(1)} Å²（红）`;
          }
          measure.disabled = atoms.filter(validCoordinate).length < 2;
          viewer.setClickable?.({}, true, (atom) => {
            if (!viewer || stale() || !receptorVisible(atom) && !ligandVisible(atom)) return;
            if (!measuring) { selectAtom(atom); return; }
            if (!validCoordinate(atom)) return;
            if (!measuredAtom) {
              measuredAtom = atom;
              measure.textContent = "测距 (Å) · 选择第二个原子";
              return;
            }
            const a = measuredAtom;
            const distance = atomDistance(a, atom);
            if (distance == null) return;
            measuredAtom = undefined;
            if (measurementCount >= 20) {
              viewer.removeAllLabels?.();
              measures.replaceChildren();
              measurementCount = 0;
            }
            const value = `d = ${distance.toFixed(2)} Å`;
            viewer.addLabel?.(value, { position: { x: (a.x + atom.x) / 2, y: (a.y + atom.y) / 2, z: (a.z + atom.z) / 2 },
              fontSize: 12, backgroundOpacity: 0.85, inFront: true });
            measures.appendChild(el("li", null, `${chainName(a)} ${residueName(a)} ${atomName(a)} ↔ ${chainName(atom)} ${residueName(atom)} ${atomName(atom)} · ${value}`));
            measurementCount++;
            clearLabel.hidden = false;
            measure.textContent = "测距 (Å) · 选择两个原子";
            viewer.render();
          });
          selectStyle(hasLigand && !chosenStyle ? "docking" : cur);
          // A remembered camera reopens where the user left it; zoomTo() is
          // only the first-open default.
          const remembered = saved?.camera;
          if (remembered && remembered.length) {
            try {
              viewer.setView?.(remembered);
            } catch {
              /* a viewer without setView keeps its default framing */
            }
          } else viewer.zoomTo();
          viewer.render();
          capture.disabled = false;
        } catch {
          preFallback(view, data);
        }
      })
      .catch(showFailure);
  };
  const fb = (): Promise<void> => {
    if (stale()) return Promise.resolve();
    return fetchArtifactText(url, { signal })
      .then((text) => {
        if (stale()) return;
        preFallback(view, text);
      })
      .catch(showFailure);
  };
  if (molApi()) {
    void boot();
    return;
  }
  if (typeof document === "undefined" || !document.head) {
    void fb();
    return;
  }
  // Every structure opened before the script arrives waits on the same tag.
  void loadMolScript().then((loaded) => (loaded ? boot() : fb()));
}
