import { openAside, sourceAnchor } from "../aside/state";
import { ApiError, apiErrorText } from "../artifacts/api";
import { useReadingNav } from "../md/reading-nav";
import { insertContextReference } from "../send/composer-context";
import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { osd, type DocumentInput, type Paragraph } from "./api";
import { plainCopy } from "./plain-copy";
import { Feedback, useRead } from "./ui";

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

// ── Bounded LRU for paragraph inspection ────────────────────────────────────
const INSPECT_CACHE_LIMIT = 32;
type InspectEntry = { fetchRef: typeof fetch | undefined; value: Promise<{ paragraphs: Paragraph[] }> };
const inspectCache = new Map<string, InspectEntry>();

export function docxInspectCacheKey(doc: DocumentInput): string {
  return `${doc.artifact_id ?? ""}::${doc.version_id ?? ""}::${doc.path}`;
}

function currentFetchRef(): typeof fetch | undefined {
  return typeof fetch === "function" ? fetch : undefined;
}

function rememberInspect(key: string, value: Promise<{ paragraphs: Paragraph[] }>) {
  inspectCache.delete(key);
  inspectCache.set(key, { fetchRef: currentFetchRef(), value });
  while (inspectCache.size > INSPECT_CACHE_LIMIT) {
    const oldest = inspectCache.keys().next().value;
    if (oldest === undefined) break;
    inspectCache.delete(oldest);
  }
}

export function invalidateDocxInspectCache(doc?: DocumentInput): void {
  if (!doc) {
    inspectCache.clear();
    return;
  }
  const key = docxInspectCacheKey(doc);
  inspectCache.delete(key);
  for (const entry of [...inspectCache.keys()]) {
    if (entry.endsWith(`::${doc.path}`)) inspectCache.delete(entry);
  }
}

function inspectDocxCached(doc: DocumentInput): Promise<{ paragraphs: Paragraph[] }> {
  const key = docxInspectCacheKey(doc);
  const fetchRef = currentFetchRef();
  const hit = inspectCache.get(key);
  if (hit && hit.fetchRef === fetchRef) {
    inspectCache.delete(key);
    inspectCache.set(key, hit);
    return hit.value;
  }
  if (hit) inspectCache.delete(key);
  const pending = osd.docs.inspectDocx(doc).catch((error: unknown) => {
    if (inspectCache.get(key)?.value === pending) inspectCache.delete(key);
    throw error;
  });
  rememberInspect(key, pending);
  return pending;
}

