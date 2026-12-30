/**
 * Self-contained markdown renderer. Port of app.js:12709-12876.
 *
 * Invariants (do not "modernize"):
 *  1. STREAMING SAFETY — an unclosed fence still renders as code, never as
 *     headings / a leaked ```lang line.
 *  2. Inline code spans are tokenized out first so emphasis/link processing
 *     never touches their contents.
 *  3. Whole-string esc() runs before any markup replacement.
 *  4. Attribute captures go through escQuote.
 *  5. Link href scheme whitelist is exactly `(https?:|mailto:|/|#)`.
 *  6. No marked, no DOMPurify.
 *
 * mdCodeBlock's copy chrome reads the real dictionary; `copy.ts` handles its
 * clicks (one delegated listener, like app.js).
 */

import { t } from "../../i18n/runtime";
import { artifacts, projectArtifacts } from "../../stores/artifacts";
import {
  formatCellLinkLabel,
  formatCellLinkTitle,
  parseFenceCellId,
  resolveNotebookCell,
} from "./code-cell";
import { esc, escQuote } from "./esc";
import { mdHighlight } from "./highlight";
import { inlineMath, renderMath, renderMermaid } from "./rich";
import { closesDisplayMath, displayMathLine } from "./stable-cut";

/**
 * `{{artifact:id}}` names the file, not the raw id, whenever the session or
 * project artifact cache knows the id. An unknown id falls back to itself.
 */
function artifactDisplayName(refId: string): string {
  const pool = [
    ...((artifacts.value || []) as Array<Record<string, unknown>>),
    ...((projectArtifacts.value || []) as Array<Record<string, unknown>>),
  ];
  const hit = pool.find((a) => {
    if (!a || typeof a !== "object") return false;
    const id = String(a.artifact_id ?? a.id ?? "");
    return id === refId || String(a.version_id ?? "") === refId;
  });
  return (hit && String(hit.filename || "")) || refId;
}

const COPY_ICON =
  '<svg class="ic-svg" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></svg>';

export type MdCodeBlockOptions = {
  cellId?: string | null;
  resources?: "default" | "none";
};

export function mdCodeBlock(code: string, lang: string, options: MdCodeBlockOptions = {}): string {
  const label = (lang || "").trim();
  const displayLang = label || "text";
  const allowLink = options.resources !== "none";
  const cellId = allowLink && options.cellId ? String(options.cellId).trim() : "";
  const resolved = cellId ? resolveNotebookCell(cellId) : null;
  const cellAttr = cellId ? ' data-cell-id="' + escQuote(cellId) + '"' : "";
  const execLink = resolved
    ? '<button class="cb-exec-link' +
      (resolved.hasError ? " is-error" : "") +
      '" type="button" data-notebook-cell-id="' +
      escQuote(resolved.id) +
      '" title="' +
      escQuote(formatCellLinkTitle(resolved)) +
      '">' +
      esc(formatCellLinkLabel(resolved)) +
      "</button>"
    : "";
  return (
    '<div class="codeblock" data-lang="' +
    escQuote(displayLang.toLowerCase()) +
    '"' +
    cellAttr +
    ">" +
    '<div class="cb-head"><span class="cb-lang">' +
    esc(displayLang) +
    "</span>" +
    '<div class="cb-actions">' +
    execLink +
    '<button class="cb-copy" type="button" title="' +
    esc(t("code.copy.title")) +
    '">' +
    COPY_ICON +
    '<span class="cb-copy-t">' +
    esc(t("msgAction.copy")) +
    "</span></button></div></div>" +
    "<pre><code>" +
    mdHighlight(code, label) +
    "</code></pre></div>"
  );
}

/**
 * 0.2.0 stored every default completion link as `/api/artifacts/<id>`, a path
 * the contract-v1 gateway answers with 404 (it deliberately has no
 * un-versioned alias), so a reopened session's "Artifacts:" list was dead.
 * Exactly that one-segment form is rewritten onto the versioned reader; any
 * other href -- deeper paths, a query or fragment, dot segments -- is left as
 * written.
 */
