import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";
import { prefersReducedMotion } from "../motion/sliding";
import { sourceHref, type ResearchSource } from "./research-citations";

export type ResearchActivityKind = "search" | "tool" | "execution" | "review";
export type ResearchActivityStatus = "running" | "completed" | "failed" | "cancelled" | "unavailable" | "ended";
export type ResearchActivityItem = {
  id: string;
  kind: ResearchActivityKind;
  status: ResearchActivityStatus;
  language?: string;
};

const EN = {
  sources: "Sources",
  source: "Source",
  activity: "AI activity",
  close: "Close sources",
  back: "Back to sources",
  details: "Source details",
  open: "Open original source",
  retracted: "Retracted",
  notReported: "No retraction reported by the source",
  unknown: "Retraction status unknown",
  authors: "Authors",
  published: "Publication",
  record: "Record",
  search: "Search",
  tool: "Tool",
  execution: "Code",
  review: "Review",
  running: "in progress",
  completed: "completed",
  failed: "failed",
  cancelled: "cancelled",
  unavailable: "unavailable",
  ended: "outcome unavailable",
};

const ZH: typeof EN = {
  sources: "来源",
  source: "来源",
  activity: "AI 活动",
  close: "关闭来源",
  back: "返回来源",
  details: "来源详情",
  open: "打开原始来源",
  retracted: "已撤稿",
  notReported: "来源未报告撤稿",
  unknown: "撤稿状态未知",
  authors: "作者",
  published: "发表信息",
  record: "记录",
  search: "检索",
  tool: "工具",
  execution: "代码",
  review: "审阅",
  running: "进行中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
  unavailable: "不可用",
  ended: "结果未知",
};

function copy(): typeof EN {
  void languageRevision.value;
  return LANG === "zh" ? ZH : EN;
}

function activityLabel(item: ResearchActivityItem, words: typeof EN): string {
  const language = item.language === "python" ? "Python" : item.language === "r" ? "R" : "";
  return [language || words[item.kind], words[item.status]].join(" ");
}

