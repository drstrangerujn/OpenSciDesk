import { useEffect, useMemo, useRef, useState } from "preact/hooks";
import { artUrl } from "../artifacts/cache";
import type { ArtifactRow } from "../artifacts/types";
import { artifactDraftRevision, artifactEditors } from "../artifacts/state";
import {
  diffLatexBlocks,
  findBlockForLine,
  findLineForBlock,
  isSafeAssetPath,
  parseLatexDocument,
  parseTexLog,
  tokenizeInline,
} from "../artifacts/viewer-core/latex_blocks.mjs";
import type {
  BlockDiff,
  CodeBlock,
  FigureBlock,
  HeadingBlock,
  InlineToken,
  LatexBlock,
  LatexDocument,
  ListBlock,
  MathBlock,
  ParagraphBlock,
  TableBlock,
  TexDiagnostic,
  TitleBlock,
} from "../artifacts/viewer-core/latex_blocks.mjs";
import { ensureKatexLoaded } from "../md/rich";
import { cachedCapabilities, osd, type LatexCompileResult } from "./api";
import { plainCopy } from "./plain-copy";
import { downloadText, Feedback, useAction } from "./ui";

type KatexModule = typeof import("katex");

let katexModule: KatexModule | null = null;
let katexLoading: Promise<KatexModule | null> | null = null;

/** Lazily load KaTeX through the shared rich-markdown loader (CSS + chunk split). */
function loadKatex(): Promise<KatexModule | null> {
  if (katexModule) return Promise.resolve(katexModule);
  if (!katexLoading) {
    katexLoading = ensureKatexLoaded()
      .then(() => import("katex"))
      .then((module) => {
        katexModule = module;
        return module;
      })
      .catch(() => {
        katexLoading = null;
        return null;
      });
  }
  return katexLoading;
}

const TEX_CACHE_LIMIT = 4096;
const TEX_CACHE_MAX_BYTES = 16 * 1024 * 1024;
const texCache = new Map<string, string>();
let texCacheBytes = 0;
const macroSigCache = new WeakMap<object, string>();

function macroSignature(macros: Readonly<Record<string, string>>): string {
  const cached = macroSigCache.get(macros);
  if (cached !== undefined) return cached;
  const sig = JSON.stringify(macros);
  macroSigCache.set(macros, sig);
  return sig;
}

/** Bounded cache keyed by block identity/content and the active macro table. */
function renderTexCached(
  tex: string,
  display: boolean,
  blockHash: string,
  content: string,
  macros: Readonly<Record<string, string>>,
): string {
  const cacheKey = `${display ? 1 : 0}|${blockHash}|${content}|${macroSignature(macros)}|${tex}`;
  const cached = texCache.get(cacheKey);
  if (cached !== undefined) {
    texCache.delete(cacheKey);
    texCache.set(cacheKey, cached);
    return cached;
  }
  const module = katexModule;
  if (!module) {
    void loadKatex();
    return "";
  }
  try {
    const html = module.renderToString(tex, {
      displayMode: display,
      throwOnError: false,
      trust: false,
      strict: "ignore",
      maxExpand: 200,
      maxSize: 12,
      macros: { ...macros },
    }).replace(/ xmlns="[^"]+"/g, "");
    if (html) {
      texCache.set(cacheKey, html);
      texCacheBytes += html.length * 2;
      while (texCache.size > TEX_CACHE_LIMIT || texCacheBytes > TEX_CACHE_MAX_BYTES) {
        const oldestKey = texCache.keys().next().value;
        if (oldestKey === undefined) break;
        const evicted = texCache.get(oldestKey);
        texCache.delete(oldestKey);
        if (evicted !== undefined) texCacheBytes = Math.max(0, texCacheBytes - evicted.length * 2);
      }
    }
    return html;
  } catch {
    return "";
  }
}

type BibEntry = { title?: string; author?: string; year?: string };

