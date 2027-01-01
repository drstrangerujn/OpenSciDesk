"""Self-contained offline single-file HTML report renderer with strict CSP."""

from __future__ import annotations

import base64
import hashlib
import html
import re
from datetime import datetime, timezone

from openscidesk.export.repro import ArtifactRec, ExportData

FIG_CAP = 2 * 1024 * 1024
REPORT_CAP = 25 * 1024 * 1024
TABLE_ROW_CAP = 200
TABLE_COL_CAP = 30
OUTPUT_CHAR_CAP = 20_000

_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ue000-\uf8ff]")
_BIDI = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f]")
_IMG_MAGIC = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/webp": b"RIFF",
    "image/svg+xml": b"",
}
# Strictly linear inline token scanner: forbids nested '['/newline inside [...] to avoid O(n^2) on repeated "![" .
_INLINE_TOKEN_RE = re.compile(
    r"`([^`\n]+)`|(!?)\[([^\[\]\n]*)\]\(([^()\s]+(?:\([^()\s]*\)[^()\s]*)*)\)"
)
_IMG_LINK_RE = re.compile(r"!\[[^\[\]\n]*\]\(([^()\s]+)\)")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
# Prevent intraword multiplication like `2*3*4` or `3.2*10^-5` from being turned into italics.
_ITALIC_RE = re.compile(r"(?<![A-Za-z0-9*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![A-Za-z0-9*])")
_UL_ITEM_RE = re.compile(r"^[ \t]*[-*+][ \t]+")
_OL_ITEM_RE = re.compile(r"^[ \t]*\d+[.)][ \t]+")
_TABLE_SEP_RE = re.compile(r"[\s|:-]+")

CSS = (
    ":root{color-scheme:light;font-family:system-ui,-apple-system,sans-serif;line-height:1.55;color:#1b2430;background:#fff}"
    "body{max-width:920px;margin:2rem auto;padding:0 1.25rem}"
    "header{border-bottom:2px solid #d5dde5;padding-bottom:1rem;margin-bottom:1.5rem}"
    "h1{margin:0 0 .35rem;font-size:1.75rem}"
    ".meta{margin:0;color:#4f5d6b;font-size:.92rem}"
    ".badge{display:inline-block;padding:.15rem .55rem;border-radius:999px;font-size:.82rem;font-weight:600;background:#eef2f6;color:#24303e}"
    ".badge-needs_attention{background:#fef2f2;color:#991b1b}"
    ".badge-checks_passed{background:#ecfdf5;color:#065f46}"
    "pre{background:#f5f7fa;border:1px solid #d9e1e8;border-radius:6px;padding:.75rem;overflow-x:auto;font-size:.86rem}"
    "code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;background:#f1f5f9;padding:.1rem .3rem;border-radius:4px}"
    "pre code{background:none;padding:0}"
    "table{border-collapse:collapse;width:100%;margin:1rem 0;font-size:.9rem}"
    "th,td{border:1px solid #d5dde5;padding:.4rem .6rem;text-align:left;vertical-align:top}"
    "th{background:#f1f5f9}"
    "figure{margin:1.25rem 0;padding:.75rem;border:1px solid #e2e8f0;border-radius:6px;text-align:center}"
    "figure img{max-width:100%;height:auto}"
    "figcaption{margin-top:.5rem;font-size:.85rem;color:#4f5d6b}"
    ".id{font-family:ui-monospace,monospace;font-size:.8rem;color:#64748b}"
    ".note{background:#f8fafc;border-left:3px solid #94a3b8;padding:.4rem .75rem;color:#475569;font-size:.88rem}"
    "details{border:1px solid #d5dde5;border-radius:6px;padding:.5rem .85rem;margin:.6rem 0}"
    "summary{cursor:pointer;font-weight:600}"
    "blockquote{border-left:3px solid #cbd5e1;margin:1rem 0;padding:.25rem .85rem;color:#475569}"
)


def esc(s: object) -> str:
    """Escape text for HTML body and double-quoted attributes."""
    t = _CTRL.sub("", str(s))
    return html.escape(_BIDI.sub(lambda m: f"[U+{ord(m[0]):04X}]", t), quote=True)


