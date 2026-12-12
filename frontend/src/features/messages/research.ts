import { createElement, render } from "preact";
import { _messagesFollow } from "../../stores/ui";
import {
  ResearchActivity,
  ResearchSourcePanel,
  ResearchSourcesTrigger,
  type ResearchActivityItem,
} from "./ResearchTrace";
import { decorateResearchCitations, type ResearchSource } from "./research-citations";
import "./research.css";

type ResearchSnapshot = {
  execution_id: string;
  activity: ResearchActivityItem[];
  sources: ResearchSource[];
  inline_only: boolean;
};

type ResearchState = {
  snapshot: ResearchSnapshot;
  activityHost?: HTMLElement;
  sourcesHost?: HTMLElement;
  stepSources: Map<string, ResearchSource[]>;
  settled?: boolean;
};

const mounted = new WeakMap<HTMLElement, ResearchState>();
const kinds = new Set(["search", "tool", "execution", "review"]);
const statuses = new Set(["running", "completed", "failed", "cancelled", "unavailable", "ended"]);

function record(raw: unknown): Record<string, unknown> {
  return raw && typeof raw === "object" && !Array.isArray(raw) ? raw as Record<string, unknown> : {};
}

function itemOf(raw: unknown): ResearchActivityItem | undefined {
  const item = record(raw);
  if (typeof item.id !== "string" || !item.id || typeof item.kind !== "string" || !kinds.has(item.kind)
    || typeof item.status !== "string" || !statuses.has(item.status)) return;
  return {
    id: item.id.slice(0, 128),
    kind: item.kind as ResearchActivityItem["kind"],
    status: item.status as ResearchActivityItem["status"],
    language: item.language === "python" || item.language === "r" ? item.language : undefined,
  };
}

const sourceFields = ["title", "url", "doi", "pmid", "pmcid", "arxiv", "database", "provider",
  "record_id", "type", "year", "venue", "abstract", "retraction_detail", "retraction_source"] as const;

function sourcesOf(raw: unknown): ResearchSource[] {
  if (!Array.isArray(raw)) return [];
  return raw.slice(0, 80).flatMap((value) => {
    const source = record(value);
    if (typeof source.title !== "string" || !source.title.trim()) return [];
    const out: ResearchSource = { title: source.title.slice(0, 450) };
    for (const key of sourceFields) {
      if (key !== "title" && typeof source[key] === "string") out[key] = source[key].slice(0, 1000);
    }
    if (Array.isArray(source.authors)) {
      out.authors = source.authors.slice(0, 8).filter((author): author is string => typeof author === "string")
        .map((author) => author.slice(0, 90));
    }
    out.is_retracted = typeof source.is_retracted === "boolean" ? source.is_retracted : null;
    return [out];
  });
}

function snapshotOf(raw: unknown): ResearchSnapshot | undefined {
  const item = record(raw);
  if (typeof item.execution_id !== "string" || !item.execution_id) return;
  return {
    execution_id: item.execution_id,
    activity: Array.isArray(item.activity) ? item.activity.slice(0, 100).flatMap((row) => {
      const value = itemOf(row);
      return value ? [value] : [];
    }) : [],
    sources: sourcesOf(item.sources),
    inline_only: item.inline_only === true,
  };
}

let opened: { owner: HTMLElement; refresh: () => void; close: () => void } | undefined;

function openSources(message: HTMLElement, opener: HTMLElement, index: number | null): void {
  opened?.close();
  const doc = message.ownerDocument;
  const root = doc.createElement("div");
  root.className = "research-source-overlay";
  doc.body.append(root);
  const scroller = message.closest<HTMLElement>("#messages");
  const scrollTop = scroller?.scrollTop ?? 0;
  const follow = _messagesFollow.value;
  if (scroller) {
    scroller.classList.add("research-source-lock");
    _messagesFollow.value = false;
  }
  opener.setAttribute("aria-expanded", "true");

  function close(): void {
    if (opened?.owner === message) opened = undefined;
    render(null, root);
    root.remove();
    opener.setAttribute("aria-expanded", "false");
    if (scroller?.classList.contains("research-source-lock")) {
      scroller.classList.remove("research-source-lock");
      // A detached message means the session moved on: leaving the follow
      // flag and scroll position alone beats restoring a stale snapshot.
      if (message.isConnected) {
        _messagesFollow.value = follow;
        scroller.scrollTop = scrollTop;
      }
    }
    if (message.isConnected) {
      const trigger = opener.isConnected ? opener : message.querySelector<HTMLElement>(".research-source-trigger");
      if (trigger) trigger.focus({ preventScroll: true });
      else {
        message.tabIndex = -1;
        message.focus({ preventScroll: true });
      }
    }
  }

  function refresh(): void {
    if (!message.isConnected) { close(); return; }
    const sources = mounted.get(message)?.snapshot.sources ?? [];
    if (!sources.length) { close(); return; }
    render(createElement(ResearchSourcePanel, { sources, initialIndex: index, opener, dismiss: close }), root);
  }

  opened = { owner: message, refresh, close };
  refresh();
}

/**
 * Close the one open research source overlay, if any. Session switches call
 * this instead of watching `document.body` for the transcript disappearing —
 * a per-open MutationObserver on the whole body costs more than it saves.
 */