/** Lightweight BibTeX key/field reader; enough for citation labels and titles. */
export function parseBibtex(text: string): Record<string, BibEntry> {
  const entries: Record<string, BibEntry> = {};
  const header = /@\w+\s*\{\s*([^,\s]+)\s*,/g;
  let match: RegExpExecArray | null;
  while ((match = header.exec(text)) !== null) {
    const key = match[1]!;
    const start = match.index + match[0].length;
    let depth = 1;
    let end = start;
    for (; end < text.length && depth > 0; end++) {
      if (text[end] === "{") depth++;
      else if (text[end] === "}") depth--;
    }
    const body = text.slice(start, Math.max(start, end - 1));
    const field = (name: string): string | undefined => {
      const found = new RegExp(
        `\\b${name}\\s*=\\s*(?:\\{((?:[^{}]|\\{[^{}]*\\})*)\\}|"([^"]*)"|([^,\\n]+))`,
        "i",
      ).exec(body);
      const value = found?.[1] ?? found?.[2] ?? found?.[3];
      return value == null ? undefined : value.replace(/\s+/g, " ").trim();
    };
    entries[key] = { title: field("title"), author: field("author"), year: field("year") };
    header.lastIndex = end;
  }
  return entries;
}

function citationLabel(entry: BibEntry): string {
  if (!entry.author) return entry.title ?? "";
  const first = entry.author.split(/\s+and\s+/i)[0]!.trim();
  const surname = first.includes(",") ? first.split(",")[0]!.trim() : first.split(/\s+/).at(-1) ?? first;
  return entry.year ? `${surname} ${entry.year}` : surname;
}

function cleanMathRow(row: string): string {
  return row
    .replace(/\\label\s*\{[^{}]*\}/g, "")
    .replace(/\\tag\*?\s*\{[^{}]*\}/g, "")
    .replace(/\\nonumber\b/g, "")
    .replace(/\\notag\b/g, "")
    .trim();
}

/** Split a math body on top-level `\\`, leaving nested environments/braces intact. */
function splitTopLevelRows(content: string): string[] {
  const rows: string[] = [];
  let braces = 0;
  let envs = 0;
  let start = 0;
  for (let i = 0; i < content.length; i++) {
    const ch = content[i];
    if (ch === "\\") {
      const rest = content.slice(i + 1);
      if (rest.startsWith("begin{")) {
        envs++;
        const close = content.indexOf("}", i + 7);
        if (close !== -1) i = close;
        continue;
      }
      if (rest.startsWith("end{")) {
        envs = Math.max(0, envs - 1);
        const close = content.indexOf("}", i + 5);
        if (close !== -1) i = close;
        continue;
      }
      if (rest.startsWith("\\") && braces === 0 && envs === 0) {
        rows.push(content.slice(start, i));
        i++;
        let j = i + 1;
        if (content[j] === "[") {
          const close = content.indexOf("]", j + 1);
          if (close !== -1 && !content.slice(j + 1, close).includes("\n")) i = close;
        }
        start = i + 1;
        continue;
      }
    } else if (ch === "{") {
      braces++;
    } else if (ch === "}") {
      braces = Math.max(0, braces - 1);
    }
  }
  rows.push(content.slice(start));
  return rows;
}

function mathBlockTex(block: MathBlock): string {
  const base = block.env.replace(/\*$/, "");
  if (base === "align" || base === "flalign" || base === "eqnarray") {
    const rows = splitTopLevelRows(block.content).map(cleanMathRow)
      .filter((row, _index, all) => row.length > 0 || all.length === 1);
    return `\\begin{aligned}${rows.join(" \\\\ ")}\\end{aligned}`;
  }
  if (base === "gather" || base === "multline") {
    const rows = splitTopLevelRows(block.content).map(cleanMathRow)
      .filter((row, _index, all) => row.length > 0 || all.length === 1);
    return `\\begin{gathered}${rows.join(" \\\\ ")}\\end{gathered}`;
  }
  return cleanMathRow(block.content);
}

function findArtifactForAsset(path: string, files: ArtifactRow[]): ArtifactRow | undefined {
  const normalized = path.replace(/^\.\//, "");
  const base = normalized.split("/").at(-1) ?? normalized;
  return files.find((file) => {
    const name = (file.filename ?? "").replace(/^\.\//, "");
    return name === normalized || name.endsWith(`/${normalized}`) || (name.split("/").at(-1) ?? name) === base;
  });
}

function splitCells(row: string): string[] {
  const cells: string[] = [];
  let braces = 0;
  let start = 0;
  for (let i = 0; i < row.length; i++) {
    const ch = row[i];
    if (ch === "\\") {
      i++;
      continue;
    }
    if (ch === "{") braces++;
    else if (ch === "}") braces = Math.max(0, braces - 1);
    else if (ch === "&" && braces === 0) {
      cells.push(row.slice(start, i).trim());
      start = i + 1;
    }
  }
  cells.push(row.slice(start).trim());
  return cells;
}

function parseTabular(content: string): { rows: string[][]; header: boolean } | null {
  const match = /\\begin\{tabular\*?\}(?:\{[^{}]*\})?(?:\{[^{}]*\})?([\s\S]*?)\\end\{tabular\*?\}/.exec(content);
  if (!match) return null;
  const body = match[1] ?? "";
  const rows: string[][] = [];
  let header = false;
  for (const rawRow of splitTopLevelRows(body)) {
    const cleaned = rawRow
      .replace(/\\(?:hline|toprule|midrule|bottomrule)\b/g, "")
      .replace(/\\cline\s*\{[^{}]*\}/g, "")
      .trim();
    if (!cleaned) continue;
    if (!rows.length && /\\(?:hline|toprule|midrule)\b/.test(rawRow)) header = true;
    rows.push(splitCells(cleaned));
  }
  if (!rows.length) return null;
  return { rows, header: header && rows.length > 1 };
}

type PreviewContext = {
  doc: LatexDocument;
  bib: Record<string, BibEntry>;
  files: ArtifactRow[];
};

function MathView({ tex, display, hash, content, macros }: {
  tex: string; display: boolean; hash: string; content: string; macros: Readonly<Record<string, string>>;
}) {
  const html = renderTexCached(tex, display, hash, content, macros);
  if (html) {
    return <span class={display ? "osd-math-block" : "osd-math-inline"} dangerouslySetInnerHTML={{ __html: html }} />;
  }
  return <code class="osd-math-fallback" title="公式无法预览">{tex}</code>;
}

function InlineTokens({ tokens, ctx, hash, content }: {
  tokens: InlineToken[]; ctx: PreviewContext; hash: string; content: string;
}) {
  return <>{tokens.map((token, index) => {
    if (token.type === "text") return token.value;
    if (token.type === "math") {
      return <MathView key={index} tex={token.value} display={token.display === true}
        hash={hash} content={content} macros={ctx.doc.macros} />;
    }
    if (token.type === "strong" || token.type === "em") {
      const children = token.children ?? tokenizeInline(token.value);
      const inner = <InlineTokens tokens={children} ctx={ctx} hash={hash} content={content} />;
      return token.type === "strong" ? <strong key={index}>{inner}</strong> : <em key={index}>{inner}</em>;
    }
    if (token.type === "code") return <code key={index}>{token.value}</code>;
    if (token.type === "ref" || token.type === "eqref") {
      const resolved = ctx.doc.labels[token.value]?.number ?? null;
      const shown = resolved != null
        ? (token.type === "eqref" ? `(${resolved})` : resolved)
        : plainCopy("osd.latex.unresolvedRef");
      return <span key={index} class="osd-latex-ref" data-ref={token.value}>{shown}</span>;
    }
    if (token.type === "cite") {
      const keys = token.keys ?? token.value.split(",").map((key) => key.trim()).filter(Boolean);
      const labels = keys.map((key) => {
        const entry = ctx.bib[key];
        return entry ? (citationLabel(entry) || key) : key;
      });
      const titles = keys.map((key) => ctx.bib[key]?.title).filter(Boolean).join("; ");
      return <span key={index} class="osd-latex-cite" data-cite={keys.join(",")} title={titles || undefined}>
        [{labels.join("; ")}{token.option ? `, ${token.option}` : ""}]
      </span>;
    }
    return null;
  })}</>;
}

function InlineBlock({ text, ctx, hash, content }: {
  text: string; ctx: PreviewContext; hash: string; content: string;
}) {
  const tokens = useMemo(() => tokenizeInline(text), [text]);
  return <InlineTokens tokens={tokens} ctx={ctx} hash={hash} content={content} />;
}

function BlockView({ block, ctx }: { block: LatexBlock; ctx: PreviewContext }) {
  switch (block.type) {
    case "title": return <TitleBlockView block={block} ctx={ctx} />;
    case "heading": return <HeadingBlockView block={block} ctx={ctx} />;
    case "math": return <MathBlockView block={block} ctx={ctx} />;
    case "figure": return <FigureBlockView block={block} ctx={ctx} />;
    case "table": return <TableBlockView block={block} ctx={ctx} />;
    case "list": return <ListBlockView block={block} ctx={ctx} />;
    case "code": return <CodeBlockView block={block} />;
    case "paragraph": return <ParagraphBlockView block={block} ctx={ctx} />;
    default: return null;
  }
}

function TitleBlockView({ block, ctx }: { block: TitleBlock; ctx: PreviewContext }) {
  if (!block.title && !block.author && !block.date) return null;
  return <header class="osd-latex-title-block">
    {block.title && <h2><InlineBlock text={block.title} ctx={ctx} hash={block.hash} content={block.source} /></h2>}
    {(block.author || block.date) && <p class="osd-latex-byline">
      {block.author && <InlineBlock text={block.author} ctx={ctx} hash={block.hash} content={block.source} />}
      {block.author && block.date && <span> · </span>}
      {block.date && <InlineBlock text={block.date} ctx={ctx} hash={block.hash} content={block.source} />}
    </p>}
  </header>;
}

function HeadingBlockView({ block, ctx }: { block: HeadingBlock; ctx: PreviewContext }) {
  const Tag = block.level === 1 ? "h3" : block.level === 2 ? "h4" : "h5";
  return <Tag class="osd-latex-heading" data-level={block.level}>
    {block.number && <span class="osd-latex-number">{block.number} </span>}
    <InlineBlock text={block.title} ctx={ctx} hash={block.hash} content={block.source} />
  </Tag>;
}

function MathBlockView({ block, ctx }: { block: MathBlock; ctx: PreviewContext }) {
  const tex = useMemo(() => mathBlockTex(block), [block]);
  return <div class="osd-latex-equation" data-env={block.env} data-labels={block.labels.join(" ")}>
    <MathView tex={tex} display hash={block.hash} content={block.content} macros={ctx.doc.macros} />
    {block.numbers.length > 0 && <span class="osd-latex-eq-numbers">
      {block.numbers.map((number, index) => <span key={index} class="osd-latex-eq-number">({number})</span>)}
    </span>}
  </div>;
}

function FigureBlockView({ block, ctx }: { block: FigureBlock; ctx: PreviewContext }) {
  const include = ctx.doc.includes.find((row) => row.blockId === block.id && row.path === block.includePath)
    ?? ctx.doc.includes.find((row) => row.blockId === block.id);
  const safe = include ? include.safe : block.includePath ? isSafeAssetPath(block.includePath) : true;
  const file = block.includePath && safe ? findArtifactForAsset(block.includePath, ctx.files) : undefined;
  return <figure class="osd-latex-figure">
    {block.includePath && (safe
      ? (file
        ? <img class="osd-latex-figure-img" src={artUrl(file)}
          alt={block.caption ?? block.includePath} loading="lazy" />
        : <p class="osd-latex-asset-note">{plainCopy("osd.latex.missingAsset", block.includePath)}</p>)
      : <p class="osd-latex-asset-note osd-warning">{plainCopy("osd.latex.unsafeAsset", block.includePath)}</p>)}
    {block.caption && <figcaption>
      {block.number && <span class="osd-latex-caption-label">{plainCopy("osd.latex.figure", block.number)} </span>}
      <InlineBlock text={block.caption} ctx={ctx} hash={block.hash} content={block.source} />
    </figcaption>}
  </figure>;
}

function TableBlockView({ block, ctx }: { block: TableBlock; ctx: PreviewContext }) {
  const table = useMemo(() => parseTabular(block.content), [block.content]);
  const renderRow = (row: string[], rowIndex: number, CellTag: "th" | "td") =>
    <tr key={rowIndex}>{row.map((cell, cellIndex) => <CellTag key={cellIndex}>
      <InlineBlock text={cell} ctx={ctx} hash={block.hash} content={block.source} />
    </CellTag>)}</tr>;
  return <figure class="osd-latex-table">
    {table
      ? <table>
        {table.header && <thead>{renderRow(table.rows[0]!, 0, "th")}</thead>}
        <tbody>{(table.header ? table.rows.slice(1) : table.rows).map((row, index) =>
          renderRow(row, table.header ? index + 1 : index, "td"))}</tbody>
      </table>
      : <pre class="osd-latex-code">{block.content}</pre>}
    {block.caption && <figcaption>
      {block.number && <span class="osd-latex-caption-label">{plainCopy("osd.latex.table", block.number)} </span>}
      <InlineBlock text={block.caption} ctx={ctx} hash={block.hash} content={block.source} />
    </figcaption>}
  </figure>;
}

function ListBlockView({ block, ctx }: { block: ListBlock; ctx: PreviewContext }) {
  if (block.env === "description") {
    return <dl class="osd-latex-list">{(block.items as readonly string[]).map((item, index) => {
      const match = /^\[([^\]]*)\]\s*([\s\S]*)$/.exec(item);
      const term = match?.[1] ?? "";
      const body = match ? match[2] ?? "" : item;
      return <div key={index}>
        {term && <dt>{term}</dt>}
        <dd><InlineBlock text={body} ctx={ctx} hash={block.hash} content={block.source} /></dd>
      </div>;
    })}</dl>;
  }
  const Tag = block.ordered ? "ol" : "ul";
  return <Tag class="osd-latex-list">{block.items.map((item, index) => <li key={index}>
    <InlineBlock text={item} ctx={ctx} hash={block.hash} content={block.source} />
  </li>)}</Tag>;
}

function CodeBlockView({ block }: { block: CodeBlock }) {
  return <pre class="osd-latex-code" data-language={block.language ?? undefined}>
    <code>{block.lines.join("\n")}</code>
  </pre>;
}

function ParagraphBlockView({ block, ctx }: { block: ParagraphBlock; ctx: PreviewContext }) {
  return <p><InlineBlock text={block.content} ctx={ctx} hash={block.hash} content={block.content} /></p>;
}

type ParsedState = {
  source: string;
  doc: LatexDocument;
  blocks: LatexBlock[];
  diff: BlockDiff;
};

function buildParsed(previous: ParsedState | null, source: string): ParsedState {
  const parsed = parseLatexDocument(source);
  const diff = diffLatexBlocks(previous?.doc.blocks ?? null, parsed.blocks);
  const doc: LatexDocument = { ...parsed, blocks: diff.blocks };
  return { source, doc, blocks: diff.blocks, diff };
}

function lineOffset(value: string, line: number): number {
  const lines = value.split("\n");
  const target = Math.max(1, Math.min(line, Math.max(1, lines.length)));
  let offset = 0;
  for (let i = 1; i < target; i++) offset += (lines[i - 1]?.length ?? 0) + 1;
  return offset;
}

function threeWayMerge(base: string, mine: string, disk: string): string {
  if (mine === base) return disk;
  if (disk === base) return mine;
  if (mine === disk) return mine;
  // Both sides diverged from the baseline: preserve both explicitly with
  // conflict markers instead of silently dropping disk changes on the next save.
  return [
    "<<<<<<< LOCAL",
    mine,
    "=======",
    disk,
    ">>>>>>> DISK",
  ].join("\n");
}

export function LatexSplitEditor({
  filename,
  initial = "",
  artifact,
  sessionId,
  files,
  onSaved,
}: {
  filename: string;
  initial?: string;
  artifact?: ArtifactRow;
  sessionId?: string;
  files?: ArtifactRow[];
  onSaved?: (versionId: string) => void;
}) {
  const connected = !!(artifact && sessionId && !artifact._exactVersion && artifact.id);
  const [editorOverride, setEditorOverride] = useState<ArtifactRow>();
  const activeArtifact = editorOverride ?? artifact;
  const editor = useMemo(() => {
    if (!connected || !sessionId || !artifact?.id || !activeArtifact) return undefined;
    return artifactEditors.open(sessionId, activeArtifact);
  }, [connected, sessionId, artifact?.id, activeArtifact]);
  const draftRevision = artifactDraftRevision.value;

  const initialSource = editor?.phase === "ready" ? editor.text : initial;
  const initialParsed = useRef<ParsedState | null>(null);
  if (!initialParsed.current) initialParsed.current = buildParsed(null, initialSource);
  const [source, setSource] = useState(initialSource);
  const [parsed, setParsed] = useState<ParsedState>(initialParsed.current);
  const parsedRef = useRef(parsed);
  const typingRef = useRef(false);
  const editorText = editor?.text;
  const editorPhase = editor?.phase;
  const pendingMergeRef = useRef<string | null>(null);

  // Debounce typing (~150 ms); initial/programmatic source parses immediately.
  useEffect(() => {
    if (source === parsedRef.current.source) return;
    if (typingRef.current) {
      const timer = setTimeout(() => {
        typingRef.current = false;
        const next = buildParsed(parsedRef.current, source);
        parsedRef.current = next;
        setParsed(next);
      }, 150);
      return () => clearTimeout(timer);
    }
    const next = buildParsed(parsedRef.current, source);
    parsedRef.current = next;
    setParsed(next);
  }, [source]);

  // Keep the textarea in sync with the persistent draft store without ever
  // replacing unsaved edits when a new disk version arrives.
  useEffect(() => {
    if (!editor || editorPhase !== "ready") return;
    if (pendingMergeRef.current != null) {
      const merged = pendingMergeRef.current;
      pendingMergeRef.current = null;
      typingRef.current = false;
      if (merged !== editorText) editor.change(merged);
      setSource(editor.text);
      return;
    }
    if (editorText != null) {
      typingRef.current = false;
      setSource((current) => current === editorText ? current : editorText);
    }
  }, [editor, editorPhase, editorText, draftRevision]);

  const [activeBlockId, setActiveBlockId] = useState<string>();
  const [conflictVisible, setConflictVisible] = useState(false);
  const [conflictError, setConflictError] = useState("");
  const dismissedConflict = useRef("");
  const incomingVersion = artifact?.version_id ?? artifact?.latest_version_id ?? "";
  const baselineVersion = editor?.baseline?.versionId ?? "";
  const conflictKey = (() => {
    if (!connected || !editor) return "";
    const dirty = editor.dirty || (editor.baseline ? editor.text !== editor.baseline.original : false);
    if (editor.problem === "conflict") {
      return `${incomingVersion || editor.observed?.versionId || "conflict"}|${baselineVersion}`;
    }
    if (incomingVersion && baselineVersion && incomingVersion !== baselineVersion && dirty) {
      return `${incomingVersion}|${baselineVersion}`;
    }
    return "";
  })();
  useEffect(() => {
    if (!conflictKey) { setConflictVisible(false); return; }
    if (conflictKey !== dismissedConflict.current) setConflictVisible(true);
  }, [conflictKey]);

  const previewRef = useRef<HTMLElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [opened, setOpened] = useState(filename);
  const readFile = useAction<string>();

  const [, setKatexEpoch] = useState(0);
  useEffect(() => {
    if (katexModule) return;
    let alive = true;
    void loadKatex().then((module) => {
      if (alive && module) setKatexEpoch((value) => value + 1);
    });
    return () => { alive = false; };
  }, []);

  const [canCompile, setCanCompile] = useState(false);
  const [diagnostics, setDiagnostics] = useState<TexDiagnostic[]>([]);
  const [compiledPdf, setCompiledPdf] = useState<LatexCompileResult["pdf_artifact"]>();
  const [compileError, setCompileError] = useState("");
  const compile = useAction<LatexCompileResult>();
  useEffect(() => {
    let alive = true;
    void cachedCapabilities().then((capabilities) => {
      if (alive) setCanCompile(capabilities.tex_compile_available === true);
    }, () => { /* compilation stays hidden when capabilities are unavailable */ });
    return () => { alive = false; };
  }, []);

  const bibFiles = (files ?? []).filter((file) => /\.bib$/i.test(file.filename ?? "") && file.id);
  const bibKey = bibFiles.map((file) => `${file.id}:${file.version_id ?? file.latest_version_id ?? ""}`).join("|");
  const [bib, setBib] = useState<Record<string, BibEntry>>({});
  useEffect(() => {
    if (!bibFiles.length) { setBib({}); return; }
    let alive = true;
    void Promise.all(bibFiles.map(async (file) => {
      try {
        const response = await fetch(artUrl(file), { credentials: "same-origin" });
        if (!response.ok) return "";
        return await response.text();
      } catch {
        return "";
      }
    })).then((texts) => {
      if (alive) setBib(parseBibtex(texts.join("\n")));
    });
    return () => { alive = false; };
  // bibKey identifies the set and versions of BibTeX inputs.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bibKey]);

  const allFiles = files ?? [];
  const context: PreviewContext = { doc: parsed.doc, bib, files: allFiles };

  function syncActiveFromTextarea() {
    const textarea = textareaRef.current;
    if (!textarea) return;
    const before = textarea.value.slice(0, textarea.selectionStart ?? 0);
    const line = before.split("\n").length;
    const block = findBlockForLine(parsed.doc.blocks, line);
    const id = block?.id;
    setActiveBlockId((current) => current === id ? current : id);
  }

  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    const before = textarea.value.slice(0, textarea.selectionStart ?? 0);
    const line = before.split("\n").length;
    const block = findBlockForLine(parsed.doc.blocks, line);
    const id = block?.id;
    setActiveBlockId((current) => current === id ? current : id);
  }, [parsed]);

  useEffect(() => {
    if (!activeBlockId) return;
    const node = previewRef.current?.querySelector<HTMLElement>(`[data-block-id="${activeBlockId}"]`);
    node?.scrollIntoView?.({ block: "nearest" });
  }, [activeBlockId, parsed]);

  function moveCursorToLine(line: number) {
    const textarea = textareaRef.current;
    if (!textarea) return;
    const offset = lineOffset(textarea.value, line);
    textarea.focus();
    textarea.setSelectionRange(offset, offset);
  }

  function moveCursorToBlock(block: LatexBlock) {
    const line = findLineForBlock(parsed.doc.blocks, block.id) ?? block.startLine;
    setActiveBlockId(block.id);
    moveCursorToLine(line);
  }

  async function compilePdf() {
    if (!canCompile) return;
    setDiagnostics([]);
    setCompiledPdf(undefined);
    setCompileError("");
    const result = await compile.run(() => osd.docs.compileLatex({
      path: filename,
      ...(artifact?.id ? { artifact_id: artifact.id } : {}),
      ...(artifact?.version_id ? { version_id: artifact.version_id } : {}),
      ...(sessionId ? { session_id: sessionId } : {}),
      ...(artifact?.project_id ? { project_id: artifact.project_id } : {}),
      source,
    }));
    if (!result) return;
    setDiagnostics(parseTexLog(result.log ?? ""));
    setCompiledPdf(result.pdf_artifact);
    if (result.ok === false) setCompileError(result.error || plainCopy("osd.latex.compileFailed"));
  }

  function resolveDiskVersion(): string {
    const observed = editor?.observed?.versionId ?? "";
    const advancedIncoming = incomingVersion && incomingVersion !== baselineVersion ? incomingVersion : "";
    if (editor?.problem === "conflict") {
      return observed || advancedIncoming || incomingVersion || observed;
    }
    return advancedIncoming || incomingVersion || observed;
  }

  async function fetchDiskText(): Promise<string> {
    if (!activeArtifact?.id) throw new Error(plainCopy("osd.latex.conflictLoadFailed"));
    const diskVersion = resolveDiskVersion();
    const row: ArtifactRow = diskVersion
      ? { ...activeArtifact, version_id: diskVersion, _exactVersion: true }
      : { ...activeArtifact };
    const response = await fetch(artUrl(row), { credentials: "same-origin" });
    if (!response.ok) throw new Error(plainCopy("osd.latex.conflictLoadFailed"));
    return await response.text();
  }

  function reopenWithDisk(diskVersion: string, pendingText?: string): boolean {
    if (editor && !artifactEditors.discard(editor)) return false;
    pendingMergeRef.current = pendingText ?? null;
    dismissedConflict.current = "";
    setConflictVisible(false);
    setConflictError("");
    const nextArtifact: ArtifactRow = activeArtifact
      ? {
        ...activeArtifact,
        ...(diskVersion ? { version_id: diskVersion, latest_version_id: diskVersion } : {}),
      }
      : { id: artifact?.id ?? "", filename: artifact?.filename ?? filename };
    setEditorOverride(nextArtifact);
    return true;
  }

  function keepMine() {
    dismissedConflict.current = conflictKey;
    setConflictVisible(false);
    setConflictError("");
  }

  async function reloadDisk() {
    setConflictError("");
    try {
      const diskText = await fetchDiskText();
      const diskVersion = resolveDiskVersion();
      typingRef.current = false;
      setSource(diskText);
      if (!reopenWithDisk(diskVersion)) setConflictError(plainCopy("osd.latex.conflictLoadFailed"));
    } catch (error: unknown) {
      setConflictError(error instanceof Error ? error.message : plainCopy("osd.latex.conflictLoadFailed"));
    }
  }

  async function mergeBaseline() {
    setConflictError("");
    try {
      const diskText = await fetchDiskText();
      const diskVersion = resolveDiskVersion();
      const baseline = editor?.baseline?.original ?? initial;
      const merged = threeWayMerge(baseline, source, diskText);
      typingRef.current = false;
      setSource(merged);
      if (!reopenWithDisk(diskVersion, merged)) setConflictError(plainCopy("osd.latex.conflictLoadFailed"));
    } catch (error: unknown) {
      setConflictError(error instanceof Error ? error.message : plainCopy("osd.latex.conflictLoadFailed"));
    }
  }

  async function saveConnected() {
    if (!editor || !editor.canSave || !editor.dirty || editor.phase === "saving") return;
    setConflictError("");
    const result = await editor.save();
    if (!result) return;
    dismissedConflict.current = "";
    const nextArtifact: ArtifactRow = activeArtifact
      ? { ...activeArtifact, version_id: result.version_id, latest_version_id: result.version_id }
      : { id: artifact?.id ?? "", filename: artifact?.filename ?? filename, version_id: result.version_id };
    setEditorOverride(nextArtifact);
    onSaved?.(result.version_id);
  }

  async function openSource(event: Event) {
    const file = (event.currentTarget as HTMLInputElement).files?.[0];
    if (!file) return;
    const bytes = await readFile.run(async () => {
      if (file.size > 500_000) throw new Error("LaTeX 源文件超过 500 KB");
      return file.text();
    });
    if (bytes != null) {
      typingRef.current = false;
      setOpened(file.name);
      if (editor?.canSave) editor.change(bytes);
      setSource(bytes);
    }
  }

  const pdfId = compiledPdf?.artifact_id ?? compiledPdf?.id;
  const pdfRow: ArtifactRow | undefined = compiledPdf && pdfId
    ? {
      id: pdfId,
      artifact_id: pdfId,
      filename: compiledPdf.filename ?? "compiled.pdf",
      version_id: compiledPdf.version_id,
      latest_version_id: compiledPdf.version_id,
      project_id: artifact?.project_id ?? undefined,
      root_frame_id: sessionId,
      _exactVersion: !!compiledPdf.version_id,
    }
    : undefined;

  return <>
    <div class="osd-actions osd-latex-actions">
      <label>{plainCopy("osd.latex.open")}<input type="file" accept=".tex,text/x-tex,text/plain" onChange={openSource} /></label>
      <button type="button" disabled={!source} onClick={() => downloadText(opened || filename || "document.tex", source)}>
        {plainCopy("osd.latex.download")}
      </button>
      {connected && editor && <button type="button" class="osd-primary"
        data-action="save-latex"
        disabled={!editor.canSave || !editor.dirty || editor.phase === "saving"}
        onClick={() => { void saveConnected(); }}>
        {editor.phase === "saving" ? plainCopy("osd.latex.saving") : plainCopy("osd.latex.save")}
      </button>}
      {canCompile && <button type="button" data-action="compile-pdf" disabled={compile.busy} onClick={() => { void compilePdf(); }}>
        {compile.busy ? plainCopy("osd.latex.compiling") : plainCopy("osd.latex.compile")}
      </button>}
    </div>
    <Feedback error={readFile.error} />
    {connected && editor?.phase === "loading" && <p class="osd-muted" role="status">{plainCopy("osd.latex.loading")}</p>}
    {connected && editor?.problem === "load" && <p class="osd-warning" role="alert">{plainCopy("osd.latex.loadFailed")}</p>}
    {connected && editor?.problem === "unknown" && <p class="osd-warning" role="alert">{plainCopy("osd.latex.saveUnknown")}</p>}
    {conflictVisible && <div class="osd-latex-conflict osd-warning" role="alert" data-conflict="version">
      <strong>{plainCopy("osd.latex.conflictTitle")}</strong>
      <p class="osd-muted">{plainCopy("osd.latex.conflictHint")}</p>
      <div class="osd-actions">
        <button type="button" data-action="keep-mine" onClick={keepMine}>{plainCopy("osd.latex.keepMine")}</button>
        <button type="button" data-action="merge-baseline" onClick={() => { void mergeBaseline(); }}>{plainCopy("osd.latex.mergeBaseline")}</button>
        <button type="button" data-action="reload-disk" onClick={() => { void reloadDisk(); }}>{plainCopy("osd.latex.reloadDisk")}</button>
      </div>
      {conflictError && <p role="alert">{conflictError}</p>}
    </div>}
    {compileError && <p class="osd-warning" role="alert">{compileError}</p>}
    <Feedback busy={compile.busy} error={compile.error} />
    {compiledPdf && <div class="osd-latex-pdf-result" role="status">
      <strong>{plainCopy("osd.latex.pdfResult")}</strong>
      {compiledPdf.filename && <code>{compiledPdf.filename}</code>}
      {pdfRow && <div class="osd-actions">
        <button type="button" onClick={() => window.dispatchEvent(new CustomEvent("osd:open-rich-doc", { detail: pdfRow }))}>
          {plainCopy("osd.latex.openPdf")}
        </button>
        <a href={artUrl(pdfRow)} download={compiledPdf.filename ?? undefined}>{plainCopy("osd.latex.downloadPdf")}</a>
      </div>}
    </div>}
    {!!diagnostics.length && <div class="osd-latex-diagnostics" aria-label={plainCopy("osd.latex.diagnostics")}>
      <strong>{plainCopy("osd.latex.diagnostics")}</strong>
      {diagnostics.map((diagnostic, index) => <button key={index} type="button"
        class="osd-latex-diagnostic"
        data-line={diagnostic.line ?? undefined}
        data-severity={diagnostic.severity}
        onClick={() => { if (diagnostic.line != null) moveCursorToLine(diagnostic.line); }}>
        {diagnostic.line != null && <span class="osd-latex-diag-line">{plainCopy("osd.latex.line", diagnostic.line)}</span>}
        <span class="osd-latex-diag-msg">{diagnostic.message}</span>
      </button>)}
    </div>}
    <div class="osd-latex-split">
      <label>{plainCopy("osd.latex.source")}
        <textarea ref={textareaRef} rows={18} value={source} spellcheck={false}
          onInput={(event) => {
            const next = event.currentTarget.value;
            typingRef.current = true;
            setSource(next);
            if (editor?.canSave) editor.change(next);
            syncActiveFromTextarea();
          }}
          onKeyUp={syncActiveFromTextarea}
          onClick={syncActiveFromTextarea}
          onSelect={syncActiveFromTextarea}
        />
      </label>
      <article ref={previewRef} class="osd-paper osd-latex-preview" aria-label={plainCopy("osd.latex.preview")}>
        {source.trim()
          ? parsed.blocks.map((block) => <div key={block.key}
            class={`osd-latex-block osd-latex-block-${block.type}`}
            data-block-id={block.id}
            data-start-line={block.startLine}
            data-active-block={activeBlockId === block.id ? "true" : undefined}
            onClick={() => moveCursorToBlock(block)}>
            <BlockView block={block} ctx={context} />
          </div>)
          : <p class="osd-muted">{plainCopy("osd.latex.empty")}</p>}
      </article>
    </div>
  </>;
}