const LEGACY_ARTIFACT_HREF = /^\/api\/artifacts\/([^/?#]+)$/;
const ARTIFACT_READER = "/api/v1/artifacts/";

function mdHref(href: string): string {
  const m = LEGACY_ARTIFACT_HREF.exec(href);
  const segment = m ? m[1] || "" : "";
  if (!segment || segment === "." || segment === "..") return href;
  return ARTIFACT_READER + segment;
}

const MDC0 = String.fromCharCode(0xe000);
const MDC1 = String.fromCharCode(0xe001);
const MDH0 = String.fromCharCode(0xe003);
const MDH1 = String.fromCharCode(0xe004);
const mdCodeRestore = new RegExp(MDC0 + "(\\d+)" + MDC1, "g");
const mdHtmlRestore = new RegExp(MDH0 + "(\\d+)" + MDH1, "g");

/**
 * A link or image. Its address may hold balanced parentheses, as publisher
 * DOIs do: 10.1016/S0140-6736(20)30183-5.
 */
const LINK_LIKE = /(!?\[[^[\]]*\]\((?:[^()]|\([^()]*\))*\))/g;

/** Rendering options. Defaults keep every other markdown surface unchanged. */
export type MdRenderOptions = {
  /**
   * `"none"` is the notebook-only mode (F7): the rendered markdown belongs to a
   * file that must not make the preview load or execute anything. No `<img>`
   * and no `<a>` is produced anywhere (including nested quotes/lists/tables):
   * an image becomes its escaped alt text only, and a link becomes plain
   * `text (url)`. `"default"` / omitted keeps today's behaviour byte for byte.
   */
  resources?: "default" | "none";
  streaming?: boolean;
};

export function mdInline(t: string | null | undefined, options: MdRenderOptions = {}): string {
  t = String(t == null ? "" : t).replace(/[\uE000\uE001\uE003\uE004]/g, "\uFFFD");
  // Keep inline code-span plain text separate from generated HTML / math tokens
  // so tag() can restore code text safely inside attributes without ever
  // unwrapping nested <img>, <a>, <button>, or <span class="md-math"> markup.
  const codeTokens: string[] = [];
  const htmlTokens: string[] = [];
  const protectCode = (escapedText: string) => MDC0 + (codeTokens.push(escapedText) - 1) + MDC1;
  const protectHtml = (html: string) => MDH0 + (htmlTokens.push(html) - 1) + MDH1;
  // A generated tag is set aside like a code span: emphasis must not match an
  // underscore of its URL, nor the one in target="_blank". Code spans inside
  // it belong to an attribute and restore as escaped text; nested HTML/math
  // tokens inside an attribute are dropped so raw markup can never break out.
  const tag = (html: string) =>
    protectHtml(
      html
        .replace(mdHtmlRestore, "")
        .replace(mdCodeRestore, (_m, k: string) => escQuote(codeTokens[+k] ?? "")),
    );
  t = t.replace(/`([^`]+)`/g, (_m, c: string) => protectCode(esc(c)));
  // Keep Markdown destinations and image alt attributes out of TeX tokenization.
  t = t.split(LINK_LIKE)
    .map((part, index) => index % 2 ? part : inlineMath(part, protectHtml)).join("");
  t = esc(t);
  // esc() now also escapes quotes (F-08). Capture groups interpolated into a
  // double-quoted HTML attribute still go through escQuote so an alt/href/src
  // value cannot close the attribute even if a future edit reorders the chain.
  // Bracket text excludes `[` as well as `]`: with `[^\]]` every `[` of a
  // long run rescanned the rest of it looking for a `]` (quadratic: 20,000
  // `[` took ~170ms per render). An unbalanced `[` is not link text anyway.
  if (options.resources === "none") {
    // F7: an image is only its escaped alt text; a link is plain text plus the
    // URL in parentheses. Nothing here can become an element or an attribute.
    t = t.replace(/!\[([^[\]]*)\]\([^)]*\)/g, (_m, alt: string) => alt);
    t = t.replace(
      /\[([^[\]]+)\]\(((?:[^()]|\([^()]*\))*)\)/g,
      (_m, text: string, href: string) => (href ? text + " (" + href + ")" : text),
    );
    t = t.replace(/\{\{artifact:([A-Za-z0-9._:-]+)\}\}/g, (_m, refId: string) =>
      esc(artifactDisplayName(refId)),
    );
  } else {
    t = t.replace(
      /!\[([^[\]]*)\]\((data:image\/(?:png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+)\)/g,
      (_m, alt: string, src: string) =>
        tag('<img alt="' + escQuote(alt) + '" src="' + src + '">'),
    );
    t = t.replace(
      /!\[([^[\]]*)\]\((https?:\/\/(?:[^\s()]|\([^\s()]*\))+)\)/g,
      (_m, alt: string, src: string) =>
        tag('<img alt="' + escQuote(alt) + '" src="' + escQuote(src) + '">'),
    );
    t = t.replace(
      /\[([^[\]]+)\]\(((?:https?:|mailto:|\/|#)(?:[^\s()]|\([^\s()]*\))+)\)/g,
      (_m, text: string, href: string) =>
        tag('<a href="' + escQuote(mdHref(href)) + '" target="_blank" rel="noopener">') + text + "</a>",
    );
    t = t.replace(
      /\{\{artifact:([A-Za-z0-9._:-]+)\}\}/g,
      (_m, refId: string) =>
        tag('<button type="button" class="osd-art-ref" data-artifact-ref="' +
        escQuote(refId) +
        '">' +
        esc(artifactDisplayName(refId)) +
        "</button>"),
    );
  }
  t = t.replace(/\*\*\*([^*]+?)\*\*\*/g, "<strong><em>$1</em></strong>");
  t = t.replace(/\*\*([^*]+?)\*\*/g, "<strong>$1</strong>");
  t = t.replace(/(^|[^\w*])__([^_]+?)__(?!\w)/g, "$1<strong>$2</strong>");
  t = t.replace(/(^|[^*])\*([^*\n]+?)\*/g, "$1<em>$2</em>");
  t = t.replace(/(^|[^\w_])_([^_\n]+?)_(?!\w)/g, "$1<em>$2</em>");
  t = t.replace(/~~([^~]+?)~~/g, "<del>$1</del>");
  return t
    .replace(mdHtmlRestore, (_m, k: string) => htmlTokens[+k] ?? "")
    .replace(mdCodeRestore, (_m, k: string) => "<code>" + (codeTokens[+k] ?? "") + "</code>");
}

type MdListItem = { indent: number; ordered: boolean; number: number; text: string };
type MdListCursor = { v: number };

/**
 * Nesting past this renders flat. Both nestings recurse once per level, and
 * a pathological answer (12,000 `>`, or 12,000 ever-deeper list items)
 * overflowed the stack and took the whole history render down with it.
 */
const MAX_NESTING = 32;

function mdBuildList(
  items: MdListItem[],
  cur: MdListCursor,
  depth: number,
  options: MdRenderOptions,
): string {
  const start = items[cur.v];
  if (!start) return "<ul></ul>";
  const ordered = start.ordered;
  const indent = start.indent;
  const nests = depth < MAX_NESTING;
  // Steps split by a code block are separate lists: the second goes on counting.
  let html = !ordered ? "<ul>" : start.number === 1 ? "<ol>" : '<ol start="' + start.number + '">';
  while (cur.v < items.length) {
    const item = items[cur.v];
    if (!item || item.indent < indent) break;
    if (item.indent > indent && nests) break;
    const text = item.text;
    cur.v++;
    let nested = "";
    const next = items[cur.v];
    if (next && next.indent > indent && nests) nested = mdBuildList(items, cur, depth + 1, options);
    html += "<li>" + mdInline(text, options) + nested + "</li>";
  }
  return html + "</" + (ordered ? "ol" : "ul") + ">";
}

function mdList(
  lines: string[],
  start: number,
  n: number,
  options: MdRenderOptions,
): { html: string; next: number } {
  const itemRe = /^(\s*)([-*+]|\d+[.)])[ \t]+(.*)$/;
  const items: MdListItem[] = [];
  let i = start;
  while (i < n) {
    const line = lines[i] ?? "";
    const m = line.match(itemRe);
    if (m) {
      items.push({
        indent: (m[1] || "").replace(/\t/g, "  ").length,
        ordered: /\d/.test(m[2] || ""),
        number: Math.min(parseInt(m[2] || "", 10) || 0, 999_999_999),
        text: m[3] || "",
      });
      i++;
    } else if (!line.trim()) {
      let k = i + 1;
      while (k < n && !(lines[k] || "").trim()) k++;
      if (k < n && itemRe.test(lines[k] || "")) {
        i = k;
        continue;
      }
      break;
    } else if (/^\s+\S/.test(line) && items.length) {
      const last = items[items.length - 1];
      if (last) last.text += " " + line.trim();
      i++;
    } else break;
  }
  return { html: mdBuildList(items, { v: 0 }, 0, options), next: i };
}

export function renderMd(src: string | null | undefined, options: MdRenderOptions = {}): string {
  const normalized = String(src == null ? "" : src).replace(/\r\n?/g, "\n");
  const lines = normalized.split("\n");
  return renderLines(lines, 0, options, normalized.endsWith("\n"));
}

function renderLines(
  lines: string[],
  quoteDepth: number,
  options: MdRenderOptions,
  hasTrailingNewline = true,
): string {
  const n = lines.length;
  let i = 0;
  let html = "";
  const fenceRe = /^(\s*)(`{3,}|~{3,})[ \t]*([\w+#.\-]*)(?:[ \t]+([^\n]*))?$/;
  const listRe = /^(\s*)([-*+]|\d+[.)])[ \t]+/;
  const hrRe = /^\s*([-*_])[ \t]*(?:\1[ \t]*){2,}$/;
  const streamingIncompleteTail = !!options.streaming && quoteDepth === 0 && !hasTrailingNewline;
  // Table delimiter row, matched cell-by-cell so there is no nested-quantifier
  // regex to catastrophically backtrack (ReDoS-safe). A cell is `:?-+:?` padded.
  const cellDelimRe = /^[ \t]*:?-+:?[ \t]*$/;
  const isDelimRow = (s: string): boolean => {
    let tr = s.trim();
    if (tr.indexOf("-") === -1) return false;
    if (tr.charAt(0) === "|") tr = tr.slice(1);
    if (tr.charAt(tr.length - 1) === "|") tr = tr.slice(0, -1);
    const parts = tr.split("|");
    for (let j = 0; j < parts.length; j++) {
      if (!cellDelimRe.test(parts[j] || "")) return false;
    }
    return true;
  };
  const looksTable = (idx: number): boolean => {
    const row = lines[idx];
    const next = lines[idx + 1];
    if (streamingIncompleteTail && idx + 1 === n - 1) return false;
    return (
      row != null &&
      row.indexOf("|") !== -1 &&
      idx + 1 < n &&
      next != null &&
      isDelimRow(next)
    );
  };
  while (i < n) {
    const line = lines[i] ?? "";
    const fm = line.match(fenceRe);
    if (fm) {
      const marker = fm[2] || "";
      const fchar = marker.charAt(0);
      const flen = marker.length;
      const lang = fm[3] || "";
      const info = fm[4] || "";
      const code: string[] = [];
      i++;
      // Closing fence detected without a dynamically-built RegExp (regex-injection
      // safe): a line that trims to >= flen of the same fence char and nothing else.
      const isClose = (s: string): boolean => {
        const tr = s.trim();
        if (tr.length < flen) return false;
        for (let j = 0; j < tr.length; j++) if (tr.charAt(j) !== fchar) return false;
        return true;
      };
      while (i < n && !isClose(lines[i] || "")) {
        code.push(lines[i] || "");
        i++;
      }
      const closed = i < n && (!options.streaming || i < n - 1);
      if (i < n) i++;
      const source = code.join("\n");
      const cellId = options.resources === "none" ? null : parseFenceCellId(info);
      const block = mdCodeBlock(source, lang, { cellId, resources: options.resources });
      html += closed && lang.toLowerCase() === "mermaid" ? renderMermaid(source, block) : block;
      continue;
    }
    if (!line.trim()) {
      i++;
      continue;
    }
    const display = displayMathLine(line);
    if (display) {
      let end = i;
      const body = [display.body];
      if (!display.closed) {
        end++;
        while (end < n && !closesDisplayMath(lines[end] ?? "") && !fenceRe.test(lines[end] ?? "")) {
          body.push(lines[end] ?? "");
          end++;
        }
        if (end < n && closesDisplayMath(lines[end] ?? "")) body.push((lines[end] ?? "").trimEnd().slice(0, -2));
      }
      const closed = display.closed || closesDisplayMath(lines[end] ?? "");
      const math = closed && (!options.streaming || end < n - 1) ? renderMath(body.join("\n"), true) : "";
      if (math) {
        html += '<div class="osd-display-math">' + math + "</div>";
        i = end + 1;
        continue;
      }
      if (!display.closed) {
        const stop = closed ? end + 1 : end;
        html += "<p>" + esc(lines.slice(i, stop).join("\n")) + "</p>";
        i = stop;
        continue;
      }
    }
    const hm = line.match(/^(#{1,6})[ \t]+(.*?)[ \t]*#*$/);
    if (hm) {
      const lv = (hm[1] || "").length;
      html += "<h" + lv + ">" + mdInline(hm[2], options) + "</h" + lv + ">";
      i++;
      continue;
    }
    if (hrRe.test(line)) {
      html += "<hr>";
      i++;
      continue;
    }
    if (quoteDepth < MAX_NESTING && /^\s*>\s?/.test(line)) {
      const q: string[] = [];
      while (i < n && /^\s*>\s?/.test(lines[i] || "")) {
        q.push((lines[i] || "").replace(/^\s*>\s?/, ""));
        i++;
      }
      html += "<blockquote>" + renderLines(q, quoteDepth + 1, options) + "</blockquote>";
      continue;
    }
    if (looksTable(i)) {
      const cells = (r: string): string[] =>
        r
          .trim()
          // "\|" is a bar inside a cell, as in \|log2FC\| > 1.
          .replace(/\\\|/g, "\uE002")
          .replace(/^\||\|$/g, "")
          .split("|")
          .map((x) => x.trim().replace(/\uE002/g, "|"));
      const head = cells(lines[i] || "");
      i += 2;
      let t =
        "<table><thead><tr>" +
        head.map((c) => "<th>" + mdInline(c, options) + "</th>").join("") +
        "</tr></thead><tbody>";
      let pendingRow = "";
      while (i < n && (lines[i] || "").indexOf("|") !== -1 && (lines[i] || "").trim()) {
        if (streamingIncompleteTail && i === n - 1) {
          pendingRow = '<div class="md-stream-pending">' + esc(lines[i] || "") + "</div>";
          i++;
          break;
        }
        const r = cells(lines[i] || "");
        t +=
          "<tr>" +
          head.map((_c, ci) => "<td>" + mdInline(r[ci] || "", options) + "</td>").join("") +
          "</tr>";
        i++;
      }
      html += '<div class="md-table-wrap">' + t + "</tbody></table></div>" + pendingRow;
      continue;
    }
    if (listRe.test(line)) {
      const lr = mdList(lines, i, n, options);
      html += lr.html;
      i = lr.next;
      continue;
    }
    const para = [line];
    i++;
    while (
      i < n &&
      (lines[i] || "").trim() &&
      !listRe.test(lines[i] || "") &&
      !fenceRe.test(lines[i] || "") &&
      !displayMathLine(lines[i] || "") &&
      !hrRe.test(lines[i] || "") &&
      !/^(#{1,6}[ \t]|\s*>)/.test(lines[i] || "") &&
      !looksTable(i)
    ) {
      para.push(lines[i] || "");
      i++;
    }
    html += "<p>" + mdInline(para.join(" "), options) + "</p>";
  }
  return html;
}
