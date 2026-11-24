/**
 * Dual-axis spring hover preview for inline research citations and `{{artifact:ID}}` chips.
 * Zero network fetches: reads data attributes on citation buttons or in-memory artifact cache.
 */
import { LANG } from "../../i18n/runtime";
import { createSpring, type SpringController } from "./kernel";

export interface RectLike {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface SizeLike {
  width: number;
  height: number;
}

export function clampPreviewBox(
  anchor: RectLike,
  card: SizeLike,
  viewport: SizeLike,
): { x: number; y: number } {
  const pad = 12;
  const gap = 8;
  const vw = Math.max(card.width + pad * 2, viewport.width || 800);
  const vh = Math.max(card.height + pad * 2, viewport.height || 600);
  const anchorCenter = (anchor.left + anchor.right) / 2;
  const rawX = anchorCenter - card.width / 2;
  const x = Math.round(Math.max(pad, Math.min(vw - card.width - pad, rawX)));

  const aboveY = anchor.top - card.height - gap;
  const belowY = anchor.bottom + gap;
  const rawY =
    aboveY >= pad
      ? aboveY
      : belowY + card.height + pad <= vh
        ? belowY
        : Math.max(pad, vh - card.height - pad);
  const y = Math.round(Math.max(pad, Math.min(vh - card.height - pad, rawY)));
  return { x, y };
}

interface PreviewContent {
  eyebrow: string;
  title: string;
  meta?: string;
  desc?: string;
  dangerBadge?: string;
  footer?: string;
}

function readCitationPreview(el: HTMLElement): PreviewContent | null {
  const title = (el.dataset.previewTitle || "").trim();
  if (!title) return null;
  const zh = LANG === "zh";
  const retracted = el.dataset.previewRetracted === "true";
  return {
    eyebrow: zh ? "参考文献预览" : "Citation preview",
    title,
    meta: (el.dataset.previewMeta || "").trim() || undefined,
    desc: (el.dataset.previewAbstract || "").trim() || undefined,
    dangerBadge: retracted ? (zh ? "已撤稿" : "Retracted") : undefined,
    footer: zh ? "点击查看完整来源信息" : "Click for source details",
  };
}

type ArtifactPeekResult = {
  id: string;
  filename: string;
  contentType?: string;
  sizeBytes?: number | null;
  versionId?: string | null;
};

function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function readArtifactPreview(el: HTMLElement): PreviewContent | null {
  const refId = (el.dataset.artifactRef || "").trim();
  if (!refId) return null;
  const zh = LANG === "zh";
  const peek = (globalThis as { peekArtifactRef?: (id: string) => ArtifactPeekResult | null }).peekArtifactRef;
  const info = typeof peek === "function" ? peek(refId) : null;
  if (!info) {
    return {
      eyebrow: zh ? "会话产物引用" : "Artifact reference",
      title: refId,
      footer: zh ? "点击在右侧面板定位并打开" : "Click to locate and open in dock",
    };
  }
  const bits = [info.contentType || "", formatBytes(info.sizeBytes), info.versionId ? `ver ${info.versionId.slice(0, 8)}` : ""].filter(Boolean);
  return {
    eyebrow: zh ? "会话产物引用" : "Artifact reference",
    title: info.filename || refId,
    meta: bits.join(" · ") || undefined,
    footer: zh ? "点击在右侧面板查看详情" : "Click to inspect in dock",
  };
}

let activeHoverTeardown: (() => void) | null = null;

export function installHoverPreview(): () => void {
  if (typeof document === "undefined" || !document.body) return () => undefined;
  if (activeHoverTeardown) return activeHoverTeardown;

  let card: HTMLDivElement | null = null;
  let hideTimer: ReturnType<typeof setTimeout> | undefined;
  let currentAnchor: HTMLElement | null = null;
  let posX = 0;
  let posY = 0;
  let xSpring: SpringController | null = null;
  let ySpring: SpringController | null = null;

  const ensureCard = (): HTMLDivElement => {
    if (card && card.isConnected) return card;
    card = document.getElementById("osd-hover-preview") as HTMLDivElement | null;
    if (!card) {
      card = document.createElement("div");
      card.id = "osd-hover-preview";
      card.className = "osd-hover-preview";
      card.setAttribute("role", "tooltip");
      card.hidden = true;
      document.body.appendChild(card);
    }
    if (!xSpring) {
      xSpring = createSpring(0, { stiffness: 320, damping: 28, mass: 0.9 });
      ySpring = createSpring(0, { stiffness: 320, damping: 28, mass: 0.9 });
      xSpring.subscribe((val) => {
        posX = val;
        if (card) card.style.transform = `translate3d(${posX.toFixed(1)}px, ${posY.toFixed(1)}px, 0)`;
      });
      ySpring.subscribe((val) => {
        posY = val;
        if (card) card.style.transform = `translate3d(${posX.toFixed(1)}px, ${posY.toFixed(1)}px, 0)`;
      });
    }
    return card;
  };

  const renderPreview = (el: HTMLElement, content: PreviewContent): void => {
    if (hideTimer) {
      clearTimeout(hideTimer);
      hideTimer = undefined;
    }
    const box = ensureCard();
    const wasHidden = box.hidden;
    box.replaceChildren();

    const top = document.createElement("div");
    top.className = "osd-hover-preview-head";
    const eyebrow = document.createElement("span");
    eyebrow.className = "osd-hover-preview-eyebrow";
    eyebrow.textContent = content.eyebrow;
    top.appendChild(eyebrow);
    if (content.dangerBadge) {
      const badge = document.createElement("span");
      badge.className = "osd-hover-preview-badge is-danger";
      badge.textContent = content.dangerBadge;
      top.appendChild(badge);
    }
    box.appendChild(top);

    const titleEl = document.createElement("div");
    titleEl.className = "osd-hover-preview-title";
    titleEl.textContent = content.title;
    box.appendChild(titleEl);

    if (content.meta) {
      const metaEl = document.createElement("div");
      metaEl.className = "osd-hover-preview-meta";
      metaEl.textContent = content.meta;
      box.appendChild(metaEl);
    }
    if (content.desc) {
      const descEl = document.createElement("div");
      descEl.className = "osd-hover-preview-desc";
      descEl.textContent = content.desc;
      box.appendChild(descEl);
    }
    if (content.footer) {
      const footEl = document.createElement("div");
      footEl.className = "osd-hover-preview-foot";
      footEl.textContent = content.footer;
      box.appendChild(footEl);
    }

    box.hidden = false;
    const anchorRect = el.getBoundingClientRect();
    const cardRect = box.getBoundingClientRect();
    const measured = {
      width: cardRect.width > 0 ? cardRect.width : 280,
      height: cardRect.height > 0 ? cardRect.height : 112,
    };
    const next = clampPreviewBox(anchorRect, measured, {
      width: typeof window !== "undefined" ? window.innerWidth : 1024,
      height: typeof window !== "undefined" ? window.innerHeight : 768,
    });
    xSpring?.set(next.x, wasHidden);
    ySpring?.set(next.y, wasHidden);
    currentAnchor = el;
  };

  const hideNow = (): void => {
    if (hideTimer) {
      clearTimeout(hideTimer);
      hideTimer = undefined;
    }
    currentAnchor = null;
    if (card) card.hidden = true;
  };

  const scheduleHide = (): void => {
    if (hideTimer) clearTimeout(hideTimer);
    hideTimer = setTimeout(hideNow, 130);
  };

  const resolveTarget = (raw: EventTarget | null): { el: HTMLElement; content: PreviewContent } | null => {
    const el = (raw as { closest?: (s: string) => Element | null } | null)?.closest?.(
      ".research-inline-citation[data-preview-title], .osd-art-ref[data-artifact-ref]",
    ) as HTMLElement | null;
    if (!el) return null;
    const content = el.classList.contains("osd-art-ref")
      ? readArtifactPreview(el)
      : readCitationPreview(el);
    return content ? { el, content } : null;
  };

  const onEnter = (event: Event): void => {
    const hit = resolveTarget(event.target);
    if (!hit) return;
    if (hit.el === currentAnchor && card && !card.hidden) {
      if (hideTimer) {
        clearTimeout(hideTimer);
        hideTimer = undefined;
      }
      return;
    }
    renderPreview(hit.el, hit.content);
  };

  const onLeave = (event: Event): void => {
    if (!currentAnchor) return;
    const related = (event as PointerEvent | FocusEvent).relatedTarget as Node | null;
    if (related && (currentAnchor.contains(related) || card?.contains(related))) return;
    const resolved = resolveTarget(event.target);
    if (resolved?.el === currentAnchor || event.target === currentAnchor) {
      scheduleHide();
    }
  };

  const onKeyDown = (event: KeyboardEvent): void => {
    if (event.key === "Escape") hideNow();
  };

  document.addEventListener("pointerover", onEnter, { passive: true });
  document.addEventListener("focusin", onEnter, { passive: true });
  document.addEventListener("pointerout", onLeave, { passive: true });
  document.addEventListener("focusout", onLeave, { passive: true });
  document.addEventListener("click", hideNow, { passive: true });
  document.addEventListener("keydown", onKeyDown);
  document.addEventListener("scroll", hideNow, true);

  const teardown = (): void => {
    hideNow();
    xSpring?.destroy();
    ySpring?.destroy();
    xSpring = null;
    ySpring = null;
    card?.remove();
    card = null;
    document.removeEventListener("pointerover", onEnter);
    document.removeEventListener("focusin", onEnter);
    document.removeEventListener("pointerout", onLeave);
    document.removeEventListener("focusout", onLeave);
    document.removeEventListener("click", hideNow);
    document.removeEventListener("keydown", onKeyDown);
    document.removeEventListener("scroll", hideNow, true);
    if (activeHoverTeardown === teardown) activeHoverTeardown = null;
  };
  activeHoverTeardown = teardown;
  return teardown;
}
