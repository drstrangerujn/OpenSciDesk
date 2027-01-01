/**
 * Semantic activity steps. Port of app.js:6043-6458.
 *
 * `searchResultHttpUrl` rebuilds the scheme from a literal so untrusted
 * result data can only reach the URL suffix. `_ocHighlight` is not ported:
 * code blocks use F-08 `mdHighlight` (documented F-08 visible change).
 */

import { v2 } from "../../api/v2Client";
import { t } from "../../i18n/runtime";
import { currentId } from "../../stores/session";
import { stepEls, stream as liveStream } from "../../stores/stream";
import { bytes, looksBinary } from "../artifacts/api";
import { artUrl } from "../artifacts/cache";
import { dockOpen, openViewer } from "../artifacts/ui";
import type { ArtifactRow } from "../artifacts/types";
import { mdHighlight } from "../md/highlight";
import { renderMd } from "../md/render";
import { el } from "../messages/dom";
import { down } from "../messages/scroll";
import { ensure, sealText, type LiveStream } from "../messages/stream";
import { plainCopy } from "../osd/plain-copy";
import { shortRuntime } from "../notebook/kernel";
import { publicText } from "../scrub/scrub";
import { apiErrorText } from "../sessions/api";
import { hint } from "../sessions/chrome";
import { publicList } from "../scrub/lists";
import { sendCopy } from "./copy";
import { icon, iconEl } from "./icon";

export type Step = {
  step_id?: string;
  kind?: string;
  title?: string;
  input?: Record<string, unknown>;
  output?: Record<string, unknown>;
  status?: string;
  summary?: string;
  created_at?: unknown;
  [key: string]: unknown;
};

export type StepHandle = {
  card: HTMLElement;
  body: HTMLElement;
  meta: HTMLElement;
  ic: HTMLElement;
  step: Step;
  /** The body does not show `step` yet: built when the card is next opened. */
  bodyStale?: boolean;
};

/** `lazyBody`: a collapsed card (its body is `display: none`) builds its body on first expand. */
export type StepPaint = { lazyBody?: boolean; keepBody?: boolean };

const STEP_ICON: Record<string, string> = {
  search: "search",
  fetch: "globe",
  plan: "list-check",
  env: "package",
  skill: "book",
  bash: "terminal",
  edit: "pencil",
  write: "file-text",
  read: "file-text",
  files: "files",
  artifact: "download",
  delegate: "users",
  review: "eye-context",
  mcp: "link",
  fold: "box",
  code: "terminal",
  ask_user: "help-circle",
  specialist: "user",
};

export function stepIcon(kind: string | undefined): string {
  return (kind && STEP_ICON[kind]) || "check";
}

