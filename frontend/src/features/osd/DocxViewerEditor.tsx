import { openAside, sourceAnchor } from "../aside/state";
import { useReadingNav } from "../md/reading-nav";
import { insertContextReference } from "../send/composer-context";
import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { osd, type DocumentInput, type Paragraph } from "./api";
import { plainCopy } from "./plain-copy";
import { Feedback, useAction, useRead } from "./ui";

const ELEMENTS = new Set([
  "article", "section", "div", "p", "h1", "h2", "h3", "h4", "h5", "h6",
  "strong", "b", "em", "i", "u", "sup", "sub", "span", "br", "ul", "ol", "li",
  "table", "thead", "tbody", "tr", "th", "td", "caption", "blockquote",
]);

/** Only document structure and the two backend annotations cross into the workbench. */
function safePreview(html: string): string {
  const source = document.createElement("template");
  source.innerHTML = html;
  const output = document.createElement("div");
  function copy(from: ParentNode, to: HTMLElement) {
    for (const node of from.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        to.append(document.createTextNode(node.textContent ?? ""));
      } else if (node instanceof HTMLElement && ELEMENTS.has(node.localName)) {
        const element = document.createElement(node.localName);
        const index = node.getAttribute("data-paragraph-index");
        if (index != null && /^\d+$/.test(index)) {
          element.dataset.paragraphIndex = index;
          element.tabIndex = 0;
          element.title = plainCopy("osd.docx.editParagraph");
        }
        if (node.localName === "span" && node.classList.contains("osd-citation")) element.className = "osd-citation";
        copy(node, element);
        to.append(element);
      }
    }
  }
  copy(source.content, output);
  return output.innerHTML;
}

export function focusAnchor(target: HTMLElement | null | undefined) {
  target?.focus({ preventScroll: true });
  target?.scrollIntoView?.({ block: "nearest" });
}

function paragraphTarget(target: EventTarget | null) {
  const paragraph = target instanceof Element ? target.closest<HTMLElement>("[data-paragraph-index]") : null;
  return paragraph ? Number(paragraph.dataset.paragraphIndex) : undefined;
}

export function DocxViewerEditor({ document: source, index, jump }: {
  document: DocumentInput; index?: number; jump?: number;
}) {
  const view = useRef<HTMLDivElement>(null);
  const shellRef = useRef<HTMLDivElement>(null);
  const [path, setPath] = useState(source.path);
  const doc = path === source.path ? source : { path, project_id: source.project_id, session_id: source.session_id };
  const preview = useRead(() => osd.docs.previewDocx(doc), path);
  const html = useMemo(() => safePreview(preview.data?.html ?? ""), [preview.data?.html]);
  const [editIndex, setEditIndex] = useState<number>();
  const [editEpoch, setEditEpoch] = useState(0);
  const [missing, setMissing] = useState(false);
  const highlighted = editIndex ?? index;

  useReadingNav(view, [html, path], {
    shellRef,
    surface: "dock",
    minHeadings: 2,
    enabled: !!html,
  });

  useEffect(() => {
    const paragraph = highlighted == null ? null : view.current?.querySelector<HTMLElement>(
      `[data-paragraph-index="${highlighted}"]`,
    );
    for (const node of view.current?.querySelectorAll(".osd-anchor-active") ?? []) node.classList.remove("osd-anchor-active");
    paragraph?.classList.add("osd-anchor-active");
    if (editIndex == null) focusAnchor(paragraph);
    setMissing(highlighted != null && !!html && !paragraph);
  }, [html, highlighted, jump, editIndex]);
  useEffect(() => { setEditIndex(undefined); }, [jump]);

  function edit(target: EventTarget | null) {
    const selected = paragraphTarget(target);
    if (selected == null) return;
    setEditIndex(selected);
    setEditEpoch((epoch) => epoch + 1);
  }

  return <>
    <Feedback busy={preview.busy} error={preview.error} retry={preview.error ? preview.reload : undefined} />
    {path !== source.path && <p role="status">{plainCopy("osd.docx.revisedCopy")} <code>{path}</code></p>}
    {missing && <p class="osd-warning" role="status">{plainCopy("osd.docx.paragraphMissing", highlighted)}</p>}
    {editIndex != null && <ParagraphEditor key={`${editIndex}:${editEpoch}`} document={doc}
      index={editIndex} cancel={() => setEditIndex(undefined)} onSaved={(next) => {
        setEditIndex(undefined);
        if (next && next !== path) setPath(next);
        else preview.reload();
      }} />}
    {html && <div class="osd-reading-shell" ref={shellRef}><div class="osd-paper osd-docx" ref={view} onClick={(event) => edit(event.target)}
      onKeyDown={(event) => {
        if ((event.key === "Enter" || event.key === " ") && paragraphTarget(event.target) != null) {
          event.preventDefault(); edit(event.target);
        }
      }} dangerouslySetInnerHTML={{ __html: html }} /></div>}
    {preview.data && !html && <p class="osd-muted">{plainCopy("osd.docs.noParagraphs")}</p>}
  </>;
}

