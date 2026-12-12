/**
 * Floating circular reading progress ring + session outline jump menu (`ReadingRingMenu`).
 * Uses module `@preact/signals` (zero Preact hooks) so Shell unit tests render cleanly.
 *
 * MWG P1 consolidation: this ring is the workspace's ONE compact scroll
 * progress indicator — the former `#osd-scroll-progress` top bar folded into
 * it, and the outline menu carries the "jump to bottom" action so the floating
 * controls never stack.
 */
import { signal } from "@preact/signals";
import { t } from "../../i18n/runtime";
import { LANG } from "../../i18n/runtime";
import { down } from "../messages/scroll";
import { prefersReducedMotion } from "./sliding";

export interface ReadingProgressState {
  ratio: number;
  visible: boolean;
}

export interface OutlineItem {
  id: string;
  label: string;
  kind: "prompt" | "heading";
  target: HTMLElement;
}

export const readingProgress = signal<ReadingProgressState>({ ratio: 0, visible: false });
const outlineOpen = signal(false);
let outsideHandler: ((event: PointerEvent) => void) | null = null;

function unbindOutside(): void {
  if (outsideHandler && typeof document !== "undefined") {
    document.removeEventListener("pointerdown", outsideHandler, true);
  }
  outsideHandler = null;
}

function closeOutline(): void {
  outlineOpen.value = false;
  unbindOutside();
}

function bindOutside(): void {
  unbindOutside();
  if (typeof document === "undefined" || typeof document.addEventListener !== "function") return;
  outsideHandler = (event: PointerEvent) => {
    const target = event.target as HTMLElement | null;
    if (target?.closest?.(".osd-reading-wrap")) return;
    closeOutline();
  };
  document.addEventListener("pointerdown", outsideHandler, true);
}

export function updateReadingProgress(ratio: number, visible: boolean): void {
  const clamped = Number.isFinite(ratio) ? Math.min(1, Math.max(0, ratio)) : 0;
  readingProgress.value = { ratio: clamped, visible };
  if (!visible && outlineOpen.value) closeOutline();
}

export function resetReadingMenuState(): void {
  readingProgress.value = { ratio: 0, visible: false };
  closeOutline();
}

export function collectMessageOutline(): OutlineItem[] {
  if (typeof document === "undefined" || typeof document.getElementById !== "function") return [];
  const host = document.getElementById("messages");
  if (!host || typeof host.querySelectorAll !== "function") return [];
  const items: OutlineItem[] = [];
  const nodes = host.querySelectorAll<HTMLElement>(".msg.user .bubble, .msg .md h2, .msg .md h3");
  let idx = 0;
  for (const node of nodes) {
    const raw = (node.textContent || "").replace(/\s+/g, " ").trim();
    if (!raw) continue;
    const isPrompt = node.classList.contains("bubble");
    const label = raw.length > 48 ? `${raw.slice(0, 47)}…` : raw;
    items.push({
      id: `outline-${idx++}`,
      label,
      kind: isPrompt ? "prompt" : "heading",
      target: node,
    });
    if (items.length >= 16) break;
  }
  return items;
}

function jumpToOutlineItem(target: HTMLElement): void {
  closeOutline();
  if (typeof target.scrollIntoView === "function") {
    target.scrollIntoView({
      behavior: prefersReducedMotion() ? "auto" : "smooth",
      block: "start",
    });
  }
}

export function ReadingRingMenu() {
  const { ratio, visible } = readingProgress.value;
  if (!visible) return null;
  const zh = LANG === "zh";
  const pct = Math.round(ratio * 100);
  const circum = 2 * Math.PI * 8;
  const dashOffset = circum * (1 - ratio);
  const open = outlineOpen.value;
  const items = open ? collectMessageOutline() : [];

  return (
    <div
      class="osd-reading-wrap"
      onKeyDown={(event) => {
        if (open && event.key === "Escape") {
          event.preventDefault();
          closeOutline();
          if (typeof document !== "undefined") {
            document.getElementById("osd-reading-ring")?.focus();
          }
        }
      }}
    >
      {open ? (
        <div
          class="osd-reading-menu"
          role="menu"
          aria-label={zh ? "本会话目录" : "Session outline"}
        >
          <div class="osd-reading-menu-head">
            <span>{zh ? `本会话目录 (${pct}%)` : `Outline (${pct}%)`}</span>
            <button
              type="button"
              class="osd-reading-menu-close"
              aria-label={zh ? "关闭目录" : "Close outline"}
              onClick={closeOutline}
            >
              ×
            </button>
          </div>
          {items.length ? (
            <div class="osd-reading-menu-list">
              {items.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  role="menuitem"
                  class={"osd-reading-menu-item" + (item.kind === "prompt" ? " is-prompt" : "")}
                  onClick={() => jumpToOutlineItem(item.target)}
                >
                  <span class="osd-reading-menu-dot" aria-hidden="true" />
                  <span class="osd-reading-menu-lbl">{item.label}</span>
                </button>
              ))}
              <span class="osd-reading-menu-fade" aria-hidden="true" />
            </div>
          ) : (
            <div class="osd-reading-menu-empty">
              {zh ? "暂无可跳转标题或提问" : "No headings or prompts yet"}
            </div>
          )}
          <button
            type="button"
            role="menuitem"
            class="osd-reading-menu-jump"
            onClick={() => {
              closeOutline();
              down(true);
            }}
          >
            <svg width="12" height="12" viewBox="0 0 20 20" aria-hidden="true">
              <path
                d="M4 7.5 10 13.5 16 7.5"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </svg>
            {t("scroll.jumpBottom")}
          </button>
        </div>
      ) : null}
      <button
        id="osd-reading-ring"
        class="osd-reading-ring"
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={zh ? `阅读进度 ${pct}%，点击展开目录` : `Reading progress ${pct}%, open outline`}
        title={zh ? `阅读进度 ${pct}%` : `Reading progress ${pct}%`}
        onClick={() => {
          if (open) closeOutline();
          else {
            outlineOpen.value = true;
            bindOutside();
          }
        }}
      >
        <svg width="18" height="18" viewBox="0 0 20 20" aria-hidden="true">
          <circle
            cx="10"
            cy="10"
            r="8"
            fill="none"
            stroke="currentColor"
            strokeOpacity="0.2"
            strokeWidth="2.2"
          />
          <circle
            cx="10"
            cy="10"
            r="8"
            fill="none"
            stroke="var(--osd-cobalt, #1d4ed8)"
            strokeWidth="2.2"
            strokeDasharray={circum.toFixed(1)}
            strokeDashoffset={dashOffset.toFixed(1)}
            transform="rotate(-90 10 10)"
            strokeLinecap="round"
          />
        </svg>
        <span class="osd-reading-pct">{pct}%</span>
      </button>
    </div>
  );
}
