import { openAside, sourceAnchor } from "../aside/state";
import { insertContextReference } from "../send/composer-context";
import { useEffect, useRef, useState } from "preact/hooks";
import { cachedCapabilities, osd, type DocumentInput, type PdfMatch } from "./api";
import { focusAnchor } from "./DocxViewerEditor";
import { plainCopy } from "./plain-copy";
import { Feedback, useAction, useRead } from "./ui";

function quotePattern(quote: string) {
  const escaped = quote.trim().split(/\s+/).map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s+");
  return new RegExp(escaped);
}

export function PdfPageViewer({ document, page, jump }: { document: DocumentInput; page?: number; jump?: number }) {
  const loaded = useRead(() => osd.docs.pdfPages(document));
  const pages = loaded.data?.pages ?? [];
  const [selected, setSelected] = useState(page ?? 1);
  const [number, setNumber] = useState(String(page ?? 1));
  const [quote, setQuote] = useState("");
  const search = useAction<PdfMatch | { page_number?: undefined }>();
  const [highlight, setHighlight] = useState<PdfMatch>();
  const pageRef = useRef<HTMLElement>(null);
  const [renderPages, setRenderPages] = useState(false);
  const [failedPage, setFailedPage] = useState<number>();
  const current = pages.find((row) => row.page_number === selected);

  useEffect(() => {
    let alive = true;
    void cachedCapabilities().then((capabilities) => {
      if (alive) setRenderPages(capabilities.pdf_render_available === true);
    }, () => { /* text-only fallback stays available */ });
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    if (page != null) { setSelected(page); setNumber(String(page)); setHighlight(undefined); }
  }, [page, jump]);
  useEffect(() => { setFailedPage(undefined); }, [selected]);
  useEffect(() => { if (current) focusAnchor(pageRef.current); }, [current, page, jump]);
  function select(next: number) {
    setSelected(next);
    setNumber(String(next));
    if (next === selected) focusAnchor(pageRef.current);
  }

  function handleKeyDown(event: { key: string; target: EventTarget | null; preventDefault: () => void }) {
    const target = event.target;
    const tag = target instanceof HTMLElement ? target.localName.toLowerCase() : "";
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    if (target instanceof HTMLElement && target.isContentEditable) return;
    if (event.key !== "[" && event.key !== "]") return;
    const next = pages.find((row) => row.page_number === selected + (event.key === "[" ? -1 : 1));
    if (!next) return;
    event.preventDefault();
    setHighlight(undefined);
    setSelected(next.page_number);
    setNumber(String(next.page_number));
  }

  const text = current?.text ?? "";
  let marked: { start: number; end: number } | undefined;
  if (highlight && current?.page_number === highlight.page_number) {
    // Python's offsets count Unicode code points; JS slices use UTF-16.
    const { start, end } = highlight;
    const chars = Array.from(text);
    if (start != null && end != null && start >= 0 && start < end && end <= chars.length) {
      marked = { start: chars.slice(0, start).join("").length, end: chars.slice(0, end).join("").length };
    } else {
      const quote = highlight.text ?? highlight.quote;
      const match = quote && quotePattern(quote).exec(text);
      if (match) marked = { start: match.index, end: match.index + match[0].length };
    }
  }
  const anchor = current && sourceAnchor(document, "pdf_page", current.page_number,
    marked ? text.slice(marked.start, marked.end) : text);
  return <div class="osd osd-pdf-viewer" tabIndex={-1} onKeyDown={handleKeyDown}>
    <Feedback busy={loaded.busy} error={loaded.error} retry={loaded.error ? loaded.reload : undefined} />
    <div class="osd-columns">
      <form onSubmit={(event) => {
        event.preventDefault();
        setHighlight(undefined);
        select(Number(number));
      }}>
        <label>跳到 PDF 页
          <input type="number" min={1} max={pages.at(-1)?.page_number} value={number} required onInput={(event) => setNumber(event.currentTarget.value)} />
        </label>
        <button disabled={!pages.length}>跳到页码</button>
      </form>
      <form onSubmit={async (event) => {
        event.preventDefault();
        const text = quote.trim();
        const result = await search.run(async () => {
          const receipt = await osd.docs.findPdfQuote({ ...document, quote: text });
          const hit = receipt.matches?.[0];
          if (receipt.found === false) return {};
          if (hit) return { ...hit, quote: text };
          return receipt.page_number == null ? {} : { page_number: receipt.page_number, quote: text };
        });
        if (result?.page_number != null) { setHighlight(result); select(result.page_number); }
        else setHighlight(undefined);
      }}>
        <label>PDF 原句<input type="search" required value={quote} onInput={(event) => setQuote(event.currentTarget.value)} /></label>
        <button disabled={!quote.trim() || search.busy}>查找原句</button>
      </form>
    </div>
    <Feedback busy={search.busy} error={search.error} />
    {search.data && search.data.page_number == null && !search.error && <p role="status">没有匹配的原句。</p>}
    {loaded.data && !current && <p role="status">没有可显示的第 {selected} 页。</p>}
    {current && <article class={`osd-paper${page === selected ? " osd-anchor-active" : ""}`}
      data-page-number={current.page_number} ref={pageRef} tabIndex={-1}>
      <header class="osd-actions">
        <strong>第 {current.page_number} / {pages.length} 页</strong>
        <button type="button" disabled={!pages.some((row) => row.page_number === selected - 1)} onClick={() => select(selected - 1)}>上一页</button>
        <button type="button" disabled={!pages.some((row) => row.page_number === selected + 1)} onClick={() => select(selected + 1)}>下一页</button>
        {anchor && <span class="osd-actions osd-context-actions">
          <button type="button" onClick={() => openAside(anchor)}>追问此处</button>
          <button type="button" onClick={() => insertContextReference(anchor.title, anchor.excerpt, anchor.anchor_key)}>引用页码</button>
        </span>}
      </header>
      {renderPages && failedPage !== current.page_number && <img
        class="osd-pdf-page-img"
        src={osd.docs.pdfPageImageUrl(document, current.page_number)}
        alt={plainCopy("osd.pdf.pageImageAlt", current.page_number)}
        loading="lazy"
        onError={() => setFailedPage(current.page_number)}
      />}
      <p class="osd-preline">{marked
        ? <>{text.slice(0, marked.start)}<mark>{text.slice(marked.start, marked.end)}</mark>{text.slice(marked.end)}</>
        : text}</p>
    </article>}
  </div>;
}