function ParagraphEditor({ document: source, index, cancel, onSaved }: {
  document: DocumentInput; index: number; cancel: () => void; onSaved: (path?: string) => void;
}) {
  const inspect = useRead(() => osd.docs.inspectDocx(source));
  const paragraph = inspect.data?.paragraphs?.find((row) => row.index === index);
  const anchor = paragraph && sourceAnchor(source, "docx_paragraph", index, paragraph.text);
  return <section class="osd-card osd-docx-editor" aria-label={plainCopy("osd.docx.editAria", index)}>
    <div class="osd-actions"><strong>{plainCopy("osd.docx.paragraph", index)}</strong><button type="button" onClick={cancel}>{plainCopy("osd.docx.closeEditor")}</button></div>
    {anchor && <div class="osd-actions osd-context-actions">
      <button type="button" onClick={() => openAside(anchor)}>{plainCopy("osd.docx.askHere")}</button>
      <button type="button" onClick={() => insertContextReference(anchor.title, anchor.excerpt, anchor.anchor_key)}>{plainCopy("osd.docx.citeParagraph")}</button>
    </div>}
    <Feedback busy={inspect.busy} error={inspect.error} retry={inspect.error ? inspect.reload : undefined} />
    {paragraph && <ProseForm paragraph={paragraph} source={source} onSaved={onSaved} />}
    {inspect.data && !paragraph && <p role="alert">{plainCopy("osd.docx.paragraphNotFound", index)}</p>}
  </section>;
}

function ProseForm({ paragraph, source, onSaved }: {
  paragraph: Paragraph; source: DocumentInput; onSaved: (path?: string) => void;
}) {
  const [text, setText] = useState(paragraph.text);
  const [destination, setDestination] = useState(source.path.replace(/\.docx$/i, ".revised.docx"));
  const save = useAction<Awaited<ReturnType<typeof osd.docs.editDocx>>>();
  return <form onSubmit={async (event) => {
    event.preventDefault();
    const result = await save.run(() => osd.docs.editDocx({
      ...source, edits: { [paragraph.index]: text }, dst_path: destination.trim(), allow_heavy_rewrite: true,
    }));
    if (result?.ok !== false && result) onSaved(result.output_path ?? result.path ?? destination.trim());
  }}>
    <label>{plainCopy("osd.docx.body")}<textarea autoFocus rows={5} value={text} disabled={save.busy} onInput={(event) => setText(event.currentTarget.value)} /></label>
    {!!paragraph.citation_count && <p class="osd-muted">
      {plainCopy("osd.docx.citationNote", paragraph.citation_count)}
    </p>}
    <label>{plainCopy("osd.docx.saveCopyLabel")}
      <input required value={destination} disabled={save.busy} onInput={(event) => setDestination(event.currentTarget.value)} />
    </label>
    <button class="osd-primary" disabled={save.busy || text === paragraph.text || !/\.docx$/i.test(destination.trim())}>{plainCopy("osd.docx.saveParagraph")}</button>
    <Feedback busy={save.busy} error={save.error || (save.data?.ok === false ? plainCopy("osd.docx.verificationFailed") : undefined)} />
  </form>;
}
