import { artifactBinding, artifactMetadataTarget } from "../features/artifacts/cache";/**
 * Image annotator. Port of app.js:8965-8993 helpers and 9149-9429.
 *
 * This island owns figure mark-up, zoom/pan, the draft popup, and annotation CRUD.
 */

import { artifacts as artifactsSignal, dockArtifact } from "../stores/artifacts";
import { _annotDraft, annotations, currentId } from "../stores/session";
import { filesT } from "../features/artifacts/copy";
import {
  api,
  apiErrorText,
  artifactMediaType,
  isArtifactReadAborted,
  previewObjectUrl,
  previewReadSignal,
  readArtifactBytes,
  svgElement,
} from "../features/artifacts/api";
import { rendererFailure } from "../features/artifacts/renderers";
import { attachImageReveal } from "../features/artifacts/image-reveal";
import { createDoubleBufferController } from "../features/artifacts/viewer-core/swap.mjs";
import type { DoubleBufferController } from "../features/artifacts/viewer-core/swap.mjs";
import { setViewerPaneDirty } from "../features/artifacts/viewer-session";
import type { ArtifactRow } from "../features/artifacts/types";
import { openViewer } from "../features/artifacts/ui";
import { hint } from "../features/sessions/chrome";
import { LANG } from "../i18n/runtime";
import { $, el, icon, iconEl } from "./dom";
import { translate } from "./host";
import "../styles/canvas-tools.css";

type AnnotationShape = "pin" | "circle" | "rect" | "lasso";
type Point = [number, number];
type AnnotationLocator = {
  shape?: AnnotationShape;
  rel_x?: number;
  rel_y?: number;
  rel_w?: number;
  rel_h?: number;
  points?: Point[];
};

export type Annotation = {
  id?: string;
  annotation_id?: string;
  artifact_id?: string;
  version_id?: string;
  checksum?: string;
  artifact_name?: string;
  number?: number | string;
  body?: string;
  status?: string;
  x?: number;
  y?: number;
  locator?: AnnotationLocator | null;
};

type AnnotStage = HTMLElement & { _artId?: string; _artifactSnapshot?: ArtifactRow };

type AnnotDraft = {
  stage: AnnotStage;
  art: ArtifactRow;
  x: number;
  y: number;
  pin: HTMLElement;
  pop: HTMLElement;
  region?: SVGElement;
};

const clamp = (n: number): number => Math.min(1, Math.max(0, n));
const distance = (a: Point, b: Point): number => Math.hypot(a[0] - b[0], a[1] - b[1]);
const MIN_REGION = 0.015;
const MAX_CLICK = 0.012;

export function normalizeDragRect(start: Point, end: Point) {
  const rel_x = clamp(Math.min(start[0], end[0]));
  const rel_y = clamp(Math.min(start[1], end[1]));
  return {
    rel_x, rel_y,
    rel_w: clamp(Math.max(start[0], end[0])) - rel_x,
    rel_h: clamp(Math.max(start[1], end[1])) - rel_y,
  };
}

export function simplifyLassoPoints(points: readonly Point[]): Point[] {
  const kept: Point[] = [];
  for (const [x, y] of points) {
    if (!Number.isFinite(x) || !Number.isFinite(y)) continue;
    const point: Point = [clamp(x), clamp(y)];
    const last = kept.at(-1);
    if (!last || distance(point, last) >= 0.002) kept.push(point);
  }
  // The polygon closes itself. Keep the endpoint only when it adds geometry.
  if (kept.length > 2 && distance(kept[0]!, kept.at(-1)!) < 0.002) kept.pop();
  if (kept.length <= 128) return kept;
  return Array.from({ length: 128 }, (_, i) => kept[Math.round(i * (kept.length - 1) / 127)]!);
}

export function buildAnnotationLocator(
  shape: AnnotationShape, start: Point, end: Point, path: readonly Point[] = [],
): AnnotationLocator & { rel_x: number; rel_y: number } {
  if (shape === "pin") return { shape, rel_x: clamp(end[0]), rel_y: clamp(end[1]) };
  if (shape !== "lasso") return { shape, ...normalizeDragRect(start, end) };
  const points = simplifyLassoPoints([start, ...path, end]);
  if (!points.length) return { shape, rel_x: 0, rel_y: 0, points };
  const xs = points.map(([x]) => x);
  const ys = points.map(([, y]) => y);
  return {
    shape,
    ...normalizeDragRect([Math.min(...xs), Math.min(...ys)], [Math.max(...xs), Math.max(...ys)]),
    points,
  };
}

