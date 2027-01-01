"""openscidesk/review/packet.py - Compact grounded packet builder for Stage 2 review.

Builds a bounded <packet> (24,000 chars default for automatic reviews, 40,000 chars
for user-clicked reviews) indexing exact valid turn_item_id, run_id,
artifact_version_id, and source snippets, with prompt-injection neutralization and
exact anchor-text alignment for anti-hallucination validation.
"""
from __future__ import annotations

from collections.abc import Sequence
import hashlib
import re
from typing import Literal
import msgspec
from msgspec import Struct

from openscidesk.review.gates import GateFail

AUTO_PACKET_CHARS = 24_000
CLICKED_PACKET_CHARS = 40_000
MAX_PACKET_CHARS = CLICKED_PACKET_CHARS
REQUEST_CHAR_LIMIT = 2_000
ANSWER_CHAR_LIMIT = 12_000
MAX_RUNS = 8
RUN_CODE_CHAR_LIMIT = 4_000
RUN_OUTPUT_CHAR_LIMIT = 2_000
MAX_TABLES = 6
TABLE_CHAR_LIMIT = 1_500
MAX_FIGURES = 6
FIGURE_CHAR_LIMIT = 500
MAX_SOURCES = 8
SOURCE_CHAR_LIMIT = 800
CUT_SUFFIX = " [cut]"

# Content lines that mimic block headers or control prefixes get prefixed with "| ".
_SPOOF_LINE_RE = re.compile(r"^[ \t]*(?:\[[A-Z]\d+(?:_\w+)?\b|SUBJECT:|GATES\b)", re.I)
_PACKET_TAG_RE = re.compile(r"(?i)<(?=/?packet\b)")


class Anchor(Struct, frozen=True):
    """Exact text the model saw for one indexed anchor.

    kind='item'     -> id is turn_item_id (int | str)
    kind='run'      -> id is run_id (str)
    kind='artifact' -> id is artifact_version_id (str), key is artifact_id (str)
    kind='source'   -> id is canonical citation/source key (str), key is same key
    """

    kind: Literal["item", "run", "artifact", "source"]
    id: str | int
    text: str
    key: str = ""


class Packet(Struct, frozen=True):
    """Grounded anchor index and Stage 1 gate summaries for Stage 2 validation."""

    subject: str
    anchors: dict[str, Anchor]
    settled: frozenset[str] = frozenset()
    failed: frozenset[str] = frozenset()


class ItemBlock(Struct, frozen=True):
    item_id: int | str
    role: Literal["request", "answer", "note"]
    text: str
    alias: str | None = None


class RunBlock(Struct, frozen=True):
    run_id: str
    status: str
    lang: str
    code: str
    output: str = ""
    alias: str | None = None


class TableBlock(Struct, frozen=True):
    artifact_version_id: str
    artifact_id: str
    path: str
    rows: int
    cols: int
    snippet: str
    alias: str | None = None


class FigureBlock(Struct, frozen=True):
    artifact_version_id: str
    artifact_id: str
    path: str
    metadata_text: str
    alias: str | None = None


class SourceBlock(Struct, frozen=True):
    key: str
    snippet: str
    alias: str | None = None


class BuiltPacket(Struct, frozen=True):
    """Rendered Stage 2 packet string together with its exact validation index."""

    text: str
    packet: Packet
    subject_sha256: str
    truncated_anchors: tuple[str, ...] = ()

    @property
    def valid_turn_item_ids(self) -> frozenset[int | str]:
        return frozenset(a.id for a in self.packet.anchors.values() if a.kind == "item")

    @property
    def valid_run_ids(self) -> frozenset[str]:
        return frozenset(str(a.id) for a in self.packet.anchors.values() if a.kind == "run")

    @property
    def valid_artifact_version_ids(self) -> frozenset[str]:
        return frozenset(str(a.id) for a in self.packet.anchors.values() if a.kind == "artifact")


def compute_subject_sha256(
    subject_text: str,
    run_ids: Sequence[str] = (),
    artifact_version_ids: Sequence[str] = (),
) -> str:
    """Canonical SHA-256 over subject text + cited run IDs + cited artifact version IDs."""
    payload = msgspec.json.encode(
        [subject_text, sorted(set(run_ids)), sorted(set(artifact_version_ids))]
    )
    return hashlib.sha256(payload).hexdigest()


def _head(s: str) -> str:
    """Sanitize header metadata fields so newlines or brackets cannot forge blocks."""
    return " ".join(s.replace("[", "(").replace("]", ")").split())[:120]


def sanitize_content(text: str) -> str:
    """Neutralize <packet>/</packet> tags anywhere and prefix header-spoofing lines with '| '."""
    if not text:
        return ""
    text = _PACKET_TAG_RE.sub("\u2039", text)
    lines = text.split("\n")
    out = [("| " + ln) if _SPOOF_LINE_RE.match(ln) else ln for ln in lines]
    return "\n".join(out)