def href(url: str) -> str | None:
    """Allow only http(s), mailto, and fragment anchors."""
    u = re.sub(r"[\x00-\x20]", "", html.unescape(url))
    if re.match(r"(?i)^(?:https?://|mailto:)[^\s]+$", u):
        return esc(u)
    if re.fullmatch(r"#[\w-]+", u):
        return "#" + esc(u[1:])
    return None


def _valid_image(mime: str, data: bytes) -> bool:
    if mime not in _IMG_MAGIC or not data or len(data) > FIG_CAP:
        return False
    if mime == "image/webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    if mime == "image/svg+xml":
        head = data[:256].lstrip(b"\xef\xbb\xbf \t\r\n")
        return head.startswith(b"<")
    return data.startswith(_IMG_MAGIC[mime])


def render_figure(ref: str, mime: str, data: bytes, caption: str, sha: str, no: int) -> str:
    cap = f'<figcaption><b>Figure {no}.</b> {esc(caption)} <span class="id">{esc(sha[:12])}</span></figcaption>'
    if not _valid_image(mime, data):
        return (
            f'<figure><p class="note">Not embedded ({len(data) / 1e6:.1f} MB, {esc(mime)}). '
            f'See the ZIP bundle: {esc(ref)}</p>{cap}</figure>'
        )
    b64 = base64.b64encode(data).decode("ascii")
    return f'<figure><img alt="{esc(caption or ref)}" src="data:{esc(mime)};base64,{b64}">{cap}</figure>'


def _render_inline(raw: str, art_map: dict[str, tuple[int, ArtifactRec]]) -> str:
    out: list[str] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(raw):
        if m.start() > pos:
            plain = esc(raw[pos : m.start()])
            plain = _BOLD_RE.sub(r"<strong>\1</strong>", plain)
            plain = _ITALIC_RE.sub(r"<em>\1</em>", plain)
            out.append(plain)
        if m.group(1) is not None:
            out.append(f"<code>{esc(m.group(1))}</code>")
        else:
            is_img, label, raw_url = m.group(2), m.group(3), m.group(4)
            if is_img:
                hit = art_map.get(raw_url)
                if hit is not None:
                    no, art = hit
                    out.append(render_figure(art.path, art.mime, art.data, label or art.title, art.sha256, no))
                else:
                    out.append(f'<p class="note">External or unexported image omitted: {esc(label or raw_url)}</p>')
            else:
                safe = href(raw_url)
                if safe is None:
                    out.append(esc(label))
                else:
                    out.append(f'<a href="{safe}">{esc(label)}</a>')
        pos = m.end()
    if pos < len(raw):
        plain = esc(raw[pos:])
        plain = _BOLD_RE.sub(r"<strong>\1</strong>", plain)
        plain = _ITALIC_RE.sub(r"<em>\1</em>", plain)
        out.append(plain)
    return "".join(out)