function renderRegion(svg: SVGSVGElement | null, locator?: AnnotationLocator | null): SVGElement | undefined {
  if (!svg || !locator?.shape || locator.shape === "pin") return;
  const { rel_x = 0, rel_y = 0, rel_w = 0, rel_h = 0, points } = locator;
  const x = 100 * rel_x, y = 100 * rel_y, w = 100 * rel_w, h = 100 * rel_h;
  const shape = svgElement(
    locator.shape === "circle" ? "ellipse" : locator.shape === "rect" ? "rect" : "polygon");
  if (locator.shape === "circle") {
    shape.setAttribute("cx", String(x + w / 2));
    shape.setAttribute("cy", String(y + h / 2));
    shape.setAttribute("rx", String(Math.max(0.05, w / 2)));
    shape.setAttribute("ry", String(Math.max(0.05, h / 2)));
  } else if (locator.shape === "rect") {
    shape.setAttribute("x", String(x));
    shape.setAttribute("y", String(y));
    shape.setAttribute("width", String(Math.max(0.1, w)));
    shape.setAttribute("height", String(Math.max(0.1, h)));
  } else {
    shape.setAttribute("points", (points ?? []).map(([px, py]) => `${px * 100},${py * 100}`).join(" "));
  }
  shape.setAttribute("class", "annot-region");
  shape.setAttribute("vector-effect", "non-scaling-stroke");
  svg.appendChild(shape);
  return shape;
}

function asAnnotations(value: unknown): Annotation[] {
  return Array.isArray(value) ? (value as Annotation[]) : [];
}

/** app.js:8965 */
export function annotationsFor(artifactId: string): Annotation[] {
  return asAnnotations(annotations.value).filter((x) => x.artifact_id === artifactId);
}

/** app.js:8966 */
export function openAnnotations(): Annotation[] {
  return asAnnotations(annotations.value).filter((x) => x.status === "open");
}

/** app.js:8967 */
export function annotationId(an: Annotation | null | undefined): string | undefined {
  const id = an && (an.id || an.annotation_id);
  return id == null ? undefined : String(id);
}

/* The one place that decides what a pin's status is for display. `reserved`
   and `pending` are in-flight: not open (the user cannot act on them) and not
   sent (they are not consumed yet). Anything unrecognised is `unknown` rather
   than silently `open`, because "I do not know" and "you may edit this" are
   different answers. */
export function annotationStatus(an: Annotation | null | undefined): string {
  const raw = String((an && an.status) || "open");
  if (raw === "sent" || raw === "resolved" || raw === "dismissed") return raw;
  if (raw === "reserved" || raw === "pending") return "pending";
  if (raw === "open") return "open";
  return "unknown";
}

export function annotationIsHeld(an: Annotation | null | undefined): boolean {
  const shown = annotationStatus(an);
  return shown === "pending" || shown === "unknown";
}

export function annotationMatchesArtifact(an: Annotation, a: ArtifactRow): boolean {
  const binding = artifactBinding(a);
  return an.artifact_id === binding.artifact_id &&
    (!an.version_id || an.version_id === binding.version_id) &&
    (!an.checksum || !binding.checksum || an.checksum === binding.checksum);
}

export function renderPins(stage: AnnotStage, a: ArtifactRow): void {
  const layer = stage.querySelector(".annot-layer");
  if (!layer) return;
  layer.querySelectorAll(".annot-pin:not(.draft), .annot-region.saved").forEach((n) => n.remove());
  const svg = layer.querySelector<SVGSVGElement>(".annot-svg");
  annotationsFor(a.id).filter((an) => annotationMatchesArtifact(an, a)).forEach((an) => {
    // A held pin is not an open one. `reserved` (a turn is quoting it) and
    // `pending` (accepted, consume unconfirmed) both used to render as `open`,
    // which invites the user to edit or delete a comment that is already on its
    // way -- and `data-annotation-status` exists so a test can assert that
    // without matching on CSS class soup or translated text.
    const shown = annotationStatus(an);
    const pin = el("div", "annot-pin " + shown);
    pin.dataset.annotationStatus = shown;
    pin.style.left = Number(an.x || 0) * 100 + "%";
    pin.style.top = Number(an.y || 0) * 100 + "%";
    pin.textContent = String(an.number ?? "");
    pin.title = an.body || "";
    // C2-4: a saved pin is a real button — focusable, named, and operable
    // from the keyboard, not a mouse-only hotspot.
    pin.tabIndex = 0;
    pin.setAttribute("role", "button");
    pin.setAttribute(
      "aria-label",
      (LANG === "zh" ? `批注 ${an.number ?? ""}` : `Annotation ${an.number ?? ""}`) +
        (an.body ? " · " + String(an.body).slice(0, 80) : ""),
    );
    pin.onclick = (e) => {
      e.stopPropagation();
      openPinPop(stage, a, an);
    };
    pin.onkeydown = (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key !== "Enter" && e.key !== " ") return;
      e.preventDefault();
      e.stopPropagation();
      openPinPop(stage, a, an);
    };
    const region = renderRegion(svg, an.locator);
    if (region) {
      region.classList.add("saved", shown);
      region.addEventListener("click", (e) => {
        e.stopPropagation();
        openPinPop(stage, a, an);
      });
    }
    layer.appendChild(pin);
  });
}

export function closeAnnotDraft(): void {
  const d = _annotDraft.value as AnnotDraft | null;
  if (!d) return;
  try {
    if (d.pin) d.pin.remove();
    if (d.pop) d.pop.remove();
    d.region?.remove();
  } catch {
    /* already removed */
  }
  _annotDraft.value = null;
  // The pane no longer holds an unsaved draft: live updates may resume.
  setViewerPaneDirty(d.stage, false);
}