export function closeOpenResearchSources(): void {
  opened?.close();
}

function refreshResearch(message: HTMLElement, state: ResearchState): void {
  const { activity, sources, inline_only: inlineOnly } = state.snapshot;
  if (activity.length && !inlineOnly) {
    if (!state.activityHost) {
      state.activityHost = message.ownerDocument.createElement("div");
      state.activityHost.className = "research-activity-host";
      message.prepend(state.activityHost);
    }
    render(createElement(ResearchActivity, { items: activity }), state.activityHost);
  } else if (state.activityHost) {
    render(null, state.activityHost);
    state.activityHost.remove();
    state.activityHost = undefined;
  }
  if (sources.length && !inlineOnly) {
    if (!state.sourcesHost) {
      state.sourcesHost = message.ownerDocument.createElement("div");
      state.sourcesHost.className = "research-sources-host";
    }
    const actions = message.querySelector(":scope > .msg-actions");
    if (actions && actions.previousElementSibling !== state.sourcesHost) {
      message.insertBefore(state.sourcesHost, actions);
    } else if (!actions && message.lastElementChild !== state.sourcesHost) {
      message.append(state.sourcesHost);
    }
    render(createElement(ResearchSourcesTrigger, {
      count: sources.length,
      open: (opener) => openSources(message, opener, null),
    }), state.sourcesHost);
  } else if (state.sourcesHost) {
    render(null, state.sourcesHost);
    state.sourcesHost.remove();
    state.sourcesHost = undefined;
  }
  if (opened?.owner === message) opened.refresh();
}

export function hasResearchTrace(raw: unknown): boolean {
  const snapshot = snapshotOf(raw);
  return !!(snapshot && (snapshot.activity.length || snapshot.sources.length));
}

/** Same renderer for the terminal WS snapshot and the persisted message. */
export function mountResearchTrace(message: HTMLElement, raw: unknown, options: { decorate?: boolean } = {}): void {
  const snapshot = snapshotOf(raw);
  if (snapshot && (snapshot.activity.length || snapshot.sources.length)) {
    const state: ResearchState = mounted.get(message) ?? { snapshot, stepSources: new Map() };
    state.snapshot = snapshot;
    state.settled = true;
    mounted.set(message, state);
    refreshResearch(message, state);
  }
  if (options.decorate) {
    for (const markdown of message.querySelectorAll?.<HTMLElement>(":scope > .md") ?? []) {
      decorateResearchCitations(markdown, snapshot?.sources ?? [], (index, trigger) => openSources(message, trigger, index));
    }
  }
}

function sameSource(left: ResearchSource, right: ResearchSource): boolean {
  const keys = ["doi", "pmid", "pmcid", "arxiv"] as const;
  const shared = keys.filter((key) => left[key] && right[key]);
  if (shared.some((key) => left[key] !== right[key])) return false;
  return !!shared.length || (!!left.url && left.url === right.url)
    || (!!left.database && left.database === right.database && !!left.record_id && left.record_id === right.record_id);
}

export function applyResearchActivity(message: HTMLElement, raw: unknown): void {
  const delta = record(raw);
  if (typeof delta.execution_id !== "string" || !delta.execution_id) return;
  const item = itemOf(delta.item);
  if (!item) return;
  const previous = mounted.get(message);
  if (previous && (previous.settled || previous.snapshot.execution_id !== delta.execution_id)) return;
  const state: ResearchState = previous ?? {
    snapshot: { execution_id: delta.execution_id, sources: [], activity: [], inline_only: false },
    stepSources: new Map(),
  };
  const items = [...state.snapshot.activity];
  const position = items.findIndex((existing) => existing.id === item.id);
  if (position >= 0) {
    if (items[position]?.status !== "running" && item.status === "running") return;
    items[position] = item;
  } else items.push(item);
  state.snapshot.activity = items;
  if ("sources" in delta) {
    state.stepSources.set(item.id, sourcesOf(delta.sources));
    const merged: ResearchSource[] = [];
    for (const source of [...state.stepSources.values()].flat()) {
      const existing = merged.find((entry) => sameSource(entry, source));
      if (!existing) {
        if (merged.length < 80) merged.push({ ...source });
      } else {
        for (const key of sourceFields) {
          const value = source[key];
          if (!existing[key] && value) existing[key] = value;
        }
        if (!existing.authors?.length && source.authors) existing.authors = source.authors;
        if (source.is_retracted === true || existing.is_retracted == null) {
          existing.is_retracted = source.is_retracted;
          existing.retraction_detail = source.retraction_detail;
          existing.retraction_source = source.retraction_source;
        }
      }
    }
    state.snapshot.sources = merged;
  }
  mounted.set(message, state);
  refreshResearch(message, state);
}

// A terminal boundary can arrive after an incomplete replay. Only running
// entries need a fallback; completed steps keep their own observed outcome.
export function settleIncompleteResearch(message: HTMLElement, status: string): void {
  const state = mounted.get(message);
  if (!state || state.settled) return;
  const fallback = status === "cancelled" ? "cancelled"
    : status === "failed" || status === "blocked_by_guardian" ? "failed" : "ended";
  mountResearchTrace(message, {
    ...state.snapshot,
    activity: state.snapshot.activity.map((item) => item.status === "running" ? { ...item, status: fallback } : item),
  }, { decorate: true });
}