export function DocxViewerEditor({ document: source, index, jump }: {
  document: DocumentInput; index?: number; jump?: number;
}) {
  const view = useRef<HTMLDivElement>(null);
  const shellRef = useRef<HTMLDivElement>(null);
  const pendingScroll = useRef<number | null>(null);
  const previousSource = useRef({ path: source.path, version: source.version_id });
  const [path, setPath] = useState(source.path);
  const [localVersion, setLocalVersion] = useState<string | undefined>();
  useEffect(() => {
    const previous = previousSource.current;
    if (previous.path !== source.path) {
      setPath(source.path);
      setLocalVersion(undefined);
    } else if (previous.version !== source.version_id) {
      setLocalVersion(undefined);
    }
    previousSource.current = { path: source.path, version: source.version_id };
  }, [source.path, source.version_id]);

  const version = path === source.path ? (localVersion ?? source.version_id) : undefined;
  const doc: DocumentInput = path === source.path
    ? { ...source, ...(version ? { version_id: version } : {}) }
    : { path, project_id: source.project_id, session_id: source.session_id };
  const previewKey = `${doc.path}::${doc.version_id ?? ""}`;
  const preview = useRead(() => osd.docs.previewDocx(doc), previewKey);
  const html = useMemo(() => safePreview(preview.data?.html ?? ""), [preview.data?.html]);
  const [editIndex, setEditIndex] = useState<number>();
  const [editEpoch, setEditEpoch] = useState(0);
  const [missing, setMissing] = useState(false);
  const highlighted = editIndex ?? index;

  useReadingNav(view, [html, previewKey], {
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
  useEffect(() => {
    if (pendingScroll.current == null) return;
    const element = view.current;
    if (!element || !html) return;
    element.scrollTop = pendingScroll.current;
    pendingScroll.current = null;
  }, [html, preview.data, path]);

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
      index={editIndex} cancel={() => setEditIndex(undefined)} onSaved={(next, versionId) => {
        pendingScroll.current = view.current?.scrollTop ?? 0;
        setEditIndex(undefined);
        const nextPath = next && next !== path ? next : undefined;
        const nextVersion = versionId && versionId !== doc.version_id ? versionId : undefined;
        if (nextPath) setPath(nextPath);
        if (nextVersion) setLocalVersion(nextVersion);
        if (!nextPath && !nextVersion) preview.reload();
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
  document: DocumentInput; index: number; cancel: () => void;
  onSaved: (path?: string, versionId?: string) => void;
}) {
  const inspectKey = docxInspectCacheKey(source);
  const inspect = useRead(() => inspectDocxCached(source), inspectKey);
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

type DiffPart = { type: "equal" | "del" | "ins"; text: string };

function diffTokens(before: string, after: string): DiffPart[] {
  const left = before.match(/\s+|[^\s]+/g) ?? [];
  const right = after.match(/\s+|[^\s]+/g) ?? [];
  if (left.length > 800 || right.length > 800) {
    return [
      ...(before ? [{ type: "del" as const, text: before }] : []),
      ...(after ? [{ type: "ins" as const, text: after }] : []),
    ];
  }
  const rows = left.length + 1;
  const cols = right.length + 1;
  const lcs = new Uint16Array(rows * cols);
  for (let i = left.length - 1; i >= 0; i--) {
    for (let j = right.length - 1; j >= 0; j--) {
      lcs[i * cols + j] = left[i] === right[j]
        ? lcs[(i + 1) * cols + j + 1]! + 1
        : Math.max(lcs[(i + 1) * cols + j]!, lcs[i * cols + j + 1]!);
    }
  }
  const parts: DiffPart[] = [];
  const push = (type: DiffPart["type"], text: string) => {
    if (!text) return;
    const last = parts.at(-1);
    if (last && last.type === type) last.text += text;
    else parts.push({ type, text });
  };
  let i = 0;
  let j = 0;
  while (i < left.length && j < right.length) {
    if (left[i] === right[j]) {
      push("equal", left[i]!);
      i++;
      j++;
    } else if (lcs[(i + 1) * cols + j]! >= lcs[i * cols + j + 1]!) {
      push("del", left[i]!);
      i++;
    } else {
      push("ins", right[j]!);
      j++;
    }
  }
  while (i < left.length) push("del", left[i++]!);
  while (j < right.length) push("ins", right[j++]!);
  return parts;
}

function ProseForm({ paragraph, source, onSaved }: {
  paragraph: Paragraph; source: DocumentInput; onSaved: (path?: string, versionId?: string) => void;
}) {
  const [text, setText] = useState(paragraph.text);
  const [mode, setMode] = useState<"in-place" | "copy">("in-place");
  const [destination, setDestination] = useState(source.path.replace(/\.docx$/i, ".revised.docx"));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [verifyFailed, setVerifyFailed] = useState(false);
  const diff = useMemo(() => text === paragraph.text ? [] : diffTokens(paragraph.text, text), [paragraph.text, text]);
  const copyInvalid = mode === "copy" && !/\.docx$/i.test(destination.trim());

  return <form onSubmit={async (event) => {
    event.preventDefault();
    if (saving || text === paragraph.text || copyInvalid) return;
    setSaving(true);
    setError("");
    setConflict(false);
    setVerifyFailed(false);
    try {
      const edits = { [paragraph.index]: text };
      const result = mode === "copy"
        ? await osd.docs.editDocx({
          ...source, edits, dst_path: destination.trim(), in_place: false, allow_heavy_rewrite: true,
        })
        : await osd.docs.editDocx({
          ...source, edits, in_place: true, expected_version_id: source.version_id, allow_heavy_rewrite: true,
        });
      if (result?.ok === false) {
        setVerifyFailed(true);
        return;
      }
      invalidateDocxInspectCache(source);
      const nextPath = mode === "copy"
        ? (result?.output_path ?? result?.path ?? destination.trim())
        : source.path;
      invalidateDocxInspectCache({ ...source, path: nextPath });
      onSaved(nextPath, result?.version_id);
    } catch (cause: unknown) {
      const detail = apiErrorText(cause);
      const versionConflict = cause instanceof ApiError && (
        cause.status === 409 || cause.code === "artifact_version_conflict" || /conflict/i.test(cause.code)
      ) || /version[_\s-]*conflict|版本冲突/i.test(detail);
      setConflict(versionConflict);
      setError(versionConflict ? `${plainCopy("osd.docx.versionConflict")} ${detail}`.trim() : detail);
    } finally {
      setSaving(false);
    }
  }}>
    <label>{plainCopy("osd.docx.body")}<textarea autoFocus rows={5} value={text} disabled={saving} onInput={(event) => setText(event.currentTarget.value)} /></label>
    {!!paragraph.citation_count && <p class="osd-muted">
      {plainCopy("osd.docx.citationNote", paragraph.citation_count)}
    </p>}
    {!!diff.length && <div class="osd-docx-diff" aria-label={plainCopy("osd.docx.diffPreview")}>
      <span class="osd-muted">{plainCopy("osd.docx.diffPreview")}</span>
      <p>{diff.map((part, index) => part.type === "del"
        ? <del key={index} title={plainCopy("osd.docx.diffRemoved")}>{part.text}</del>
        : part.type === "ins"
          ? <ins key={index} title={plainCopy("osd.docx.diffAdded")}>{part.text}</ins>
          : <span key={index}>{part.text}</span>)}</p>
    </div>}
    <div class="osd-actions osd-docx-save-mode" role="group" aria-label={plainCopy("osd.docx.saveMode")}>
      <button type="button" aria-pressed={mode === "in-place"} disabled={saving}
        onClick={() => setMode("in-place")}>{plainCopy("osd.docx.modeInPlace")}</button>
      <button type="button" aria-pressed={mode === "copy"} disabled={saving}
        onClick={() => setMode("copy")}>{plainCopy("osd.docx.modeCopy")}</button>
    </div>
    {mode === "copy" && <label>{plainCopy("osd.docx.saveCopyLabel")}
      <input required value={destination} disabled={saving} onInput={(event) => setDestination(event.currentTarget.value)} />
    </label>}
    <button class="osd-primary" disabled={saving || text === paragraph.text || copyInvalid}>{plainCopy("osd.docx.saveParagraph")}</button>
    <Feedback busy={saving} error={verifyFailed ? plainCopy("osd.docx.verificationFailed") : conflict ? "" : error} />
    {conflict && <p class="osd-warning" role="alert" data-conflict="409">{error || plainCopy("osd.docx.versionConflict")}</p>}
  </form>;
}