export function closeAnnotPop(): void {
  if (typeof document === "undefined") return;
  document.querySelectorAll(".annot-pop.view").forEach((n) => n.remove());
}

function positionPop(pop: HTMLElement, layer: Element, x: number, y: number): void {
  const host = layer as HTMLElement;
  const lw = host.clientWidth,
    lh = host.clientHeight;
  pop.style.visibility = "hidden";
  pop.style.left = "0px";
  pop.style.top = "0px";
  requestAnimationFrame(() => {
    const pw = pop.offsetWidth || 260,
      ph = pop.offsetHeight || 120;
    let px = x * lw + 18,
      py = y * lh - 8;
    if (px + pw > lw - 8) px = x * lw - pw - 18;
    px = Math.max(8, Math.min(px, Math.max(8, lw - pw - 8)));
    py = Math.max(8, Math.min(py, Math.max(8, lh - ph - 8)));
    pop.style.left = px + "px";
    pop.style.top = py + "px";
    pop.style.visibility = "";
  });
}

function openAnnotDraft(
  stage: AnnotStage, a: ArtifactRow, x: number, y: number, locator: AnnotationLocator,
): void {
  closeAnnotDraft();
  closeAnnotPop();
  const layer = stage.querySelector(".annot-layer");
  if (!layer) return;
  const region = renderRegion(layer.querySelector(".annot-svg"), locator);
  region?.classList.add("draft");
  // D14: an unsaved draft has no number yet — a bullet, not a lie about
  // which annotation this will become.
  const pin = el("div", "annot-pin draft");
  pin.style.left = x * 100 + "%";
  pin.style.top = y * 100 + "%";
  pin.textContent = "•";
  pin.setAttribute("aria-label", LANG === "zh" ? "未保存批注" : "Unsaved annotation");
  layer.appendChild(pin);
  const pop = el("div", "annot-pop edit");
  const ta = el("textarea", "annot-input");
  ta.placeholder = LANG === "zh" ? "这里需要怎么改？" : "What should change here?";
  ta.rows = 2;
  const foot = el("div", "annot-foot");
  const spacer = el("div", "annot-foot-l");
  const cancel = el("button", "annot-btn ghost", translate("common.cancel"));
  const save = el("button", "annot-btn solid", translate("common.save"));
  save.disabled = true;
  ta.addEventListener("input", () => {
    save.disabled = !ta.value.trim();
  });
  ta.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === "Escape") {
      e.preventDefault();
      closeAnnotDraft();
    } else if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      if (!save.disabled) save.click();
    }
  });
  cancel.onclick = () => closeAnnotDraft();
  save.onclick = async () => {
    if (save.disabled) return;
    const text = ta.value.trim();
    if (!text) return;
    const frameId = currentId.value;
    if (!frameId) {
      hint(translate("annot.noSession"), true);
      return;
    }
    save.disabled = true;
    save.textContent = translate("common.saving");
    try {
      await saveAnnotation(frameId, a, x, y, locator, text);
      if ((_annotDraft.value as AnnotDraft | null)?.pop === pop) closeAnnotDraft();
    } catch (err) {
      save.disabled = false;
      save.textContent = translate("common.save");
      const status = (err as { status?: number } | null) && (err as { status?: number }).status;
      hint(
        status === 404
          ? translate("annot.save.err404")
          : translate("annot.save.err", apiErrorText(err)),
        true,
      );
    }
  };
  foot.appendChild(spacer);
  foot.appendChild(cancel);
  foot.appendChild(save);
  pop.appendChild(ta);
  pop.appendChild(foot);
  layer.appendChild(pop);
  positionPop(pop, layer, x, y);
  _annotDraft.value = { stage, art: a, x, y, pin, pop, region };
  // D1: the pane now holds an unsaved draft — an incoming artifact update
  // must queue as pending instead of tearing the popup down.
  setViewerPaneDirty(stage, true);
  setTimeout(() => ta.focus(), 0);
}

async function saveAnnotation(
  frameId: string, a: ArtifactRow, x: number, y: number, locator: AnnotationLocator, text: string,
): Promise<void> {
  const res = (await api(`/frames/${frameId}/annotations`, {
    method: "POST",
    body: JSON.stringify({
      ...artifactBinding(a),
      artifact_name: a.filename || "",
      x,
      y,
      kind: "image",
      locator,
      body: text,
    }),
  })) as { annotation?: Annotation } | null;
  const an = res && res.annotation;
  if (!an) return;
  await verifyAnnotationBinding(an, a);
  if (frameId !== currentId.value) return;
  annotations.value = asAnnotations(annotations.value).concat([an]);
  refreshAllStages();
  updateAnnotBadge();
  hint(translate("annot.added"));
}

/** Older servers may accept the request but bind it to whichever version is now head. */
export async function verifyAnnotationBinding(an: Annotation, a: ArtifactRow): Promise<void> {
  const target = artifactBinding(a);
  if (!target.version_id || an.version_id === target.version_id &&
      (!an.checksum || !target.checksum || an.checksum === target.checksum)) return;
  const id = annotationId(an);
  if (id) {
    try { await api(`/annotations/${encodeURIComponent(id)}`, { method: "DELETE" }); }
    catch { throw new Error("服务端将批注绑定到其他版本，撤回失败。请检查批注列表。"); }
  }
  throw new Error("服务端未能保存到当前显示的版本。");
}