function rec(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function stepArtifact(meta: Record<string, unknown>): ArtifactRow {
  const value = (key: string) => typeof meta[key] === "string" ? String(meta[key]) : undefined;
  return {
    id: String(meta.artifact_id),
    artifact_id: String(meta.artifact_id),
    filename: value("filename"),
    content_type: value("content_type"),
    version_id: value("version_id"),
    checksum: value("checksum"),
    root_frame_id: value("root_frame_id"),
    project_id: value("project_id"),
    size_bytes: typeof meta.size_bytes === "number" ? meta.size_bytes : undefined,
  };
}

function openArt(meta: Record<string, unknown>): void {
  if (!meta.artifact_id) return;
  dockOpen();
  void Promise.resolve(openViewer(stepArtifact(meta)))
    .catch((error: unknown) => hint(t("toast.failed", apiErrorText(error)), true));
}

/**
 * "审阅此产物" on an artifact chip: run the async review scoped to exactly
 * this artifact version. Delivery is never blocked; the result lands as a
 * `review_status` event on the producing turn.
 */
async function reviewArtifact(meta: Record<string, unknown>): Promise<void> {
  const sid = String(meta.root_frame_id || currentId.value || "");
  const versionId = typeof meta.version_id === "string" ? meta.version_id : "";
  const artifactId = String(meta.artifact_id || "");
  if (!sid || (!versionId && !artifactId)) return;
  hint(plainCopy("osd.asyncReview.running"), false, true);
  try {
    await v2(`/v2/sessions/${encodeURIComponent(sid)}/reviews`, {
      method: "POST",
      body: { artifact_version_id: versionId || artifactId },
    });
    hint(plainCopy("osd.asyncReview.started"));
  } catch (error) {
    hint(plainCopy("osd.asyncReview.failed", apiErrorText(error)), true);
  }
}

export function binElide(len: number): HTMLElement {
  const d = el("div", "bin-elide");
  d.appendChild(iconEl("file", 13));
  d.appendChild(el("span", null, t("output.binaryElided", bytes(len || 0))));
  return d;
}

export function clipPre(text: unknown, cls?: string): HTMLElement {
  const s = text == null ? "" : String(text);
  if (looksBinary(s)) return binElide(s.length);
  const p = el("pre", "s-pre" + (cls ? " " + cls : ""));
  p.textContent = s.slice(0, 14000);
  return p;
}

function diffView(oldS: string, newS: string): HTMLElement {
  const box = el("div", "s-diff");
  const add = (txt: string, cls: string): void => {
    if (!txt) return;
    const pre = el("pre", "s-pre " + cls);
    txt.split("\n").forEach((line) =>
      pre.appendChild(el("div", null, (cls === "d-del" ? "- " : "+ ") + line)),
    );
    box.appendChild(pre);
  };
  add(oldS, "d-del");
  add(newS, "d-add");
  return box;
}

const LANG_EXT: Record<string, string> = {
  py: "python",
  pyw: "python",
  r: "r",
  sh: "bash",
  bash: "bash",
  zsh: "bash",
  js: "javascript",
  mjs: "javascript",
  ts: "typescript",
  json: "json",
  yaml: "yaml",
  yml: "yaml",
  toml: "toml",
  md: "markdown",
  txt: "text",
  csv: "csv",
  tsv: "tsv",
  tex: "latex",
  sql: "sql",
};

export function langOf(path: string): string {
  const m = (path || "").match(/\.([A-Za-z0-9]+)$/);
  if (!m) return "text";
  const ext = (m[1] || "").toLowerCase();
  return LANG_EXT[ext] || ext;
}

export function baseName(path: string): string {
  return (path || "").replace(/\\/g, "/").split("/").filter(Boolean).pop() || "";
}

export function codeBlock(
  source: string,
  opts: { lang?: string; langLabel?: string; term?: boolean; status?: string; env?: string } = {},
): HTMLElement {
  const lang = opts.lang || "python";
  const wrap = el("div", "os-code" + (opts.term ? " term" : ""));
  const head = el("div", "oc-head");
  const lg = el("span", "oc-lang");
  if (opts.term) lg.appendChild(iconEl("terminal", 12));
  lg.appendChild(el("span", null, opts.langLabel || lang));
  head.appendChild(lg);
  const right = el("div", "oc-right");
  if (opts.status) right.appendChild(el("span", "nbc-status " + opts.status, opts.status));
  if (opts.env) {
    const ev = el("span", "oc-env");
    ev.appendChild(el("span", "oc-env-k", "env"));
    ev.appendChild(el("span", "oc-env-v", opts.env));
    right.appendChild(ev);
  }
  if (right.children.length) head.appendChild(right);
  wrap.appendChild(head);
  const pre = el("pre", "oc-src");
  const code = el("code");
  code.innerHTML = mdHighlight(source, lang);
  pre.appendChild(code);
  wrap.appendChild(pre);
  return wrap;
}

export function outputBlock(
  box: HTMLElement,
  text: unknown,
  opts: { err?: boolean; mode?: string } = {},
): void {
  const raw = text == null ? "" : String(text);
  if (looksBinary(raw)) {
    box.appendChild(binElide(raw.length));
    return;
  }
  const out = el("pre", "oc-out" + (opts.err ? " err" : ""));
  out.textContent = "";
  if (typeof document !== "undefined" && typeof document.createTextNode === "function") {
    out.appendChild(document.createTextNode(raw.slice(0, 14000)));
  } else {
    out.textContent = raw.slice(0, 14000);
  }
  if (opts.mode === "reveal") {
    const tgl = el("button", "oc-out-tgl");
    const label = el("span", null, t("step.artifact.showOutput"));
    tgl.appendChild(label);
    tgl.appendChild(iconEl("chevron-down", 13));
    out.style.display = "none";
    tgl.onclick = () => {
      const show = out.style.display === "none";
      out.style.display = show ? "block" : "none";
      tgl.classList.toggle("open", show);
      label.textContent = show ? t("step.artifact.hideOutput") : t("step.artifact.showOutput");
    };
    box.appendChild(tgl);
  }
  box.appendChild(out);
}

/**
 * Rebuild the scheme from a literal so untrusted result data can only reach
 * the URL suffix. Preserves mixed-case HTTP(S) inputs without allowing
 * javascript:, data:, or protocol-relative URLs to control the href scheme.
 */
export function searchResultHttpUrl(value: unknown): string {
  const raw = typeof value === "string" ? value.trim() : "";
  const lower = raw.toLowerCase();
  const scheme = /^https?:\/\//.exec(lower)?.[0];
  if (scheme) return scheme + raw.slice(scheme.length);
  return "";
}

function delegateTaskChip(view: Record<string, unknown>): HTMLElement {
  const ts = view.task_status;
  let cls = "neutral";
  let key: string | null = null;
  if (ts === "completed") {
    cls = "completed";
    key = "step.delegate.status.completed";
  } else if (ts === "partial") {
    cls = "warning";
    key = "step.delegate.status.partial";
  } else if (ts === "blocked") {
    cls = "warning";
    key = "step.delegate.status.blocked";
  } else if (ts === "failed") {
    cls = "failed";
    key = "step.delegate.status.failed";
  } else if (["stopped", "cancelled"].includes(String(view.stop_reason || ""))) {
    cls = "warning";
    key = "step.delegate.status.stopped";
  } else if (["pending", "running"].includes(String(view.status || ""))) {
    key = "step.delegate.status.pending";
  }
  return el(
    "span",
    "dlg-chip " + cls,
    key ? t(key) : publicText(ts || view.status || "?", 32),
  );
}

function delegateResultRow(view: Record<string, unknown>, compact: boolean): HTMLElement {
  const row = el("div", "dlg-child" + (compact ? " compact" : ""));
  const head = el("div", "dlg-head");
  head.appendChild(delegateTaskChip(view));
  if (view.name || view.child_id) {
    head.appendChild(el("span", "dlg-name", publicText(view.name || view.child_id, 120)));
  }
  if (view.turns != null && view.max_turns) {
    head.appendChild(el("span", "dlg-pill", t("step.delegate.turns", view.turns, view.max_turns)));
  }
  const environment = rec(view.environment);
  const envName = environment.env_name || environment.python;
  if (envName) head.appendChild(el("span", "dlg-pill", publicText(envName, 80)));
  if (view.frame_id) {
    const ref = el("span", "dlg-pill dlg-frame-ref", shortRuntime(view.frame_id));
    ref.title = publicText(view.frame_id, 96);
    head.appendChild(ref);
  }
  row.appendChild(head);
  if (view.summary) row.appendChild(el("div", "dlg-summary", publicText(view.summary, 600)));
  if (view.error) row.appendChild(el("div", "dlg-error", publicText(view.error, 400)));
  if (Array.isArray(view.artifacts) && view.artifacts.length) {
    row.appendChild(
      el(
        "div",
        "dlg-meta",
        t("step.delegate.artifacts") + ": " + publicList(view.artifacts, 20, 120).join(", "),
      ),
    );
  }
  if (Array.isArray(view.missing_artifacts) && view.missing_artifacts.length) {
    row.appendChild(
      el(
        "div",
        "dlg-error",
        t("step.delegate.missingArtifacts") +
          ": " +
          publicList(view.missing_artifacts, 10, 120).join(", "),
      ),
    );
  }
  if (Array.isArray(view.limitations) && view.limitations.length) {
    const lim = el("div", "dlg-limits");
    lim.appendChild(el("div", "dlg-meta", t("step.delegate.limitations") + ":"));
    publicList(view.limitations, 8, 300).forEach((item) =>
      lim.appendChild(el("div", "dlg-limit", "· " + item)),
    );
    row.appendChild(lim);
  }
  return row;
}

function delegateStepBody(_inp: Record<string, unknown>, out: Record<string, unknown>): HTMLElement {
  const wrap = el("div", "dlg-card");
  if (Array.isArray(out.children)) {
    wrap.appendChild(el("div", "dlg-meta", t("step.delegate.children", out.children.length)));
    out.children.forEach((child) =>
      wrap.appendChild(delegateResultRow(rec(child), true)),
    );
  } else {
    wrap.appendChild(delegateResultRow(out, false));
  }
  const raw =
    typeof out.raw === "string" && out.raw ? out.raw : JSON.stringify(out, null, 2);
  const details = el("div", "s-out");
  const tgl = el("button", "s-out-tgl", t("step.delegate.showDetails"));
  const json = el("div", "s-json");
  json.textContent = raw;
  json.style.display = "none";
  tgl.onclick = () => {
    const show = json.style.display === "none";
    json.style.display = show ? "block" : "none";
    tgl.textContent = show
      ? t("step.delegate.hideDetails")
      : t("step.delegate.showDetails");
  };
  details.appendChild(tgl);
  details.appendChild(json);
  wrap.appendChild(details);
  return wrap;
}

/** "p. 3 · line 12" — where in the document a review finding applies. */
function reviewAnchorText(anchor: unknown): string {
  const list = Array.isArray(anchor) ? anchor : anchor ? [anchor] : [];
  const parts = list.map((raw) => {
    const a = rec(raw);
    const idx = a.index != null ? String(a.index) : "";
    if (a.kind === "pdf_page" && idx) return t("review.loc.page", idx);
    if (a.kind === "markdown_line" && idx) return t("review.loc.line", idx);
    if (a.kind === "docx_paragraph" && idx) return t("review.loc.paragraph", idx);
    if (a.kind === "csv_cell") return t("review.loc.cell", String(a.row ?? ""), String(a.column ?? ""));
    return "";
  }).filter(Boolean);
  return parts.join(" · ");
}

export function stepBody(step: Step): HTMLElement {
  const k = step.kind;
  const inp = rec(step.input);
  const out = rec(step.output);
  const box = el("div", "s-inner");
  if (
    k === "delegate" &&
    out &&
    ("task_status" in out || Array.isArray(out.children))
  ) {
    if (inp.request) box.appendChild(clipPre(inp.request, "s-cmd"));
    box.appendChild(delegateStepBody(inp, out));
    return box;
  }
  if (out.error) {
    box.appendChild(clipPre(out.error, "d-del"));
    return box;
  }
  if (k === "review") {
    const verdict = String(out.verdict || "");
    const running = step.status === "running";
    const findings = Array.isArray(out.findings) ? out.findings : Array.isArray(out.issues) ? out.issues : [];
    const verdictKey = running
      ? "review.verdict.running"
      : verdict === "pass"
        ? "review.verdict.pass"
        : verdict === "incomplete"
          ? "review.verdict.incomplete"
          : verdict === "issues"
            ? "review.verdict.issues"
            : "review.verdict.unknown";
    const vhead = el("div", "review-verdict");
    vhead.appendChild(el("strong", null, t(verdictKey)));
    const summary = String(out.summary || step.summary || "").trim();
    if (summary) vhead.appendChild(el("span", "review-verdict-summary", publicText(summary, 300)));
    box.appendChild(vhead);
    const coverage = Array.isArray(out.coverage)
      ? out.coverage
      : typeof out.coverage === "string" && out.coverage.trim()
        ? [out.coverage]
        : [];
    if (coverage.length) {
      box.appendChild(
        el("div", "review-coverage", t("review.coverage") + ": " + publicList(coverage, 6, 160).join("；")),
      );
    }
    // Deliverables this review actually verified, when the run reports them.
    const reviewedArtifacts = Array.isArray(out.reviewed_artifacts)
      ? out.reviewed_artifacts.map(String).filter(Boolean)
      : [];
    if (reviewedArtifacts.length) {
      box.appendChild(
        el(
          "div",
          "review-artifacts",
          plainCopy("osd.review.reviewedArtifacts") + ": " + publicList(reviewedArtifacts, 6, 160).join("；"),
        ),
      );
    }
    findings.forEach((raw) => {
      const issue = rec(raw);
      const row = el("div", "review-issue " + (issue.severity || "medium"));
      const head = el("div", "review-issue-head");
      head.appendChild(el("span", "review-severity", String(issue.severity || "medium")));
      head.appendChild(el("strong", null, String(issue.title || sendCopy("reviewFinding"))));
      if (issue.category) head.appendChild(el("span", "review-category", publicText(issue.category, 60)));
      row.appendChild(head);
      if (issue.detail) row.appendChild(el("div", "review-detail", String(issue.detail)));
      const loc = reviewAnchorText(issue.anchor ?? issue.anchors);
      if (loc) row.appendChild(el("div", "review-location", loc));
      if (issue.evidence) {
        row.appendChild(el("div", "review-evidence", String(issue.evidence)));
      }
      if (issue.suggested_fix) {
        row.appendChild(el("div", "review-fix", t("review.suggestedFix") + ": " + String(issue.suggested_fix)));
      }
      box.appendChild(row);
    });
    if (!running && !findings.length) {
      box.appendChild(
        el("div", "review-empty", verdict === "incomplete" ? t("review.empty.incomplete") : t("review.empty.pass")),
      );
    }
    return box;
  }
  if (k === "search") {
    if (inp.query) box.appendChild(el("div", "s-q", "“" + String(inp.query) + "”"));
    const results = Array.isArray(out.results) ? out.results : [];
    results.forEach((raw) => {
      const r = rec(raw);
      const row = el("div", "s-res");
      const safeUrl = searchResultHttpUrl(r.url);
      const a = el(safeUrl ? "a" : "div", "s-res-t") as HTMLAnchorElement;
      a.textContent = String(r.title || r.url || t("step.search.emptyResult"));
      if (safeUrl) {
        a.href = safeUrl;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
      }
      row.appendChild(a);
      if (r.url) row.appendChild(el("div", "s-res-u", String(r.url)));
      if (r.snippet) row.appendChild(el("div", "s-res-s", String(r.snippet)));
      box.appendChild(row);
    });
    if (out.note) box.appendChild(el("div", "s-note", String(out.note)));
    return box;
  }
  if (k === "fetch") {
    if (inp.url) box.appendChild(el("div", "s-q", String(inp.url)));
    if (out.content) box.appendChild(clipPre(out.content));
    return box;
  }
  if (k === "plan") {
    const todos = (Array.isArray(out.todos) ? out.todos : inp.todos) || [];
    const ul = el("div", "s-plan");
    (Array.isArray(todos) ? todos : []).forEach((raw) => {
      const item = rec(raw);
      const st = String(item.status || "pending");
      const row = el("div", "s-todo " + st);
      const b = el("span", "s-check");
      b.innerHTML = icon(
        st === "completed" ? "check" : st === "in_progress" ? "circle-dot" : "circle",
        13,
      );
      row.appendChild(b);
      row.appendChild(el("span", "s-todo-t", String(item.content || item.title || "")));
      ul.appendChild(row);
    });
    box.appendChild(ul);
    return box;
  }
  if (k === "env") {
    const envs = Array.isArray(out.environments) ? out.environments : [];
    envs.forEach((raw) => {
      const e = rec(raw);
      const row = el("div", "s-env");
      row.appendChild(
        el(
          "span",
          "s-env-n",
          String(e.name || "") + " " + String(e.python_version || e.r_version || ""),
        ),
      );
      const miss = Array.isArray(e.missing) ? e.missing : [];
      if (miss.length) {
        row.appendChild(el("span", "s-env-m", t("step.env.missing", miss.join(", "))));
      } else {
        row.appendChild(el("span", "s-env-ok", t("step.env.ready")));
      }
      box.appendChild(row);
    });
    const installed = Array.isArray(out.installed) ? out.installed : [];
    if (installed.length) {
      box.appendChild(el("div", "s-note", t("step.env.installed", installed.join(", "))));
    }
    if (out.note) box.appendChild(el("div", "s-note", String(out.note)));
    const packages = Array.isArray(inp.packages) ? inp.packages : [];
    if (!envs.length && !installed.length && packages.length) {
      box.appendChild(el("div", "s-note", packages.join(", ")));
    }
    return box;
  }
  if (k === "skill") {
    if (out.content) {
      const md = el("div", "md s-skill");
      md.innerHTML = renderMd(String(out.content));
      box.appendChild(md);
    } else if (out.skills) {
      const list = Array.isArray(out.skills) ? out.skills : [];
      box.appendChild(el("div", "s-note", t("step.skill.list", list.join(", "))));
    } else if (inp.query) box.appendChild(el("div", "s-q", "“" + String(inp.query) + "”"));
    else if (inp.name) box.appendChild(el("div", "s-q", String(inp.name)));
    return box;
  }
  if (k === "bash") {
    if (inp.command) {
      box.appendChild(codeBlock(String(inp.command), { term: true, lang: "bash", langLabel: "shell" }));
    }
    const o = (String(out.stdout || "") + (out.stderr ? "\n" + String(out.stderr) : "")).trim();
    if (o) outputBlock(box, o, { err: !!out.stderr && !out.stdout });
    return box;
  }
  if (k === "edit") {
    box.appendChild(diffView(String(inp.old_string || ""), String(inp.new_string || "")));
    return box;
  }
  if (k === "code") {
    const src = String(inp.code || inp.source || inp.content || "");
    if (src) {
      box.appendChild(
        codeBlock(src, {
          lang: "python",
          env: inp.environment != null ? String(inp.environment) : undefined,
        }),
      );
    }
    const o = (
      String(out.stdout || out.result || "") + (out.stderr ? "\n" + String(out.stderr) : "")
    ).trim();
    if (o) outputBlock(box, o, { mode: "reveal", err: !!out.stderr && !out.stdout });
    return box;
  }
  if (k === "write") {
    if (inp.content != null && inp.content !== "") {
      box.appendChild(
        codeBlock(String(inp.content), {
          lang: langOf(String(inp.path || "")),
          langLabel: baseName(String(inp.path || "")) || undefined,
        }),
      );
    }
    return box;
  }
  if (k === "read") {
    if (out.content != null && out.content !== "") {
      box.appendChild(
        codeBlock(String(out.content), {
          lang: langOf(String(inp.path || "")),
          langLabel: baseName(String(inp.path || "")) || undefined,
        }),
      );
    }
    return box;
  }
  if (k === "files") {
    const rows = Array.isArray(out.matches) ? out.matches : [];
    const lines = rows.map((r) => {
      if (typeof r === "string") return r;
      const item = rec(r);
      if (item.file) {
        return String(item.file) + ":" + String(item.line || "") + "  " + String(item.text || "");
      }
      return String(item.name || JSON.stringify(r));
    });
    if (lines.length) box.appendChild(clipPre(lines.join("\n")));
    else if (inp.pattern) box.appendChild(el("div", "s-q", String(inp.pattern)));
    return box;
  }
  if (k === "artifact") {
    const artsRaw = Array.isArray(out.artifacts)
      ? out.artifacts
      : out.filename
        ? [out]
        : [];
    const arts = artsRaw.map(rec);
    const files = (
      Array.isArray(inp.files) && inp.files.length
        ? inp.files
        : arts.map((a) => a.filename)
    ).filter(Boolean) as unknown[];
    const env = inp.environment || "python";
    const warnText = (a: Record<string, unknown>): string => {
      if (a.placeholder) return String(a.placeholder);
      if (a.l0 || a.level === "l0") return t("step.artifact.l0Warning");
      return typeof a.warning === "string" && a.warning ? a.warning : "";
    };
    const chips = el("div", "s-file-chips");
    files.forEach((fn) => {
      const meta = arts.find((a) => a.filename === fn);
      const chip = el("span", "s-file-chip");
      const nm = el(
        "span",
        "s-fn" + (meta && meta.artifact_id ? " clk" : ""),
        String(fn),
      );
      if (meta && meta.artifact_id) {
        nm.title = t("step.artifact.openArtifact");
        nm.onclick = () => openArt(meta);
      }
      chip.appendChild(nm);
      if (meta && meta.artifact_id) {
        const dl = el("a", "s-fn-dl") as HTMLAnchorElement;
        try {
          dl.href = artUrl({ ...stepArtifact(meta), _exactVersion: !!meta.version_id });
        } catch {
          dl.removeAttribute("href");
        }
        dl.setAttribute("download", "");
        dl.title = t("common.download");
        dl.setAttribute("aria-label", t("common.download"));
        dl.innerHTML = icon("download", 12);
        chip.appendChild(dl);
        const rv = el("button", "s-fn-review") as HTMLButtonElement;
        rv.type = "button";
        rv.textContent = plainCopy("osd.asyncReview.runArtifact");
        rv.title = plainCopy("osd.asyncReview.runArtifact");
        rv.onclick = () => {
          void reviewArtifact(meta);
        };
        chip.appendChild(rv);
      }
      const warn = meta ? warnText(meta) : "";
      if (warn) chip.appendChild(el("span", "s-fn-warn", publicText(warn, 80)));
      chips.appendChild(chip);
    });
    box.appendChild(chips);
    box.appendChild(el("div", "s-env-tag", String(env)));
    if (arts.length && (arts[0]?.artifact_id || arts[0]?.checksum)) {
      const wrap = el("div", "s-out");
      const tgl = el("button", "s-out-tgl", t("step.artifact.showOutput"));
      const json = el("div", "s-json");
      json.textContent = JSON.stringify({ artifacts: arts }, null, 2);
      json.style.display = "none";
      tgl.onclick = () => {
        const show = json.style.display === "none";
        json.style.display = show ? "block" : "none";
        tgl.textContent = show
          ? t("step.artifact.hideOutput")
          : t("step.artifact.showOutput");
      };
      wrap.appendChild(tgl);
      wrap.appendChild(json);
      box.appendChild(wrap);
    }
    const imgArts = arts.filter((a) => {
      const nm = String(a.filename || "").toLowerCase();
      const ct = String(a.content_type || "");
      return (
        a.artifact_id &&
        (ct.startsWith("image/") || /\.(png|jpe?g|gif|webp|svg)$/i.test(nm))
      );
    });
    if (imgArts.length) {
      const figs = el("div", "s-figs");
      imgArts.forEach((a) => {
        const fig = el("figure", "s-fig");
        fig.title = t("step.artifact.openArtifact");
        const im = el("img") as HTMLImageElement;
        const artifact = stepArtifact(a);
        im.src = artUrl({ ...artifact, _exactVersion: !!artifact.version_id });
        im.alt = String(a.filename || t("step.fig.altFallback"));
        im.loading = "lazy";
        fig.appendChild(im);
        if (a.filename) fig.appendChild(el("figcaption", "s-fig-cap", String(a.filename)));
        fig.onclick = () => openArt(a);
        figs.appendChild(fig);
      });
      box.appendChild(figs);
    }
    return box;
  }
  if (k === "ask_user") {
    const card = el("div", "osd-ask-card");
    const question = String(inp.question || out.question || step.title || "");
    const reason = String(inp.reason || out.reason || "").trim();
    const rawOpts =
      Array.isArray(out.options) && out.options.length
        ? out.options
        : Array.isArray(inp.options)
          ? inp.options
          : [];
    const options = rawOpts.map((item) => String(item).trim()).filter(Boolean);
    const allowMultiple = Boolean(out.allow_multiple ?? inp.allow_multiple);
    const hasExplicitRec = options.some((opt) =>
      /^\((?:recommended|推荐)\)|（推荐）|\(推荐\)/i.test(opt),
    );
    card.appendChild(el("div", "osd-ask-q", question));
    if (reason) card.appendChild(el("div", "osd-ask-reason", reason));

    const statusLine = el("div", "osd-ask-status");
    const controls: Array<HTMLButtonElement | HTMLInputElement> = [];
    let submitted = false;

    const dispatchChoice = (replyText: string, selectedBtn?: HTMLButtonElement) => {
      const cleaned = replyText.trim();
      if (submitted || !cleaned) return;
      submitted = true;
      controls.forEach((ctrl) => {
        ctrl.disabled = true;
      });
      if (selectedBtn) selectedBtn.dataset.selected = "true";
      statusLine.textContent = `已选择：${cleaned}`;
      const sender = (globalThis as { send?: (text: string) => unknown }).send;
      if (typeof sender === "function") {
        void sender(cleaned);
        return;
      }
      const composer = document.getElementById("composer") as HTMLTextAreaElement | null;
      if (composer) {
        composer.value = cleaned;
        composer.focus();
      }
    };

    if (options.length) {
      const list = el("div", "osd-ask-opts");
      if (allowMultiple) {
        const checkboxes: Array<{ input: HTMLInputElement; value: string }> = [];
        options.forEach((opt, idx) => {
          const row = el("label", "osd-ask-check");
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.value = opt;
          controls.push(cb);
          checkboxes.push({ input: cb, value: opt });
          row.appendChild(cb);
          row.appendChild(el("span", null, opt));
          const isRec =
            /^\((?:recommended|推荐)\)|（推荐）|\(推荐\)/i.test(opt) ||
            (!hasExplicitRec && idx === 0);
          if (isRec) {
            const badge = el("span", "osd-badge", "推荐");
            badge.dataset.tone = "verified";
            row.appendChild(badge);
          }
          list.appendChild(row);
        });
        card.appendChild(list);
        const submitBtn = el("button", "osd-primary osd-ask-submit", "提交选择") as HTMLButtonElement;
        submitBtn.type = "button";
        controls.push(submitBtn);
        submitBtn.onclick = () => {
          const picked = checkboxes.filter((entry) => entry.input.checked).map((entry) => entry.value);
          if (picked.length) dispatchChoice(picked.join("；"), submitBtn);
        };
        card.appendChild(submitBtn);
      } else {
        options.forEach((opt, idx) => {
          const btn = el("button", "osd-ask-opt") as HTMLButtonElement;
          btn.type = "button";
          btn.appendChild(el("span", null, opt));
          const isRec =
            /^\((?:recommended|推荐)\)|（推荐）|\(推荐\)/i.test(opt) ||
            (!hasExplicitRec && idx === 0);
          if (isRec) {
            const badge = el("span", "osd-badge", "推荐");
            badge.dataset.tone = "verified";
            btn.appendChild(badge);
          }
          controls.push(btn);
          btn.onclick = () => dispatchChoice(opt, btn);
          list.appendChild(btn);
        });
        card.appendChild(list);
      }
    }

    const otherRow = el("div", "osd-ask-other-row");
    const otherInput = document.createElement("input");
    otherInput.type = "text";
    otherInput.className = "osd-ask-other";
    otherInput.placeholder = "或输入自定义答复…";
    const otherBtn = el("button", "outline-btn small", "发送") as HTMLButtonElement;
    otherBtn.type = "button";
    controls.push(otherInput, otherBtn);
    otherBtn.onclick = () => {
      if (otherInput.value.trim()) dispatchChoice(otherInput.value, otherBtn);
    };
    otherRow.appendChild(otherInput);
    otherRow.appendChild(otherBtn);
    card.appendChild(otherRow);
    card.appendChild(statusLine);
    box.appendChild(card);
    return box;
  }
  if (k === "specialist") {
    const active = String(out.active_specialist ?? inp.name ?? "default");
    box.appendChild(el("div", "s-q", `Specialist: ${active}`));
    const reason = String(out.reason || inp.reason || "").trim();
    if (reason) box.appendChild(el("div", "osd-muted", reason));
    return box;
  }
  if (k === "delegate" || k === "mcp") {
    if (inp.request) box.appendChild(clipPre(inp.request, "s-cmd"));
    if (out.result != null) {
      box.appendChild(
        clipPre(typeof out.result === "string" ? out.result : JSON.stringify(out.result, null, 2)),
      );
    }
    return box;
  }
  const dump = out && Object.keys(out).length ? out : inp;
  box.appendChild(clipPre(JSON.stringify(dump, null, 2)));
  return box;
}

function paintStepBody(handle: StepHandle): void {
  handle.body.replaceChildren();
  handle.body.appendChild(stepBody(handle.step));
  handle.bodyStale = false;
}

export function applyStepState(handle: StepHandle, paint: StepPaint = {}): void {
  const { card, meta, ic, step } = handle;
  const status = step.status || "running";
  card.classList.toggle("running", status === "running");
  card.classList.toggle("err", status === "error");
  card.classList.toggle("warn", status === "warning");
  if (status === "running") {
    ic.innerHTML = icon("loader", 14, "spin");
    meta.textContent = step.kind === "review" ? sendCopy("reviewing") : "";
  } else {
    ic.innerHTML = icon(
      status === "error" ? "x" : status === "warning" ? "alert-triangle" : stepIcon(step.kind),
      14,
    );
    meta.textContent =
      (step.summary != null ? String(step.summary) : "") ||
      (step.output && rec(step.output).error ? t("step.status.failed") : "");
  }
  if ((step.kind === "plan" && status !== "running") || step.kind === "ask_user") {
    card.classList.add("open");
  }
  if (step.kind === "review") {
    const output = rec(step.output);
    const hasIssues = output.verdict === "issues";
    card.classList.toggle("review-pass", status === "done" && output.verdict === "pass");
    card.classList.toggle("review-issues", status === "done" && hasIssues);
    card.classList.toggle("open", !!hasIssues);
  }
  // A reopened session's history and every live update used to build the
  // full body -- code highlighting, output, search results -- for cards
  // nobody had expanded.
  if (paint.keepBody) {
    /* live stdout delta appended into the existing pre; keep body DOM */
  } else if (!paint.lazyBody || card.classList.contains("open")) paintStepBody(handle);
  else handle.bodyStale = true;
}

/**
 * The window contract (`buildStepCard`, read by the browser gates) builds the
 * body at once; the history and live paths below pass `lazyBody`.
 */
export function buildStepCard(step: Step, paint: StepPaint = {}): StepHandle {
  const card = el("div", "step step-" + (step.kind || "code"));
  const dlg = rec(rec(step.input).delegation);
  const hasDlg = step.input && rec(step.input).delegation && typeof rec(step.input).delegation === "object";
  if (hasDlg && Object.keys(dlg).length) {
    card.classList.add("step-child");
    card.style.setProperty(
      "--step-child-indent",
      Math.min(Number(dlg.depth) || 1, 4) * 12 + "px",
    );
  }
  const h = el("div", "s-head");
  const ic = el("span", "s-ic");
  h.appendChild(ic);
  if (hasDlg && Object.keys(dlg).length) {
    h.appendChild(
      el(
        "span",
        "s-child-tag",
        publicText(dlg.child_name || shortRuntime(dlg.delegation_child_id), 60),
      ),
    );
  }
  h.appendChild(el("span", "s-lbl", String(step.title || step.kind || t("step.card.defaultTitle"))));
  const meta = el("span", "s-meta", "");
  h.appendChild(meta);
  const chev = el("span", "s-chev");
  chev.innerHTML = icon("chevron-down", 13);
  h.appendChild(chev);
  const body = el("div", "s-body");
  card.appendChild(h);
  card.appendChild(body);
  const handle: StepHandle = { card, body, meta, ic, step };
  if (step.step_id) card.dataset.stepId = String(step.step_id);
  h.onclick = () => {
    const open = card.classList.toggle("open");
    if (open && handle.bodyStale) paintStepBody(handle);
  };
  applyStepState(handle, paint);
  return handle;
}

const LAZY_BODY: StepPaint = { lazyBody: true };

function stepRegistry(): Record<string, StepHandle> {
  let els = stepEls.value as Record<string, StepHandle> | null;
  if (!els) {
    els = Object.create(null) as Record<string, StepHandle>;
    stepEls.value = els;
  }
  return els;
}

export function addLiveStep(m: Record<string, unknown>): void {
  const existing = stepRegistry()[String(m.step_id || "")];
  if (existing && existing.card && existing.card.isConnected) {
    existing.step.kind = (m.kind as string) || existing.step.kind;
    existing.step.title = (m.title as string) || existing.step.title;
    if (m.input != null) existing.step.input = rec(m.input);
    if (m.status) existing.step.status = String(m.status);
    if (m.output != null) existing.step.output = rec(m.output);
    if (m.summary != null) existing.step.summary = String(m.summary);
    applyStepState(existing, LAZY_BODY);
    if (m.kind === "review" && m.status !== "running") hint("");
    down();
    return;
  }
  const st = ensure() as (LiveStream & { toolCard?: HTMLElement & { _demoted?: boolean } }) | null;
  if (!st) return;
  sealText(st);
  const handle = buildStepCard(
    {
      step_id: m.step_id != null ? String(m.step_id) : undefined,
      kind: m.kind != null ? String(m.kind) : undefined,
      title: m.title != null ? String(m.title) : undefined,
      input: rec(m.input),
      output: m.output != null ? rec(m.output) : undefined,
      status: m.status != null ? String(m.status) : "running",
      summary: m.summary != null ? String(m.summary) : undefined,
    },
    LAZY_BODY,
  );
  if (m.step_id) stepRegistry()[String(m.step_id)] = handle;
  st.wrap.appendChild(handle.card);
  if (st.toolCard && !st.toolCard._demoted) {
    st.toolCard.classList.add("has-steps");
    st.toolCard._demoted = true;
    const lbl = st.toolCard.querySelector(".lbl");
    if (lbl) lbl.textContent = t("step.label.code");
  }
  st.md = el("div", "md");
  st.wrap.appendChild(st.md);
  st.text = "";
  liveStream.value = st;
  if (m.kind === "review" && handle.step.status === "running") hint(sendCopy("reviewing"), false, true);
  down();
}

function stepStdoutText(step: Step): string | null {
  if (step.kind !== "code" && step.kind !== "bash") return null;
  const out = rec(step.output);
  if (out.error) return null;
  const stdout = step.kind === "code" ? String(out.stdout || out.result || "") : String(out.stdout || "");
  return (stdout + (out.stderr ? "\n" + String(out.stderr) : "")).trim();
}

function appendTextNode(pre: HTMLElement, text: string): void {
  if (typeof document !== "undefined" && typeof document.createTextNode === "function") {
    pre.appendChild(document.createTextNode(text));
  } else {
    pre.textContent = (pre.textContent || "") + text;
  }
}

export function updateLiveStep(m: Record<string, unknown>): void {
  const h = stepRegistry()[String(m.step_id || "")];
  if (!h) return;
  const nextOutput = m.output != null ? rec(m.output) : null;
  let appended = false;
  if (
    nextOutput &&
    (h.step.kind === "code" || h.step.kind === "bash") &&
    h.card.classList.contains("open") &&
    !h.bodyStale &&
    !rec(h.step.output).error &&
    !nextOutput.error
  ) {
    const before = stepStdoutText(h.step) ?? "";
    const after = stepStdoutText({ ...h.step, output: nextOutput }) ?? "";
    if (
      before.length > 0 &&
      after.length > before.length &&
      after.startsWith(before) &&
      before.length < 14000 &&
      !looksBinary(after)
    ) {
      const delta = after.slice(before.length, 14000);
      const pre = h.body.querySelector?.(".oc-out") as HTMLElement | null;
      if (pre && delta && (pre.textContent || "").length === before.length) {
        appendTextNode(pre, delta);
        appended = true;
      }
    }
  }
  h.step.status = m.status != null ? String(m.status) : h.step.status;
  if (nextOutput) h.step.output = nextOutput;
  if (m.summary != null) h.step.summary = String(m.summary);
  applyStepState(h, appended ? { lazyBody: true, keepBody: true } : LAZY_BODY);
  if (h.step.kind === "review" && m.status !== "running") hint("");
  down();
}

export function renderStoredStep(s: Step, target?: ParentNode | null): HTMLElement {
  const handle = buildStepCard(s, LAZY_BODY);
  if (s.step_id) stepRegistry()[String(s.step_id)] = handle;
  handle.card.dataset.ts = String(s.created_at || 0);
  (target || (typeof document !== "undefined" ? document.getElementById("messages") : null))?.appendChild(
    handle.card,
  );
  return handle.card;
}