def _truncate(text: str, limit: int, tail_heavy: bool = False) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    if limit <= len(CUT_SUFFIX):
        return CUT_SUFFIX.strip()[:limit], True
    keep = max(0, limit - len(CUT_SUFFIX) - 1)
    if limit < 400:
        return text[:keep].rstrip() + CUT_SUFFIX, True
    tail = keep * 2 // 3 if tail_heavy else keep // 3
    # Join with a space (never a newline) so a truncated tail cannot start a forged header line.
    return text[: keep - tail].rstrip() + CUT_SUFFIX + " " + text[-tail:].lstrip(), True


def _format_gates_line(settled: Sequence[str], failed: Sequence[GateFail]) -> str:
    settled_parts = [f'"{q}"' for q in settled]
    failed_parts = [f'"{f.quote}"' for f in failed]
    left = ", ".join(settled_parts) if settled_parts else "none"
    right = ", ".join(failed_parts) if failed_parts else "none"
    return f"GATES settled: {left} | failed: {right}"


def build_packet(
    *,
    subject: ItemBlock,
    request: ItemBlock | None = None,
    runs: Sequence[RunBlock] = (),
    tables: Sequence[TableBlock] = (),
    figures: Sequence[FigureBlock] = (),
    sources: Sequence[SourceBlock] = (),
    settled: Sequence[str] = (),
    gate_failures: Sequence[GateFail] = (),
    max_chars: int | None = None,
    user_clicked: bool = False,
) -> BuiltPacket:
    """Build a grounded, size-bounded review packet and its exact anchor index."""
    budget = max_chars if max_chars is not None else (CLICKED_PACKET_CHARS if user_clicked else AUTO_PACKET_CHARS)
    if budget < 512:
        raise ValueError("max_chars must be at least 512")

    # Assign deterministic short aliases matching O16 §3.5.
    req_alias = (request.alias or f"I{request.item_id}") if request is not None else None
    subj_alias = subject.alias or f"I{subject.item_id}"
    if req_alias == subj_alias:
        req_alias = f"{req_alias}_req"

    used_aliases: set[str] = {subj_alias}
    if req_alias is not None:
        used_aliases.add(req_alias)

    def _next_alias(preferred: str | None, prefix: str, counter: int) -> str:
        cand = preferred or f"{prefix}{counter}"
        if cand in used_aliases:
            suffix = 1
            while f"{cand}_{suffix}" in used_aliases:
                suffix += 1
            cand = f"{cand}_{suffix}"
        used_aliases.add(cand)
        return cand

    # Build candidate sections in display order: request, subject, runs, tables, figures, sources.
    # Callers supply runs, tables, figures, and sources in priority order (subject turn first, then newest).
    # Priority 0 = subject (mandatory), 1 = request, 2 = runs, 3 = tables, 4 = figures, 5 = sources.
    prepared: list[tuple[int, int, str, str, str, Literal["item", "run", "artifact", "source"], str | int, str, bool]] = []

    if request is not None:
        req_body, req_cut = _truncate(sanitize_content(request.text), REQUEST_CHAR_LIMIT)
        prepared.append((1, 0, req_alias, f"[{_head(req_alias)} {request.role}]", req_body, "item", request.item_id, "", req_cut))

    subj_body, subj_cut = _truncate(sanitize_content(subject.text), ANSWER_CHAR_LIMIT)
    prepared.append((0, 0, subj_alias, f"[{_head(subj_alias)} {subject.role}]", subj_body, "item", subject.item_id, "", subj_cut))

    for idx, r in enumerate(runs[:MAX_RUNS], start=1):
        alias = _next_alias(r.alias, "R", idx)
        code_part, code_cut = _truncate(sanitize_content(r.code), RUN_CODE_CHAR_LIMIT)
        # Keep 2/3 tail of run output so final summary statistics do not vanish.
        out_part, out_cut = _truncate(sanitize_content(r.output), RUN_OUTPUT_CHAR_LIMIT, tail_heavy=True)
        body = f"{code_part}\n---\n{out_part}" if out_part else code_part
        header = f"[{_head(alias)} run, {_head(r.status)}, {_head(r.lang)}]"
        prepared.append((2, idx, alias, header, body, "run", r.run_id, "", code_cut or out_cut))

    art_counter = 0
    for idx, t in enumerate(tables[:MAX_TABLES], start=1):
        art_counter += 1
        alias = _next_alias(t.alias, "A", art_counter)
        body, cut = _truncate(sanitize_content(t.snippet), TABLE_CHAR_LIMIT)
        header = f"[{_head(alias)} table, {_head(t.path)}, {t.rows} rows x {t.cols}]"
        prepared.append((3, idx, alias, header, body, "artifact", t.artifact_version_id, t.artifact_id, cut))

    for idx, fig in enumerate(figures[:MAX_FIGURES], start=1):
        art_counter += 1
        alias = _next_alias(fig.alias, "A", art_counter)
        body, cut = _truncate(sanitize_content(fig.metadata_text), FIGURE_CHAR_LIMIT)
        header = f"[{_head(alias)} figure, {_head(fig.path)}]"
        prepared.append((4, idx, alias, header, body, "artifact", fig.artifact_version_id, fig.artifact_id, cut))

    for idx, src in enumerate(sources[:MAX_SOURCES], start=1):
        alias = _next_alias(src.alias, "S", idx)
        body, cut = _truncate(sanitize_content(src.snippet), SOURCE_CHAR_LIMIT)
        header = f"[{_head(alias)} source, {_head(src.key)}]"
        prepared.append((5, idx, alias, header, body, "source", src.key, src.key, cut))

    all_settled = tuple(dict.fromkeys(settled))
    all_failed = tuple(dict.fromkeys(f.quote for f in gate_failures))
    shown_settled = list(all_settled)
    shown_failed = list(gate_failures)
    gates_cap = min(2_000, budget // 4)
    gates_line = _format_gates_line(shown_settled, shown_failed)
    # Drop whole quotes rather than slicing one in half or overflowing at small max_chars (e.g. 512).
    while len(gates_line) > gates_cap and (shown_settled or shown_failed):
        if shown_settled:
            shown_settled.pop()
        else:
            shown_failed.pop()
        gates_line = _format_gates_line(shown_settled, shown_failed)
    if len(gates_line) > gates_cap:
        gates_line, _ = _truncate(gates_line, gates_cap)

    prefix_lines = ["<packet>", f"SUBJECT: {_head(subj_alias)}", gates_line]
    suffix_line = "</packet>"
    overhead = sum(len(x) + 1 for x in prefix_lines) + len(suffix_line)

    # Fit blocks within budget; subject is reserved first, and caller-provided priority order
    # within each evidence section is strictly preserved (never skipping an earlier item for a later one).
    remaining = max(0, budget - overhead)
    selected: dict[str, tuple[str, str, Literal["item", "run", "artifact", "source"], str | int, str, bool]] = {}
    exhausted_prios: set[int] = set()

    for prio, _seq, alias, header, body, kind, raw_id, key, was_cut in sorted(prepared, key=lambda x: (x[0], x[1])):
        if prio in exhausted_prios:
            continue
        block_overhead = len(header) + 2  # space + trailing newline
        if remaining <= block_overhead + len(CUT_SUFFIX) + 8:
            if alias == subj_alias:
                avail = max(0, remaining - block_overhead)
                trimmed, _ = _truncate(body, avail) if avail > 0 else ("", True)
                selected[alias] = (header, trimmed, kind, raw_id, key, True)
                used = len(header) + (1 + len(trimmed) if trimmed else 0) + 1
                remaining = max(0, remaining - used)
            elif prio >= 2:
                exhausted_prios.add(prio)
            continue
        full_len = len(header) + (1 + len(body) if body else 0) + 1
        if full_len <= remaining:
            selected[alias] = (header, body, kind, raw_id, key, was_cut)
            remaining -= full_len
        else:
            avail = remaining - block_overhead
            trimmed, _ = _truncate(body, avail)
            selected[alias] = (header, trimmed, kind, raw_id, key, True)
            remaining = max(0, remaining - (len(header) + 1 + len(trimmed) + 1))

    # Re-emit selected blocks in canonical display order; include header in Anchor.text so headers are quotable.
    lines = list(prefix_lines)
    anchors: dict[str, Anchor] = {}
    truncated: list[str] = []
    for _prio, _seq, alias, _h, _b, _k, _id, _key, _cut in prepared:
        if alias not in selected:
            continue
        header, body, kind, raw_id, key, was_cut = selected[alias]
        full_line = f"{header} {body}" if body else header
        lines.append(full_line)
        anchors[alias] = Anchor(kind=kind, id=raw_id, text=full_line, key=key)
        if was_cut:
            truncated.append(alias)
    lines.append(suffix_line)

    rendered_text = "\n".join(lines)
    assert len(rendered_text) <= budget, f"packet exceeded max_chars: {len(rendered_text)} > {budget}"

    run_ids_used = [str(a.id) for a in anchors.values() if a.kind == "run"]
    av_ids_used = [str(a.id) for a in anchors.values() if a.kind == "artifact"]
    digest = compute_subject_sha256(subject.text, run_ids_used, av_ids_used)
    pkt = Packet(
        subject=subj_alias,
        anchors=anchors,
        settled=frozenset(all_settled),
        failed=frozenset(all_failed),
    )
    return BuiltPacket(
        text=rendered_text,
        packet=pkt,
        subject_sha256=digest,
        truncated_anchors=tuple(truncated),
    )