/* Re-render pins on every visible image stage for this artifact (dock + modal). */
export function refreshAllStages(): void {
  if (typeof document === "undefined") return;
  document.querySelectorAll(".annot-stage").forEach((node) => {
    const stage = node as AnnotStage;
    const list = (artifactsSignal.value || []) as ArtifactRow[];
    const art =
      stage._artifactSnapshot || list.find((x) => x.id === stage._artId) ||
      (dockArtifact.value &&
      (dockArtifact.value as ArtifactRow).id === stage._artId
        ? (dockArtifact.value as ArtifactRow)
        : null);
    if (art) renderPins(stage, art);
  });
}

export function openPinPop(stage: AnnotStage, a: ArtifactRow, an: Annotation): void {
  void a;
  closeAnnotDraft();
  closeAnnotPop();
  const layer = stage.querySelector(".annot-layer");
  if (!layer) return;
  const pop = el("div", "annot-pop view");
  const head = el("div", "annot-pop-head");
  head.appendChild(el("span", "annot-pop-num", "#" + an.number));
  const shown = annotationStatus(an);
  const label =
    (
      {
        sent: translate("annot.status.sent"),
        resolved: translate("annot.status.resolved"),
        dismissed: translate("annot.status.resolved"),
        pending: translate("annot.status.pending"),
        unknown: translate("annot.status.unknown"),
      } as Record<string, string>
    )[shown] || translate("annot.status.open");
  const st = el("span", "annot-pop-status " + shown, label);
  st.dataset.annotationStatus = shown;
  head.appendChild(st);
  const bodyEl = el("div", "annot-pop-body", an.body || "");
  const foot = el("div", "annot-foot");
  foot.appendChild(el("div", "annot-foot-l"));
  const del = el("button", "annot-btn ghost danger", translate("common.delete"));
  del.onclick = async () => {
    del.disabled = true;
    try {
      const id = annotationId(an);
      await deleteAnnotations(id ? [id] : []);
      closeAnnotPop();
      hint(translate("annot.deleted"));
    } catch (err) {
      del.disabled = false;
      hint(translate("toast.deleteFailed", apiErrorText(err)), true);
    }
  };
  // A held pin is not the user's to delete: a turn is quoting it, and the
  // server answers 409 for exactly this. Offering the button and then showing
  // an error is a worse version of not offering it.
  if (annotationIsHeld(an)) {
    del.disabled = true;
    del.title = translate("annot.status.pending");
    del.dataset.heldByTurn = "1";
  }
  const close = el("button", "annot-btn solid", translate("common.close"));
  close.onclick = () => closeAnnotPop();
  foot.appendChild(del);
  foot.appendChild(close);
  pop.appendChild(head);
  pop.appendChild(bodyEl);
  pop.appendChild(foot);
  layer.appendChild(pop);
  positionPop(pop, layer, Number(an.x || 0), Number(an.y || 0));
}

/* Composer chip: how many pinned comments will ride along with the next message. */
export function updateAnnotBadge(): void {
  const open = openAnnotations();
  let bar = $("#annot-bar");
  // The workbench shell can mount the composer without an annotation slot.
  if (!bar && open.length) {
    const composer = $("#composer");
    if (composer?.parentElement) {
      bar = el("div", "annot-bar");
      bar.id = "annot-bar";
      composer.parentElement.insertBefore(bar, composer);
    }
  }
  if (!bar) return;
  if (!open.length) {
    bar.classList.add("hidden");
    bar.replaceChildren();
    return;
  }
  bar.classList.remove("hidden");
  bar.replaceChildren();
  const chip = el("span", "annot-chip");
  const main = el("button", "annot-chip-main");
  main.appendChild(iconEl("message-square", 14));
  main.appendChild(
    el("span", null, LANG === "zh"
      ? `已标 ${open.length} 处图注（发送即按标注返修）`
      : `${open.length} figure mark${open.length === 1 ? "" : "s"} attached`),
  );
  main.title = translate("annot.chip.title");
  main.onclick = (e) => {
    e.stopPropagation();
    toggleAnnotList(chip);
  };
  const cancel = el("button", "annot-chip-x");
  cancel.innerHTML = icon("x", 13);
  cancel.title = translate("annot.discard.title");
  cancel.onclick = async (e) => {
    e.preventDefault();
    e.stopPropagation();
    cancel.disabled = true;
    try {
      await deleteAnnotations(openAnnotations().map(annotationId).filter(Boolean) as string[]);
      closeAnnotPop();
      const p = $("#annot-list-pop");
      if (p) p.remove();
      hint(translate("annot.discarded"));
    } catch (err) {
      cancel.disabled = false;
      hint(translate("annot.remove.err", apiErrorText(err)), true);
    }
  };
  chip.appendChild(main);
  chip.appendChild(cancel);
  bar.appendChild(chip);
}