export function ResearchActivity({ items }: { items: ResearchActivityItem[] }) {
  const pillRef = useRef<HTMLSpanElement>(null);
  const innerRef = useRef<HTMLSpanElement>(null);
  const prevWidthRef = useRef(0);
  const words = copy();
  const active = items.filter((item) => item.status === "running");
  const current = active.length ? active : [...new Map(items.map((item) => [item.kind, item])).values()];
  const statuses = [...new Set(current.map((item) => activityLabel(item, words)))];
  const statusText = statuses.join(" / ");

  useLayoutEffect(() => {
    const pill = pillRef.current;
    const inner = innerRef.current;
    if (!pill || !inner || typeof pill.animate !== "function" || prefersReducedMotion()) {
      prevWidthRef.current = pill?.offsetWidth || 0;
      return;
    }
    const nextW = pill.offsetWidth;
    const prevW = prevWidthRef.current || nextW;
    prevWidthRef.current = nextW;
    if (prevW > 0 && nextW > 0 && Math.abs(prevW - nextW) > 1) {
      pill.animate(
        [{ width: `${prevW}px` }, { width: `${nextW}px` }],
        { duration: 300, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
      );
    }
  }, [statusText]);

  if (!items.length) return null;
  const visibleDots = items.slice(-6);
  return <details class="research-activity">
    <summary>
      <span>{words.activity}</span>
      <span ref={pillRef} class="research-activity-pill">
        <span key={statusText} ref={innerRef} class="research-activity-current" aria-live="polite">{statusText}</span>
        {visibleDots.length > 1 && (
          <span class="research-activity-dots" aria-hidden="true">
            {visibleDots.map((item) => (
              <span key={item.id} class="research-activity-dot" data-dot-status={item.status} />
            ))}
          </span>
        )}
      </span>
    </summary>
    <ol class="research-activity-log">
      {items.map((item) => <li key={item.id} data-status={item.status}>{activityLabel(item, words)}</li>)}
    </ol>
  </details>;
}

export function ResearchSourcesTrigger({ count, open }: { count: number; open: (trigger: HTMLElement) => void }) {
  return <button type="button" class="research-source-trigger" aria-haspopup="dialog"
    aria-expanded="false" onClick={(event) => open(event.currentTarget)}>
    {copy().sources} <span>{count}</span>
  </button>;
}

export const RESEARCH_MOBILE = "(max-width: 720px)";
const focusable = "button:not([disabled]), a[href], [tabindex='0']";

function statusLabel(source: ResearchSource, words: typeof EN): string {
  if (source.is_retracted === true) return words.retracted;
  if (source.is_retracted === false) return words.notReported;
  return words.unknown;
}

function paperMeta(source: ResearchSource): string {
  return [source.venue, source.year, source.provider || source.database].filter(Boolean).join(" · ");
}

function PaperDetails({ source }: { source: ResearchSource }) {
  const words = copy();
  const href = sourceHref(source);
  const fields = [
    [words.authors, source.authors?.join(", ")],
    [words.published, paperMeta(source)],
    ["DOI", source.doi],
    ["PMID", source.pmid],
    ["PMCID", source.pmcid],
    ["arXiv", source.arxiv],
    [words.record, source.record_id !== source.pmid && source.record_id !== source.doi
      && source.record_id !== source.pmcid && source.record_id !== source.arxiv ? source.record_id : ""],
  ].filter((entry) => entry[1]);
  return <>
    <dl class="research-paper-meta">
      {fields.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
    </dl>
    <p class="research-retraction" data-retracted={String(source.is_retracted === true)}>
      {statusLabel(source, words)}
      {source.retraction_source && <span>{source.retraction_source}</span>}
      {source.retraction_detail && <span>{source.retraction_detail}</span>}
    </p>
    {source.abstract && <p class="research-paper-abstract">{source.abstract}</p>}
    {href && <a class="research-paper-link" href={href} target="_blank" rel="noopener noreferrer">{words.open}</a>}
  </>;
}

export function ResearchSourcePanel({ sources, initialIndex, opener, dismiss }: {
  sources: ResearchSource[];
  initialIndex: number | null;
  opener: HTMLElement;
  dismiss: () => void;
}) {
  const words = copy();
  const [selected, setSelected] = useState(initialIndex);
  const [mobile, setMobile] = useState(() => globalThis.matchMedia?.(RESEARCH_MOBILE).matches ?? false);
  const dialog = useRef<HTMLDialogElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const close = useRef<HTMLButtonElement>(null);
  const listScroll = useRef(0);
  const returnIndex = useRef(initialIndex);
  const source = selected == null ? undefined : sources[selected];

  function backOrDismiss(): void {
    if (selected == null) dismiss();
    else setSelected(null);
  }

  useLayoutEffect(() => {
    const node = dialog.current;
    if (!node) return;
    const media = globalThis.matchMedia?.(RESEARCH_MOBILE);
    const updatePosition = () => {
      setMobile(media?.matches ?? false);
      const rect = opener.getBoundingClientRect();
      node.style.setProperty("--research-x", `${rect.left}px`);
      node.style.setProperty("--research-y", `${rect.bottom + 8}px`);
      node.style.setProperty("--research-space-below", `${window.innerHeight - rect.bottom - 20}px`);
    };
    updatePosition();
    window.addEventListener("resize", updatePosition);
    if (typeof node.showModal === "function") node.showModal();
    else node.open = true;
    return () => {
      window.removeEventListener("resize", updatePosition);
      if (node.open && typeof node.close === "function") node.close();
    };
  }, [opener]);

  useLayoutEffect(() => {
    const region = body.current;
    if (!region) return;
    if (source) {
      region.scrollTop = 0;
      heading.current?.focus({ preventScroll: true });
    } else {
      region.scrollTop = listScroll.current;
      const trigger = returnIndex.current == null ? null
        : region.querySelector<HTMLButtonElement>(`[data-source-index="${returnIndex.current}"]`);
      (trigger ?? close.current)?.focus({ preventScroll: true });
    }
  }, [selected, !!source]);

  return <dialog class="research-source-panel" ref={dialog} aria-label={source ? words.details : words.sources}
    aria-modal="true" data-placement={mobile ? "bottom" : "anchor"}
    {...({ closedby: "any" } as Record<string, string>)}
    onCancel={(event) => { event.preventDefault(); backOrDismiss(); }}
    onClick={(event) => {
      const node = dialog.current;
      if (!node || "closedBy" in HTMLDialogElement.prototype || event.target !== node) return;
      dismiss();
    }}
    onKeyDown={(event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        backOrDismiss();
      } else if (event.key === "Tab") {
        const controls = Array.from(dialog.current?.querySelectorAll<HTMLElement>(focusable) ?? []);
        const first = controls[0];
        const last = controls.at(-1);
        if (!first || !last) return;
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    }}>
    <div class="research-source-content">
      <header class="research-source-head">
        {source ? <button type="button" class="research-source-back" onClick={() => setSelected(null)}>{words.back}</button>
          : <h2>{words.sources}</h2>}
        <button type="button" ref={close} class="research-source-close" aria-label={words.close} onClick={dismiss}>×</button>
      </header>
      <div class="research-source-scroll" ref={body}>
        {source ? <>
          <h2 class="research-paper-title" ref={heading} tabIndex={-1}>{source.title}</h2>
          <PaperDetails source={source} />
        </> : <ul class="research-source-list">
          {sources.map((entry, index) => <li key={entry.url ?? entry.doi ?? index} style={{ "--osd-stagger": Math.min(index, 12) } as Record<string, number>}>
            <button type="button" class="research-source-row" data-source-index={index}
              onClick={() => {
                listScroll.current = body.current?.scrollTop ?? 0;
                returnIndex.current = index;
                setSelected(index);
              }}>
              <span class="research-source-title"><span class="research-source-idx" aria-hidden="true">[{index + 1}]</span>{entry.title}</span>
              <span class="research-source-meta">{paperMeta(entry) || entry.doi || entry.pmid || words.source}
                {entry.is_retracted === true && <strong>{words.retracted}</strong>}
              </span>
            </button>
          </li>)}
        </ul>}
      </div>
    </div>
  </dialog>;
}