def _split_table_row(line: str) -> list[str]:
    """Split a Markdown table row on unescaped '|', preserving '\\|' inside cells."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells: list[str] = []
    cur: list[str] = []
    j = 0
    n = len(s)
    while j < n:
        if s[j] == "\\" and j + 1 < n and s[j + 1] == "|":
            cur.append("|")
            j += 2
        elif s[j] == "|":
            cells.append("".join(cur).strip())
            cur = []
            j += 1
        else:
            cur.append(s[j])
            j += 1
    cells.append("".join(cur).strip())
    return cells


def _render_table(lines: list[str], art_map: dict[str, tuple[int, ArtifactRec]]) -> str:
    header = _split_table_row(lines[0])
    body_rows = [_split_table_row(ln) for ln in lines[2:]]
    col_cut = len(header) > TABLE_COL_CAP
    row_cut = len(body_rows) > TABLE_ROW_CAP
    header = header[:TABLE_COL_CAP]
    body_rows = body_rows[:TABLE_ROW_CAP]
    out = ["<table><thead><tr>"]
    out.extend(f"<th>{_render_inline(c, art_map)}</th>" for c in header)
    out.append("</tr></thead><tbody>")
    for row in body_rows:
        out.append("<tr>")
        for c in row[:TABLE_COL_CAP]:
            out.append(f"<td>{_render_inline(c, art_map)}</td>")
        out.append("</tr>")
    out.append("</tbody></table>")
    if row_cut or col_cut:
        out.append(
            f'<p class="note">Table truncated to {TABLE_ROW_CAP} rows x {TABLE_COL_CAP} cols. See the ZIP bundle for the full table.</p>'
        )
    return "".join(out)


def _heading_level(stripped: str) -> int:
    if not stripped.startswith("#"):
        return 0
    lvl = len(stripped) - len(stripped.lstrip("#"))
    if 1 <= lvl <= 6 and (len(stripped) == lvl or stripped[lvl] == " "):
        return lvl
    return 0


def _is_table_start(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    cur = lines[idx].strip()
    nxt = lines[idx + 1].strip()
    return "|" in cur and "-" in nxt and _TABLE_SEP_RE.fullmatch(nxt) is not None


def _is_block_starter(lines: list[str], idx: int) -> bool:
    stripped = lines[idx].strip()
    if not stripped:
        return True
    if stripped.startswith(("```", ">")):
        return True
    if _heading_level(stripped) > 0:
        return True
    if _UL_ITEM_RE.match(lines[idx]) or _OL_ITEM_RE.match(lines[idx]):
        return True
    return _is_table_start(lines, idx)


def render_markdown(md: str, artifacts: tuple[ArtifactRec, ...] = ()) -> str:
    """Render a restricted Markdown subset; raw HTML is always escaped as text."""
    art_map = {a.path: (i + 1, a) for i, a in enumerate(artifacts)}
    lines = md.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            lang = stripped[3:].strip()
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1
            cls = f' class="language-{esc(lang)}"' if lang else ""
            out.append(f"<pre><code{cls}>{esc(chr(10).join(code_lines))}</code></pre>")
            continue
        lvl = _heading_level(stripped)
        if lvl > 0:
            out.append(f"<h{lvl}>{_render_inline(stripped[lvl:].strip(), art_map)}</h{lvl}>")
            i += 1
            continue
        if _is_table_start(lines, i):
            tbl: list[str] = [line, lines[i + 1]]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                tbl.append(lines[i])
                i += 1
            out.append(_render_table(tbl, art_map))
            continue
        if stripped.startswith(">"):
            quote_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote_lines.append(lines[i].strip()[1:].lstrip())
                i += 1
            out.append(f"<blockquote><p>{_render_inline(' '.join(quote_lines), art_map)}</p></blockquote>")
            continue
        if _UL_ITEM_RE.match(line):
            items: list[str] = []
            while i < len(lines) and _UL_ITEM_RE.match(lines[i]):
                items.append(_UL_ITEM_RE.sub("", lines[i], count=1))
                i += 1
            out.append("<ul>" + "".join(f"<li>{_render_inline(it, art_map)}</li>" for it in items) + "</ul>")
            continue
        if _OL_ITEM_RE.match(line):
            items = []
            while i < len(lines) and _OL_ITEM_RE.match(lines[i]):
                items.append(_OL_ITEM_RE.sub("", lines[i], count=1))
                i += 1
            out.append("<ol>" + "".join(f"<li>{_render_inline(it, art_map)}</li>" for it in items) + "</ol>")
            continue
        # Always consume the current line first so non-heading `#hashtag` / `#SBATCH` lines never hang.
        para: list[str] = [stripped]
        i += 1
        while i < len(lines) and not _is_block_starter(lines, i):
            para.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_render_inline(' '.join(para), art_map)}</p>")
    return "\n".join(out)


def _format_ts(ms: int | None) -> str:
    if ms is None:
        return "not checked"
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def render_report_html(data: ExportData, *, body_override: str | None = None) -> str:
    """Build a single-file offline HTML report enforcing a strict CSP meta header."""
    style_hash = base64.b64encode(hashlib.sha256(CSS.encode("utf-8")).digest()).decode("ascii")
    csp = f"default-src 'none'; img-src data:; style-src 'sha256-{style_hash}'; base-uri 'none'; form-action 'none'"

    body_md = data.body_markdown if body_override is None else body_override
    article_parts = [render_markdown(body_md, data.artifacts)]
    rendered_paths = set(_IMG_LINK_RE.findall(body_md))
    for no, art in enumerate(data.artifacts, start=1):
        if art.kind == "figure" and art.path not in rendered_paths:
            article_parts.append(render_figure(art.path, art.mime, art.data, art.title, art.sha256, no))

    checks_parts = [
        f'<p><span class="badge badge-{esc(data.badge)}">{esc(data.badge)}</span> {esc(data.badge_note)}</p>',
        f'<p class="meta">Last check: {esc(_format_ts(data.checked_at))}</p>',
    ]
    open_findings = [f for f in data.findings if f.status == "open"]
    if open_findings:
        checks_parts.append("<h3>Open findings</h3><ul>")
        for f in open_findings:
            checks_parts.append(
                f'<li><b>{esc(f.rule)}</b> ({esc(f.severity)}, {esc(f.source)}): '
                f'{esc(f.problem)} <blockquote>{esc(f.quote)}</blockquote></li>'
            )
        checks_parts.append("</ul>")
    if data.citations:
        checks_parts.append("<h3>Checked citations</h3><ul>")
        for c in data.citations:
            checks_parts.append(
                f'<li><code>{esc(c.key)}</code>: {esc(c.lookup)} (notice: {esc(c.notice)})</li>'
            )
        checks_parts.append("</ul>")

    repro_parts: list[str] = []
    seen_envs: dict[str, str] = {}
    for r in sorted(data.runs, key=lambda x: x.ledger_no):
        out_text = r.output
        cut_note = ""
        if len(out_text) > OUTPUT_CHAR_CAP:
            out_text = out_text[:OUTPUT_CHAR_CAP]
            cut_note = '<p class="note">Output truncated at 20,000 characters. See the ZIP bundle.</p>'
        if r.env_sha256 and r.env_lock:
            seen_envs[r.env_sha256] = r.env_lock
        redacted_tag = " [REDACTED]" if r.redacted_at else ""
        repro_parts.append(
            f'<details id="run-{r.ledger_no}">'
            f'<summary>[{r.ledger_no}] {esc(r.title)} ({esc(r.lang)}, {esc(r.status)}){esc(redacted_tag)}</summary>'
            f'<p class="id">run={esc(r.id)} code={esc(r.code_sha256[:12])} '
            f'env={esc((r.env_sha256 or "none")[:12])} result={esc((r.result_digest or "none")[:12])}</p>'
            f'<pre><code>{esc(r.code)}</code></pre>'
            + (f'<pre><code>{esc(out_text)}</code></pre>{cut_note}' if out_text else "")
            + "</details>"
        )
    for env_hash, env_lock in sorted(seen_envs.items()):
        repro_parts.append(
            f'<details><summary>Environment lock {esc(env_hash[:12])}</summary>'
            f'<pre><code>{esc(env_lock)}</code></pre></details>'
        )

    doc = (
        "<!doctype html>"
        '<html lang="en"><head>'
        '<meta charset="utf-8">'
        f'<meta http-equiv="Content-Security-Policy" content="{esc(csp)}">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="referrer" content="no-referrer">'
        f"<title>{esc(data.title)}</title>"
        f"<style>{CSS}</style>"
        "</head><body>"
        "<header>"
        f"<h1>{esc(data.title)}</h1>"
        f'<p class="meta">Project: {esc(data.project_name)} &middot; OpenSciDesk {esc(data.app_version)} '
        f'&middot; <span class="badge badge-{esc(data.badge)}">{esc(data.badge)}</span></p>'
        "</header>"
        f"<article>{''.join(article_parts)}</article>"
        f'<section id="checks"><h2>Checks</h2>{"".join(checks_parts)}</section>'
        f'<section id="repro"><h2>Reproducibility ledger</h2>{"".join(repro_parts)}</section>'
        "</body></html>\n"
    )
    if len(doc.encode("utf-8")) > REPORT_CAP:
        raise ValueError("report_too_large")
    return doc