function toggleAnnotList(anchor: HTMLElement): void {
  const existing = $("#annot-list-pop");
  if (existing) {
    existing.remove();
    return;
  }
  const open = openAnnotations();
  const pop = el("div", "annot-list-pop");
  pop.id = "annot-list-pop";
  pop.appendChild(el("div", "annot-list-head", translate("annot.list.head", open.length)));
  open.forEach((an) => {
    const row = el("div", "annot-list-row");
    const trow = el("div", "annot-list-t");
    trow.appendChild(el("span", "annot-list-pin", String(an.number)));
    trow.appendChild(el("span", "annot-list-file", an.artifact_name || "artifact"));
    row.appendChild(trow);
    row.appendChild(el("div", "annot-list-body", an.body || ""));
    const acts = el("div", "annot-list-acts");
    const openBtn = el("button", "annot-mini", translate("common.view"));
    openBtn.onclick = () => {
      pop.remove();
      const art = ((artifactsSignal.value || []) as ArtifactRow[]).find(
        (x) => x.id === an.artifact_id,
      );
      if (an.artifact_id) void openViewer({
        ...art,
        id: an.artifact_id,
        filename: an.artifact_name || art?.filename,
        version_id: an.version_id,
        checksum: an.checksum,
      });
    };
    const rm = el("button", "annot-mini danger", translate("btn.remove"));
    rm.onclick = async () => {
      try {
        const id = annotationId(an);
        await deleteAnnotations(id ? [id] : []);
        pop.remove();
        // Deleting repaints the badge (`bar.replaceChildren()`), so `anchor` is
        // gone; reopen on the chip that replaced it.
        const chip = $("#annot-bar .annot-chip");
        if (openAnnotations().length && chip) toggleAnnotList(chip);
      } catch (err) {
        hint(translate("annot.remove.err", apiErrorText(err)), true);
      }
    };
    acts.appendChild(openBtn);
    acts.appendChild(rm);
    row.appendChild(acts);
    pop.appendChild(row);
  });
  if (anchor.parentElement) anchor.parentElement.appendChild(pop);
  setTimeout(() => {
    document.addEventListener("mousedown", function h(ev) {
      const target = ev.target as Node | null;
      if (!pop.contains(target) && !anchor.contains(target)) {
        pop.remove();
        document.removeEventListener("mousedown", h);
      }
    });
  }, 0);
}

export async function deleteAnnotations(ids: Array<string | undefined | null>): Promise<void> {
  const wanted = [...new Set((ids || []).filter(Boolean))] as string[];
  if (!wanted.length) return;
  const results = await Promise.allSettled(
    wanted.map((id) => api(`/annotations/${encodeURIComponent(id)}`, { method: "DELETE" }).then(() => id)),
  );
  const deleted = results
    .filter((r): r is PromiseFulfilledResult<string> => r.status === "fulfilled")
    .map((r) => r.value);
  if (deleted.length) {
    const gone = new Set(deleted);
    annotations.value = asAnnotations(annotations.value).filter(
      (an) => !gone.has(String(annotationId(an) || "")),
    );
    refreshAllStages();
    updateAnnotBadge();
  }
  const failed = results.find((r) => r.status === "rejected");
  if (failed && failed.status === "rejected") throw failed.reason || new Error("delete failed");
}

export async function loadAnnotations(fid: string): Promise<boolean> {
  let res: { annotations?: Annotation[] } | null = null;
  try {
    res = (await api(`/frames/${fid}/annotations`)) as { annotations?: Annotation[] };
  } catch {
    return false;
  }
  if (fid !== currentId.value) return true;
  annotations.value = (res && res.annotations) || [];
  updateAnnotBadge();
  return true;
}

/* Render an image the user can pin comments onto, with zoom + pan. Used by the
   dock viewer AND the fullscreen modal. Zoom is WIDTH-BASED (the image element
   physically grows) rather than a CSS transform, so the pin layer scales with
   it and every annotation coordinate / popup stays pixel-correct — no transform
   math to reconcile. Panning is native overflow scroll. */
export function renderAnnotatableImage(body: HTMLElement, a: ArtifactRow, url: string): void {
  a = artifactMetadataTarget(a);
  // A live re-render of the SAME artifact (new version, repaint) must not
  // destroy the reader's context: swap the bytes in place, keeping the draft
  // popup, saved pins and zoom/pan exactly where they are.
  const existing = annotStageOf(body);
  if (existing && existing._artId === a.id) {
    updateAnnotatableImage(existing, a, url);
    return;
  }
  closeAnnotDraft();
  const wrap = el("div", "annot-wrap");
  const toolbar = el("div", "annot-toolbar");
  toolbar.setAttribute("role", "group");
  toolbar.setAttribute("aria-label", LANG === "zh" ? "图注工具" : "Figure annotation tools");
  let mode: AnnotationShape = "circle";
  wrap.setAttribute("data-mode", mode);
  const tools = [
    ["circle", "画圈标注", "Circle"],
    ["rect", "框选区域", "Box"],
    ["lasso", "自由圈选", "Lasso"],
    ["pin", "标点/平移", "Pin / pan"],
  ] as const;
  const buttons = tools.map(([shape, zh, en]) => {
    const button = el("button", "annot-tool", LANG === "zh" ? zh : en);
    button.type = "button";
    button.setAttribute("aria-pressed", String(shape === mode));
    button.onclick = () => {
      mode = shape;
      wrap.setAttribute("data-mode", mode);
      for (const tool of buttons) tool.button.setAttribute("aria-pressed", String(tool.shape === mode));
    };
    toolbar.appendChild(button);
    return { button, shape };
  });
  const zoom = el("div", "annot-zoom");
  const stage = el("div", "annot-stage") as AnnotStage;
  stage._artId = a.id;
  stage._artifactSnapshot = a;
  const img = el("img", "annot-img");
  img.alt = a.filename || "artifact";
  img.draggable = false;
  const layer = el("div", "annot-layer");
  const svg = svgElement("svg") as SVGSVGElement;
  svg.setAttribute("class", "annot-svg");
  svg.setAttribute("viewBox", "0 0 100 100");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  layer.appendChild(svg);
  stage.appendChild(img);
  stage.appendChild(layer);
  // The stage's snapshot is the artifact the reveal callbacks must use; an
  // in-place update rewrites it before the new bytes paint.
  const currentArt = (): ArtifactRow => (stage._artifactSnapshot as ArtifactRow | undefined) || a;
  const reveal = attachImageReveal(stage, img, {
    aspectRatio: "4 / 3",
    onLoad: () => renderPins(stage, currentArt()),
    onError: () => {
      if (body.isConnected === false) return;
      rendererFailure(body, currentArt(), url, undefined, () => renderAnnotatableImage(body, currentArt(), url));
    },
  });
  zoom.appendChild(stage);
  wrap.appendChild(toolbar);
  wrap.appendChild(zoom);
  body.appendChild(wrap);
  const signal = previewReadSignal(body);
  signal?.addEventListener("abort", () => reveal.dispose(), { once: true });
  readArtifactBytes(url, { signal })
    .then((bytes) => {
      if (body.isConnected === false) return;
      img.src = previewObjectUrl(
        bytes,
        artifactMediaType(a.filename, a.content_type, "application/octet-stream"),
        body,
      );
    })
    .catch((error: unknown) => {
      if (body.isConnected === false || isArtifactReadAborted(error)) return;
      reveal.markError();
      // The island is the production image viewer, so a failed read has to
      // say why and offer retry here. The glue's failure card never runs
      // once this function has taken the container.
      rendererFailure(body, currentArt(), url, error, () => renderAnnotatableImage(body, currentArt(), url));
    });

  const zs = { z: 1, fitW: 0, max: 8 };
  // At z=1 the image is fitted to the pane by CSS alone (.annot-img max-width:100%
  // inside a max-width:100% stage) — no JS sizing, so a wide figure never overflows
  // and resizing the pane reflows automatically. Only ONCE the user zooms do we
  // pin an explicit width (fitW * z) and let the stage grow past the pane.
  let bOut: HTMLButtonElement;
  let bIn: HTMLButtonElement;
  let lvl: HTMLElement;
  const applyZoom = (z: number): void => {
    zs.z = Math.max(1, Math.min(zs.max, z));
    if (zs.z <= 1.001) {
      img.style.width = "";
      img.style.maxWidth = "";
      zoom.classList.remove("zoomed");
    } else if (zs.fitW) {
      img.style.maxWidth = "none";
      img.style.width = zs.fitW * zs.z + "px";
      zoom.classList.add("zoomed");
    }
    if (lvl) lvl.textContent = Math.round(zs.z * 100) + "%";
    if (bOut) bOut.disabled = zs.z <= 1.001;
    if (bIn) bIn.disabled = zs.z >= zs.max - 0.001;
  };
  // Zoom keeping the content point under (cx,cy) fixed on screen. The fit baseline
  // is captured from the CSS-fitted image while at z<=1 (pane is laid out by the
  // time the user interacts), so it's always correct regardless of load timing.
  const zoomAt = (cx: number, cy: number, nz: number): void => {
    if (zs.z <= 1.001) {
      const w = img.getBoundingClientRect().width;
      if (w) zs.fitW = w;
    }
    if (nz > 1.001 && !zs.fitW) return; // no fit baseline yet (image not laid out) — don't collapse it
    const sr = stage.getBoundingClientRect();
    if (!sr.width) return;
    const fx = (cx - sr.left) / sr.width,
      fy = sr.height ? (cy - sr.top) / sr.height : 0.5;
    applyZoom(nz);
    const sr2 = stage.getBoundingClientRect();
    zoom.scrollLeft += sr2.left - (cx - fx * sr2.width);
    zoom.scrollTop += sr2.top - (cy - fy * sr2.height);
  };
  const zoomCenter = (nz: number): void => {
    const r = zoom.getBoundingClientRect();
    zoomAt(r.left + r.width / 2, r.top + r.height / 2, nz);
  };

  const bar = el("div", "zoom-bar");
  bOut = el("button");
  bOut.title = translate("zoom.out");
  bOut.innerHTML = icon("minus", 16);
  bOut.onclick = () => zoomCenter(zs.z / 1.4);
  lvl = el("div", "zoom-lvl", "100%");
  lvl.title = translate("zoom.reset");
  lvl.onclick = () => {
    applyZoom(1);
    zoom.scrollTo(0, 0);
  };
  bIn = el("button");
  bIn.title = translate("zoom.in");
  bIn.innerHTML = icon("plus", 16);
  bIn.onclick = () => zoomCenter(zs.z * 1.4);
  bar.appendChild(bOut);
  bar.appendChild(lvl);
  bar.appendChild(bIn);
  wrap.appendChild(bar);
  wrap.appendChild(el("div", "zoom-hint", LANG === "zh"
    ? "⌘/Ctrl+滚轮缩放 · 用「标点/平移」拖动"
    : "⌘/Ctrl+scroll to zoom · use Pin / pan to drag the image"));

  // Pins are %-positioned so they don't need the fit width; CSS fits the image at
  // z=1, so nothing here depends on pane-layout timing.
  const ready = (): void => renderPins(stage, currentArt());
  if (img.complete) requestAnimationFrame(ready);
  img.addEventListener("load", ready);

  // Ctrl/Cmd + wheel zooms toward the cursor (and trackpad pinch, which browsers
  // deliver as ctrl+wheel). A PLAIN wheel is left to scroll natively, so a tall
  // portrait image can still be scrolled/panned instead of being hijacked.
  zoom.addEventListener(
    "wheel",
    (e) => {
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      zoomAt(e.clientX, e.clientY, zs.z * (e.deltaY < 0 ? 1.12 : 1 / 1.12));
    },
    { passive: false },
  );

  let gesture: {
    id: number; shape: AnnotationShape; start: Point; pixels: Point; path: Point[];
    scroll?: Point; travel: number; preview?: SVGElement;
  } | undefined;
  const position = (event: PointerEvent): Point => {
    const r = layer.getBoundingClientRect();
    return [(event.clientX - r.left) / r.width, (event.clientY - r.top) / r.height];
  };
  const clearGesture = (): void => {
    gesture?.preview?.remove();
    gesture = undefined;
    zoom.classList.remove("grabbing");
  };
  layer.addEventListener("pointerdown", (event) => {
    if (gesture || event.button !== 0 || event.target !== layer) return;
    const start = position(event);
    if (!start.every(Number.isFinite)) return;
    closeAnnotDraft();
    closeAnnotPop();
    gesture = {
      id: event.pointerId, shape: mode, start, pixels: [event.clientX, event.clientY],
      path: [], travel: 0,
      scroll: mode === "pin" && zs.z > 1.001 ? [zoom.scrollLeft, zoom.scrollTop] : undefined,
    };
    layer.setPointerCapture?.(event.pointerId);
  });
  layer.addEventListener("pointermove", (event) => {
    const drag = gesture;
    if (!drag || drag.id !== event.pointerId) return;
    const end = position(event);
    drag.travel = Math.max(drag.travel, distance(drag.start, end));
    if (drag.scroll) {
      const dx = event.clientX - drag.pixels[0], dy = event.clientY - drag.pixels[1];
      if (Math.hypot(dx, dy) > 4 || zoom.classList.contains("grabbing")) {
        zoom.classList.add("grabbing");
        zoom.scrollLeft = drag.scroll[0] - dx;
        zoom.scrollTop = drag.scroll[1] - dy;
      }
    } else if (drag.shape !== "pin") {
      if (drag.shape === "lasso" && distance(drag.path.at(-1) ?? drag.start, end) >= 0.002) drag.path.push(end);
      drag.preview?.remove();
      drag.preview = renderRegion(svg, buildAnnotationLocator(drag.shape, drag.start, end, drag.path));
      drag.preview?.classList.add("draft");
    }
  });
  layer.addEventListener("pointerup", (event) => {
    const drag = gesture;
    if (!drag || drag.id !== event.pointerId) return;
    const end = position(event);
    const panned = zoom.classList.contains("grabbing");
    clearGesture();
    if (panned || !end.every(Number.isFinite)) return;
    const locator = buildAnnotationLocator(drag.shape, drag.start, end, drag.path);
    const { rel_x = 0, rel_y = 0, rel_w = 0, rel_h = 0 } = locator;
    if ((rel_w >= MIN_REGION || rel_h >= MIN_REGION) && (locator.points?.length ?? 3) >= 3) {
      openAnnotDraft(stage, currentArt(), rel_x + rel_w / 2, rel_y + rel_h / 2, locator);
    } else if (Math.max(drag.travel, distance(drag.start, end)) < MAX_CLICK) {
      const pin = buildAnnotationLocator("pin", drag.start, end);
      openAnnotDraft(stage, currentArt(), pin.rel_x, pin.rel_y, pin);
    }
  });
  const cancel = (event: PointerEvent): void => { if (gesture?.id === event.pointerId) clearGesture(); };
  layer.addEventListener("pointercancel", cancel);
  layer.addEventListener("lostpointercapture", cancel);
}

// ─── zero-flash in-place byte updates (Wave 3A) ─────────────────────────────

function annotStageOf(node: HTMLElement | null | undefined): AnnotStage | null {
  if (!node || typeof node !== "object") return null;
  const probe = node as HTMLElement & { querySelector?: unknown };
  try {
    if (node.classList && typeof node.classList.contains === "function" && node.classList.contains("annot-stage")) {
      return node as AnnotStage;
    }
  } catch {
    /* className-based fallback below */
  }
  if (String((node as { className?: unknown }).className || "").split(/\s+/).includes("annot-stage")) {
    return node as AnnotStage;
  }
  if (typeof probe.querySelector !== "function") return null;
  try {
    return (node.querySelector(".annot-stage") as AnnotStage | null) ?? null;
  } catch {
    return null;
  }
}

type ImageSwapHandle = { url: string };

/** One double-buffer per stage; the live URL is tracked beside it. */
const imageSwaps = new WeakMap<object, DoubleBufferController<ImageSwapHandle>>();
const liveImageUrls = new WeakMap<object, string>();

function revokeQuietly(url: string): void {
  if (!url || !/^blob:/.test(url)) return;
  try {
    const holder = URL as unknown as { revokeObjectURL?: (value: string) => void };
    if (typeof holder.revokeObjectURL === "function") holder.revokeObjectURL(url);
  } catch {
    /* already revoked, or URL is a stub in a minimal environment */
  }
}

/** Swap the live img's bytes with a short crossfade; zoom and pan are untouched. */
function swapImageSrc(img: HTMLImageElement, url: string): void {
  try {
    img.classList?.add?.("osd-img-fade");
  } catch {
    /* minimal mock */
  }
  img.src = url;
  const clear = (): void => {
    try {
      img.classList?.remove?.("osd-img-fade");
    } catch {
      /* minimal mock */
    }
  };
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(() => requestAnimationFrame(clear));
  } else if (typeof setTimeout === "function") {
    setTimeout(clear, 180);
  } else clear();
}

/**
 * Update the bytes of an already-mounted annotatable image in place.
 * The new object URL is decoded off-DOM, the live `<img>` crossfades to it,
 * and the PREVIOUS object URL is revoked strictly after the swap commits —
 * never before, or the reader would watch the old frame die first. Zoom
 * level, scroll position, pins and any open draft are preserved because the
 * stage and its img element are not replaced.
 */
export function updateAnnotatableImage(wrapOrBody: HTMLElement, a: ArtifactRow, url: string): void {
  const stage = annotStageOf(wrapOrBody);
  if (!stage) return;
  const target = artifactMetadataTarget(a);
  const img = (() => {
    try {
      return stage.querySelector(".annot-img") as HTMLImageElement | null;
    } catch {
      return null;
    }
  })();
  if (!img) return;
  // The reveal's load callbacks must bind pins to the version now painting.
  stage._artifactSnapshot = target;
  stage._artId = target.id;
  const owner = (stage.isConnected !== false ? stage : wrapOrBody) as HTMLElement;
  const signal = previewReadSignal(wrapOrBody) ?? previewReadSignal(stage);
  let controller = imageSwaps.get(stage);
  if (!controller) {
    // The mounted bytes are the live URL this controller must eventually
    // release — seed it, so the first in-place swap revokes it.
    if (img.src) liveImageUrls.set(stage, String(img.src));
    controller = createDoubleBufferController<ImageSwapHandle>({
      onCommit(next) {
        // Strictly after the new bytes are on screen: release the old URL.
        const previous = liveImageUrls.get(stage);
        swapImageSrc(img, next.url);
        liveImageUrls.set(stage, next.url);
        if (previous && previous !== next.url) revokeQuietly(previous);
      },
      onDispose(handle) {
        // A superseded / aborted preparation never reached the screen.
        // The live URL stays valid until its own successor commits.
        if (liveImageUrls.get(stage) === handle.url) return;
        revokeQuietly(handle.url);
      },
      onError() {
        /* the committed bytes stay on screen */
      },
    });
    imageSwaps.set(stage, controller);
  }
  const swap = controller;
  readArtifactBytes(url, { signal })
    .then((bytes) => {
      if (stage.isConnected === false) return;
      const nextUrl = previewObjectUrl(
        bytes,
        artifactMediaType(target.filename, target.content_type, "application/octet-stream"),
        owner,
      );
      void swap
        .swap(async () => {
          // Decode off-DOM when the platform offers it, so the commit flips
          // to fully-painted bytes. A missing or refusing decode() is not
          // an error: the src swap still paints when it loads.
          const probe = el("img") as HTMLImageElement;
          probe.src = nextUrl;
          const decoder = (probe as HTMLImageElement & { decode?: () => Promise<void> }).decode;
          if (typeof decoder === "function") {
            await decoder.call(probe).catch(() => {});
          }
          return { url: nextUrl };
        })
        .then((result) => {
          if (result.status === "superseded") revokeQuietly(nextUrl);
        })
        .catch(() => revokeQuietly(nextUrl));
    })
    .catch((error: unknown) => {
      // Aborts are routine (tab switched, read superseded). A real failure
      // keeps the committed image on screen; the next full render retries.
      if (isArtifactReadAborted(error) || stage.isConnected === false) return;
      hint(filesT("viewer.read.failed") + " · " + apiErrorText(error), true);
    });
}
