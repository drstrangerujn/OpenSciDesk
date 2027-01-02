"""One-click reproducible export directly from the v1.0 SQLite ledger."""

from __future__ import annotations

import ast
import base64
import builtins
import functools
import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol


class _DbConnection(Protocol):
    def execute(self, sql: str, params: Sequence[Any] = ..., /) -> Any: ...


def _query_dicts(conn: Any, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    cur = conn.execute(sql, tuple(params))
    cols = [col[0] for col in (cur.description or ())]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _query_one(conn: Any, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
    rows = _query_dicts(conn, sql, params)
    return rows[0] if rows else None


_BUILTIN_NAMES = frozenset(dir(builtins))
_MUTATING_METHODS = frozenset(
    {
        "append",
        "extend",
        "insert",
        "pop",
        "remove",
        "clear",
        "reverse",
        "sort",
        "update",
        "setdefault",
        "add",
        "discard",
        "difference_update",
        "intersection_update",
        "symmetric_difference_update",
    }
)
_LINK_RE = re.compile(r"\]\((?:osd:)?([^()\s]+)\)")
_DOI_RE = re.compile(
    r"(?<![A-Za-z0-9.])10\.[0-9]{4,9}/(?:\(SICI\)\S{1,300}|[^\s\"<>|`\u200b\u3001\u3002\uff0c\uff1b\uff09\u300b\u3011]{1,300})",
    re.I,
)
_PMID_RE = re.compile(r"\bPMIDs?:?[ \t]{0,4}([0-9]{1,8}(?:[ \t]*[,;][ \t]*[0-9]{1,8}){0,20})\b", re.I)
_CITE_END = ".,;:'\"*`"
_CITE_PAIR = {")": "(", "]": "[", "}": "{", ">": "<"}


def _extract_cited_keys(text: str) -> list[str]:
    """Self-contained linear DOI/PMID extractor (layer-safe, no review import)."""
    if not text:
        return []
    keys: list[str] = []
    for m in _DOI_RE.finditer(text):
        s = m.group(0).split("](", 1)[0]
        s = s.rstrip(_CITE_END)
        while s and s[-1] in _CITE_PAIR and s.count(s[-1]) > s.count(_CITE_PAIR[s[-1]]):
            s = s[:-1].rstrip(_CITE_END)
        s = re.sub(r"(?i)(?:v\d+)?\.full(?:\.pdf)?\Z", "", s)
        if s:
            keys.append("doi:" + s.lower())
    for m in _PMID_RE.finditer(text):
        for part in re.split(r"[,;]", m.group(1)):
            digits = part.strip().lstrip("0")
            if digits:
                keys.append("pmid:" + digits)
    return list(dict.fromkeys(keys))


@dataclass(frozen=True)
class ReportedVal:
    name: str
    raw: str
    value: float | None = None
    unit: str | None = None
    n: int | None = None


@dataclass(frozen=True)
class ArtifactRec:
    id: str
    version_id: str
    path: str
    kind: str
    title: str
    mime: str
    sha256: str
    size: int
    data: bytes
    run_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunRec:
    id: str
    project_id: str
    ledger_no: int
    title: str
    lang: str
    target: str
    status: str
    kernel_id: str | None
    kernel_epoch: int
    code_sha256: str
    env_sha256: str | None
    output_sha256: str | None
    result_digest: str | None
    code: str
    output: str
    env_lock: str | None
    inputs: tuple[dict[str, Any], ...] = ()
    reported: tuple[ReportedVal, ...] = ()
    artifacts: tuple[ArtifactRec, ...] = ()
    created_at: int = 0
    ended_at: int | None = None
    redacted_at: int | None = None
    guarded: bool = False

    @property
    def writes(self) -> bool:
        return bool(self.artifacts)


@dataclass(frozen=True)
class FindingRec:
    id: str
    source: str
    rule: str
    severity: str
    quote: str
    problem: str
    fix: str
    status: str


@dataclass(frozen=True)
class CitationRec:
    key: str
    lookup: str
    notice: str
    source: str
    checked_at: int


@dataclass(frozen=True)
class ExportData:
    project_id: str
    project_name: str
    title: str
    runs: tuple[RunRec, ...]
    artifacts: tuple[ArtifactRec, ...]
    body_markdown: str = ""
    badge: str = "not_checked"
    badge_note: str = "No check has run."
    checked_at: int | None = None
    findings: tuple[FindingRec, ...] = ()
    citations: tuple[CitationRec, ...] = ()
    app_version: str = "1.0.0"


def _read_blob(
    conn: _DbConnection,
    sha256: str | None,
    blob_dir: Path | None,
) -> bytes | None:
    if not sha256:
        return None
    row = _query_one(conn, "SELECT inline, size FROM blob WHERE sha256 = ?", (sha256,))
    if row is None:
        return None
    inline = row["inline"]
    if inline is not None:
        return bytes(inline)
    if blob_dir is not None:
        candidate = blob_dir / sha256[:2] / sha256[2:4] / sha256
        if candidate.is_file():
            return candidate.read_bytes()
    return None


def _decode_text(data: bytes | None) -> str:
    return data.decode("utf-8", "replace") if data is not None else ""


def load_export_data(
    conn: _DbConnection,
    *,
    project_id: str | None = None,
    session_id: str | None = None,
    run_ids: Sequence[str] = (),
    blob_dir: Path | None = None,
    leave_out: Collection[str] = (),
    through_seq: int | None = None,
    app_version: str = "1.0.0",
) -> ExportData:
    """Read runs, reported values, artifacts, blobs and optional checks from schema.sql."""
    skip = set(leave_out)
    scoped_export = bool(run_ids) or session_id is not None

    if run_ids:
        placeholders = ",".join("?" for _ in run_ids)
        raw_runs = _query_dicts(
            conn,
            f"SELECT * FROM run WHERE id IN ({placeholders}) ORDER BY ledger_no",
            tuple(run_ids),
        )
        if project_id is None and raw_runs:
            project_id = raw_runs[0]["project_id"]
    elif session_id is not None:
        s_row = _query_one(
            conn, "SELECT project_id FROM session WHERE id = ?", (session_id,)
        )
        if s_row is None:
            raise ValueError(f"Unknown session: {session_id}")
        project_id = s_row["project_id"]
        raw_runs = _query_dicts(
            conn,
            "SELECT * FROM run WHERE session_id = ? ORDER BY ledger_no",
            (session_id,),
        )
    elif project_id is not None:
        raw_runs = _query_dicts(
            conn,
            "SELECT * FROM run WHERE project_id = ? ORDER BY ledger_no",
            (project_id,),
        )
    else:
        raise ValueError("Provide project_id, session_id, or run_ids")

    if project_id is None:
        raise ValueError("No project found for export")
    proj = _query_one(conn, "SELECT id, name FROM project WHERE id = ?", (project_id,))
    if proj is None:
        raise ValueError(f"Unknown project: {project_id}")

    title = proj["name"]
    body_parts: list[str] = []
    badge = "not_checked"
    badge_note = "No check has run."
    checked_at: int | None = None
    findings: list[FindingRec] = []
    cutoff_turn_ids: set[str] | None = None

    if session_id is not None:
        s_info = _query_one(
            conn, "SELECT title FROM session WHERE id = ?", (session_id,)
        )
        if s_info and s_info["title"]:
            title = s_info["title"]
        if through_seq is not None:
            items_before = _query_dicts(
                conn,
                """SELECT seq, ts, kind, text, turn_id, run_id FROM item
                    WHERE session_id = ? AND seq <= ?
                    ORDER BY seq""",
                (session_id, through_seq),
            )
            items_after = _query_dicts(
                conn,
                """SELECT turn_id, run_id FROM item
                    WHERE session_id = ? AND seq > ?""",
                (session_id, through_seq),
            )
            body_parts = [
                row["text"]
                for row in items_before
                if row["kind"] == "assistant_msg" and row["text"]
            ]
            inc_runs = {row["run_id"] for row in items_before if row["run_id"]}
            inc_turns = {row["turn_id"] for row in items_before if row["turn_id"]}
            exc_runs = {row["run_id"] for row in items_after if row["run_id"]} - inc_runs
            exc_turns = {row["turn_id"] for row in items_after if row["turn_id"]} - inc_turns
            max_ts = max((row["ts"] for row in items_before), default=None)
            cutoff_turn_ids = inc_turns

            filtered_runs: list[dict[str, Any]] = []
            for r in raw_runs:
                rid = r["id"]
                tid = r.get("turn_id")
                if rid in inc_runs or (tid and tid in inc_turns):
                    filtered_runs.append(r)
                elif rid in exc_runs or (tid and tid in exc_turns):
                    continue
                elif max_ts is not None and r["created_at"] <= max_ts:
                    filtered_runs.append(r)
            raw_runs = filtered_runs
        else:
            items = _query_dicts(
                conn,
                """SELECT kind, text FROM item
                    WHERE session_id = ? AND kind = 'assistant_msg'
                    ORDER BY seq""",
                (session_id,),
            )
            body_parts = [row["text"] for row in items if row["text"]]

        if through_seq is not None and cutoff_turn_ids:
            placeholders = ",".join("?" for _ in cutoff_turn_ids)
            rev = _query_one(
                conn,
                f"""SELECT id, gate_status, llm_status, created_at
                      FROM review
                     WHERE session_id = ? AND (turn_id IN ({placeholders}) OR turn_id IS NULL)
                     ORDER BY created_at DESC LIMIT 1""",
                (session_id, *sorted(cutoff_turn_ids)),
            )
        else:
            rev = _query_one(
                conn,
                """SELECT id, gate_status, llm_status, created_at
                     FROM review WHERE session_id = ?
                    ORDER BY created_at DESC LIMIT 1""",
                (session_id,),
            )
        if rev is not None:
            checked_at = rev["created_at"]
            f_rows = _query_dicts(
                conn,
                """SELECT id, source, rule, severity, quote, problem, fix, status
                     FROM finding WHERE review_id = ? ORDER BY severity, rule""",
                (rev["id"],),
            )
            findings = [
                FindingRec(
                    id=f["id"],
                    source=f["source"],
                    rule=f["rule"],
                    severity=f["severity"],
                    quote=f["quote"],
                    problem=f["problem"],
                    fix=f["fix"],
                    status=f["status"],
                )
                for f in f_rows
                if f["id"] not in skip
            ]
            open_sevs = [f.severity for f in findings if f.status == "open"]
            if any(s != "advisory" for s in open_sevs):
                badge = "needs_attention"
                badge_note = "See the open findings."
            elif rev["llm_status"] == "done":
                badge = "checks_passed"
                badge_note = "Number, citation and method checks found no open problem. This does not prove the conclusion."
            else:
                badge = "not_checked"
                badge_note = f"Number checks: {rev['gate_status']}. Model review: {rev['llm_status']}."

    body_markdown = "\n\n".join(body_parts)
    kept_raw_runs = [r for r in raw_runs if r["id"] not in skip]
    allowed_run_ids = {r["id"] for r in kept_raw_runs}
    linked_paths = set(_LINK_RE.findall(body_markdown))

    if scoped_export:
        # Never pull another session's artifacts; select only versions produced by this export's runs
        # (or unowned artifacts explicitly linked from this session's text).
        raw_versions = _query_dicts(
            conn,
            """SELECT a.id, a.path, a.kind, a.title, av.id AS version_id, av.sha256,
                      av.mime, av.run_id, av.meta, av.version_no
                 FROM artifact a
                 JOIN artifact_version av ON av.artifact_id = a.id
                WHERE a.project_id = ? AND a.deleted_at IS NULL
                ORDER BY a.path, av.version_no DESC""",
            (project_id,),
        )
        raw_arts: list[dict[str, Any]] = []
        seen_art_ids: set[str] = set()
        for row in raw_versions:
            if row["id"] in seen_art_ids:
                continue
            rid = row["run_id"]
            if (rid is not None and rid in allowed_run_ids) or (rid is None and row["path"] in linked_paths):
                seen_art_ids.add(row["id"])
                raw_arts.append(row)
    else:
        raw_arts = _query_dicts(
            conn,
            """SELECT a.id, a.path, a.kind, a.title, av.id AS version_id, av.sha256,
                      av.mime, av.run_id, av.meta, av.version_no
                 FROM artifact a
                 JOIN artifact_version av ON av.artifact_id = a.id
                WHERE a.project_id = ? AND a.deleted_at IS NULL
                  AND av.version_no = (
                      SELECT max(version_no) FROM artifact_version WHERE artifact_id = a.id
                  )
                ORDER BY a.path""",
            (project_id,),
        )

    kept_arts = [
        row
        for row in raw_arts
        if row["id"] not in skip and row["version_id"] not in skip
    ]

    # Batch-fetch all needed blobs (chunks <= 500) and reported_values to collapse 4N+M queries.
    sha_refcount: dict[str, int] = {}
    for row in kept_arts:
        s = row["sha256"]
        if s:
            sha_refcount[s] = sha_refcount.get(s, 0) + 1
    for r in kept_raw_runs:
        for col in ("code_sha256", "output_sha256", "env_sha256"):
            s = r[col]
            if s:
                sha_refcount[s] = sha_refcount.get(s, 0) + 1

    unique_shas = list(sha_refcount.keys())
    inline_blobs: dict[str, bytes] = {}
    disk_shas: set[str] = set()
    for i in range(0, len(unique_shas), 500):
        chunk = unique_shas[i : i + 500]
        placeholders = ",".join("?" for _ in chunk)
        for brow in _query_dicts(
            conn,
            f"SELECT sha256, inline, size FROM blob WHERE sha256 IN ({placeholders})",
            tuple(chunk),
        ):
            bsha = brow["sha256"]
            if brow["inline"] is not None:
                inline_blobs[bsha] = bytes(brow["inline"])
            else:
                disk_shas.add(bsha)

    disk_cache: dict[str, bytes] = {}
    disk_missing: set[str] = set()

    def _consume_blob(sha256: str | None) -> bytes | None:
        if not sha256:
            return None
        rem = sha_refcount.get(sha256, 0)
        if rem > 0:
            rem -= 1
            sha_refcount[sha256] = rem
        if sha256 in inline_blobs:
            data = inline_blobs[sha256] if rem > 0 else inline_blobs.pop(sha256)
            return data
        if sha256 not in disk_shas or sha256 in disk_missing:
            return None
        if sha256 in disk_cache:
            return disk_cache[sha256] if rem > 0 else disk_cache.pop(sha256)
        if blob_dir is not None:
            candidate = blob_dir / sha256[:2] / sha256[2:4] / sha256
            if candidate.is_file():
                data = candidate.read_bytes()
                if rem > 0:
                    disk_cache[sha256] = data
                return data
        disk_missing.add(sha256)
        return None

    kept_run_ids = list(dict.fromkeys(r["id"] for r in kept_raw_runs))
    reported_by_run: dict[str, list[ReportedVal]] = {}
    for i in range(0, len(kept_run_ids), 500):
        chunk = kept_run_ids[i : i + 500]
        placeholders = ",".join("?" for _ in chunk)
        for rv in _query_dicts(
            conn,
            f"""SELECT run_id, name, raw, value, unit, n
                  FROM reported_value
                 WHERE run_id IN ({placeholders})
                 ORDER BY run_id, name""",
            tuple(chunk),
        ):
            reported_by_run.setdefault(rv["run_id"], []).append(
                ReportedVal(rv["name"], rv["raw"], rv["value"], rv["unit"], rv["n"])
            )

    all_artifacts: list[ArtifactRec] = []
    arts_by_run: dict[str, list[ArtifactRec]] = {}
    for row in kept_arts:
        raw_bytes = _consume_blob(row["sha256"]) or b""
        meta = json.loads(row["meta"]) if row["meta"] else {}
        rec = ArtifactRec(
            id=row["id"],
            version_id=row["version_id"],
            path=row["path"],
            kind=row["kind"],
            title=row["title"] or Path(row["path"]).name,
            mime=row["mime"],
            sha256=row["sha256"],
            size=len(raw_bytes),
            data=raw_bytes,
            run_id=row["run_id"],
            meta=meta if isinstance(meta, dict) else {},
        )
        all_artifacts.append(rec)
        if rec.run_id:
            arts_by_run.setdefault(rec.run_id, []).append(rec)

    runs: list[RunRec] = []
    for r in kept_raw_runs:
        code = _decode_text(_consume_blob(r["code_sha256"]))
        output = _decode_text(_consume_blob(r["output_sha256"]))
        env_lock = (
            _decode_text(_consume_blob(r["env_sha256"]))
            if r["env_sha256"]
            else None
        )
        inputs_raw = json.loads(r["inputs"]) if r["inputs"] else []
        inputs = tuple(x for x in inputs_raw if isinstance(x, dict))
        reported = tuple(reported_by_run.get(r["id"], ()))
        runs.append(
            RunRec(
                id=r["id"],
                project_id=r["project_id"],
                ledger_no=r["ledger_no"],
                title=r["title"],
                lang=r["lang"],
                target=r["target"],
                status=r["status"],
                kernel_id=r["kernel_id"],
                kernel_epoch=r["kernel_epoch"],
                code_sha256=r["code_sha256"],
                env_sha256=r["env_sha256"],
                output_sha256=r["output_sha256"],
                result_digest=r["result_digest"],
                code=code,
                output=output,
                env_lock=env_lock or None,
                inputs=inputs,
                reported=reported,
                artifacts=tuple(arts_by_run.get(r["id"], ())),
                created_at=r["created_at"],
                ended_at=r["ended_at"],
                redacted_at=r["redacted_at"],
            )
        )

    # Filter citations strictly to identifiers actually cited in this export's text/runs/findings.
    cite_corpus = [body_markdown]
    for r in runs:
        cite_corpus.append(r.title)
        cite_corpus.append(r.code)
        cite_corpus.append(r.output)
    for f in findings:
        cite_corpus.append(f.quote)
    cited_keys = _extract_cited_keys("\n".join(cite_corpus))
    citations: tuple[CitationRec, ...] = ()
    if cited_keys:
        cite_rows: list[dict[str, Any]] = []
        for idx in range(0, len(cited_keys), 500):
            chunk = cited_keys[idx : idx + 500]
            placeholders = ",".join("?" for _ in chunk)
            cite_rows.extend(
                _query_dicts(
                    conn,
                    f"SELECT key, lookup, notice, source, checked_at FROM citation WHERE key IN ({placeholders}) ORDER BY key",
                    tuple(chunk),
                )
            )
        cite_rows.sort(key=lambda row: row["key"])
        citations = tuple(
            CitationRec(c["key"], c["lookup"], c["notice"], c["source"], c["checked_at"])
            for c in cite_rows
        )

    return ExportData(
        project_id=proj["id"],
        project_name=proj["name"],
        title=title,
        runs=tuple(runs),
        artifacts=tuple(all_artifacts),
        body_markdown=body_markdown,
        badge=badge,
        badge_note=badge_note,
        checked_at=checked_at,
        findings=tuple(findings),
        citations=citations,
        app_version=app_version,
    )


@dataclass(frozen=True)
class _CellAnalysis:
    immediate_need: frozenset[str]
    deferred_need: frozenset[str]
    bind: frozenset[str]
    mutate: frozenset[str]
    has_star_import: bool


def _root_name(node: ast.AST) -> str | None:
    cur = node
    while isinstance(cur, (ast.Subscript, ast.Attribute)):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _collect_target_names(target: ast.AST, out: set[str]) -> None:
    if isinstance(target, ast.Name):
        out.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _collect_target_names(elt, out)
    elif isinstance(target, ast.Starred):
        _collect_target_names(target.value, out)


def _collect_pattern_names(pattern: ast.AST, out: set[str]) -> None:
    if isinstance(pattern, ast.MatchAs):
        if pattern.name:
            out.add(pattern.name)
        if pattern.pattern is not None:
            _collect_pattern_names(pattern.pattern, out)
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name:
            out.add(pattern.name)
    elif isinstance(pattern, ast.MatchMapping):
        if pattern.rest:
            out.add(pattern.rest)
        for sub in pattern.patterns:
            _collect_pattern_names(sub, out)
    elif isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
        for sub in pattern.patterns:
            _collect_pattern_names(sub, out)
    elif isinstance(pattern, ast.MatchClass):
        for sub in pattern.patterns:
            _collect_pattern_names(sub, out)
        for sub in pattern.kwd_patterns:
            _collect_pattern_names(sub, out)


def _walk_pattern_exprs(
    pattern: ast.AST,
    *,
    is_top: bool,
    local_bound: set[str],
    globals_declared: set[str],
    immediate_need: set[str],
    deferred_need: set[str],
    bind: set[str],
    mutate: set[str],
    star_flag: list[bool],
) -> None:
    if isinstance(pattern, ast.MatchValue):
        _walk_scope(
            (pattern.value,),
            is_top=is_top,
            local_bound=local_bound,
            globals_declared=globals_declared,
            immediate_need=immediate_need,
            deferred_need=deferred_need,
            bind=bind,
            mutate=mutate,
            star_flag=star_flag,
        )
    elif isinstance(pattern, ast.MatchMapping):
        _walk_scope(
            pattern.keys,
            is_top=is_top,
            local_bound=local_bound,
            globals_declared=globals_declared,
            immediate_need=immediate_need,
            deferred_need=deferred_need,
            bind=bind,
            mutate=mutate,
            star_flag=star_flag,
        )
        for sub in pattern.patterns:
            _walk_pattern_exprs(
                sub,
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
    elif isinstance(pattern, ast.MatchClass):
        _walk_scope(
            (pattern.cls,),
            is_top=is_top,
            local_bound=local_bound,
            globals_declared=globals_declared,
            immediate_need=immediate_need,
            deferred_need=deferred_need,
            bind=bind,
            mutate=mutate,
            star_flag=star_flag,
        )
        for sub in (*pattern.patterns, *pattern.kwd_patterns):
            _walk_pattern_exprs(
                sub,
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
    elif isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
        for sub in pattern.patterns:
            _walk_pattern_exprs(
                sub,
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
    elif isinstance(pattern, ast.MatchAs) and pattern.pattern is not None:
        _walk_pattern_exprs(
            pattern.pattern,
            is_top=is_top,
            local_bound=local_bound,
            globals_declared=globals_declared,
            immediate_need=immediate_need,
            deferred_need=deferred_need,
            bind=bind,
            mutate=mutate,
            star_flag=star_flag,
        )


def _record_mutation(
    target: ast.AST,
    *,
    is_top: bool,
    local_bound: set[str],
    globals_declared: set[str],
    mutate: set[str],
) -> None:
    if isinstance(target, (ast.Subscript, ast.Attribute)):
        root = _root_name(target)
        if root is not None and (is_top or root in globals_declared or root not in local_bound):
            mutate.add(root)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            _record_mutation(
                elt,
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                mutate=mutate,
            )
    elif isinstance(target, ast.Starred):
        _record_mutation(
            target.value,
            is_top=is_top,
            local_bound=local_bound,
            globals_declared=globals_declared,
            mutate=mutate,
        )


def _walk_scope(
    nodes: Sequence[ast.AST],
    *,
    is_top: bool,
    local_bound: set[str],
    globals_declared: set[str],
    immediate_need: set[str],
    deferred_need: set[str],
    bind: set[str],
    mutate: set[str],
    star_flag: list[bool],
) -> None:
    need = immediate_need if is_top else deferred_need
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if is_top:
                bind.add(node.name)
            else:
                local_bound.add(node.name)
            for dec in node.decorator_list:
                _walk_scope(
                    (dec,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    _walk_scope(
                        (default,),
                        is_top=is_top,
                        local_bound=local_bound,
                        globals_declared=globals_declared,
                        immediate_need=immediate_need,
                        deferred_need=deferred_need,
                        bind=bind,
                        mutate=mutate,
                        star_flag=star_flag,
                    )
            # Inherit enclosing function locals so closures are not falsely flagged as missing globals.
            sub_local: set[str] = set() if is_top else set(local_bound)
            for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
                sub_local.add(arg.arg)
            if node.args.vararg:
                sub_local.add(node.args.vararg.arg)
            if node.args.kwarg:
                sub_local.add(node.args.kwarg.arg)
            sub_globals: set[str] = set()
            for inner in ast.walk(node):
                if isinstance(inner, ast.Global):
                    sub_globals.update(inner.names)
            _precollect_locals(node.body, sub_local, sub_globals)
            _walk_scope(
                node.body,
                is_top=False,
                local_bound=sub_local,
                globals_declared=sub_globals,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, ast.ClassDef):
            if is_top:
                bind.add(node.name)
            else:
                local_bound.add(node.name)
            _walk_scope(
                (*node.decorator_list, *node.bases, *(kw.value for kw in node.keywords)),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
            sub_local = set() if is_top else set(local_bound)
            sub_globals = set()
            _precollect_locals(node.body, sub_local, sub_globals)
            _walk_scope(
                node.body,
                is_top=False,
                local_bound=sub_local,
                globals_declared=sub_globals,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, ast.Lambda):
            sub_local = (set() if is_top else set(local_bound)) | {
                a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            }
            if node.args.vararg:
                sub_local.add(node.args.vararg.arg)
            if node.args.kwarg:
                sub_local.add(node.args.kwarg.arg)
            for default in (*node.args.defaults, *node.args.kw_defaults):
                if default is not None:
                    _walk_scope(
                        (default,),
                        is_top=is_top,
                        local_bound=local_bound,
                        globals_declared=globals_declared,
                        immediate_need=immediate_need,
                        deferred_need=deferred_need,
                        bind=bind,
                        mutate=mutate,
                        star_flag=star_flag,
                    )
            _walk_scope(
                (node.body,),
                is_top=False,
                local_bound=sub_local,
                globals_declared=set(),
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            sub_local = set(local_bound)
            for idx_g, gen in enumerate(node.generators):
                # First generator iter runs in the enclosing scope; subsequent ones see earlier targets.
                _walk_scope(
                    (gen.iter,),
                    is_top=is_top if idx_g == 0 else False,
                    local_bound=local_bound if idx_g == 0 else sub_local,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
                _collect_target_names(gen.target, sub_local)
                _walk_scope(
                    gen.ifs,
                    is_top=False,
                    local_bound=sub_local,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
            exprs = (node.key, node.value) if isinstance(node, ast.DictComp) else (node.elt,)
            _walk_scope(
                exprs,
                is_top=False,
                local_bound=sub_local,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    if is_top:
                        star_flag[0] = True
                    continue
                bound_name = alias.asname or alias.name.split(".", 1)[0]
                if is_top:
                    bind.add(bound_name)
                else:
                    local_bound.add(bound_name)
        elif isinstance(node, ast.Assign):
            _walk_scope(
                (node.value,),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
            names_out: set[str] = set()
            for tgt in node.targets:
                _collect_target_names(tgt, names_out)
                _record_mutation(
                    tgt,
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    mutate=mutate,
                )
                if not isinstance(tgt, ast.Name):
                    _walk_scope(
                        (tgt,),
                        is_top=is_top,
                        local_bound=local_bound,
                        globals_declared=globals_declared,
                        immediate_need=immediate_need,
                        deferred_need=deferred_need,
                        bind=bind,
                        mutate=mutate,
                        star_flag=star_flag,
                    )
            if is_top:
                bind.update(names_out)
            else:
                bind.update(names_out & globals_declared)
                local_bound.update(names_out - globals_declared)
        elif isinstance(node, ast.AnnAssign):
            if node.value is not None:
                _walk_scope(
                    (node.value,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
            _walk_scope(
                (node.annotation,),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
            _record_mutation(
                node.target,
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                mutate=mutate,
            )
            if isinstance(node.target, ast.Name):
                if is_top or node.target.id in globals_declared:
                    bind.add(node.target.id)
                else:
                    local_bound.add(node.target.id)
            else:
                _walk_scope(
                    (node.target,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
        elif isinstance(node, ast.AugAssign):
            # Target is read first, then mutated/rebound.
            if isinstance(node.target, ast.Name):
                if is_top:
                    if node.target.id not in bind:
                        immediate_need.add(node.target.id)
                    mutate.add(node.target.id)
                elif node.target.id in globals_declared or node.target.id not in local_bound:
                    deferred_need.add(node.target.id)
                    mutate.add(node.target.id)
            else:
                _record_mutation(
                    node.target,
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    mutate=mutate,
                )
                _walk_scope(
                    (node.target,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
            _walk_scope(
                (node.value,),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
            if isinstance(node.target, ast.Name) and (is_top or node.target.id in globals_declared):
                bind.add(node.target.id)
        elif isinstance(node, ast.Delete):
            for tgt in node.targets:
                _record_mutation(
                    tgt,
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    mutate=mutate,
                )
                _walk_scope(
                    (tgt,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                has_inplace = any(
                    kw.arg == "inplace" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                    for kw in node.keywords
                )
                if node.func.attr in _MUTATING_METHODS or has_inplace:
                    root = _root_name(node.func.value)
                    if root is not None and (is_top or root in globals_declared or root not in local_bound):
                        mutate.add(root)
            _walk_scope(
                (node.func, *node.args, *(kw.value for kw in node.keywords)),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, ast.NamedExpr):
            _walk_scope(
                (node.value,),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
            if is_top or node.target.id in globals_declared:
                bind.add(node.target.id)
            else:
                local_bound.add(node.target.id)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            _walk_scope(
                (node.iter,),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
            tgt_names: set[str] = set()
            _collect_target_names(node.target, tgt_names)
            if is_top:
                bind.update(tgt_names)
            else:
                bind.update(tgt_names & globals_declared)
                local_bound.update(tgt_names - globals_declared)
            if not isinstance(node.target, ast.Name):
                _walk_scope(
                    (node.target,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
            _walk_scope(
                (*node.body, *node.orelse),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                _walk_scope(
                    (item.context_expr,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
                if item.optional_vars is not None:
                    opt_names: set[str] = set()
                    _collect_target_names(item.optional_vars, opt_names)
                    if is_top:
                        bind.update(opt_names)
                    else:
                        bind.update(opt_names & globals_declared)
                        local_bound.update(opt_names - globals_declared)
                    if not isinstance(item.optional_vars, ast.Name):
                        _walk_scope(
                            (item.optional_vars,),
                            is_top=is_top,
                            local_bound=local_bound,
                            globals_declared=globals_declared,
                            immediate_need=immediate_need,
                            deferred_need=deferred_need,
                            bind=bind,
                            mutate=mutate,
                            star_flag=star_flag,
                        )
            _walk_scope(
                node.body,
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, ast.Match):
            _walk_scope(
                (node.subject,),
                is_top=is_top,
                local_bound=local_bound,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
            for case in node.cases:
                _walk_pattern_exprs(
                    case.pattern,
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
                pat_names: set[str] = set()
                _collect_pattern_names(case.pattern, pat_names)
                if is_top:
                    bind.update(pat_names)
                else:
                    bind.update(pat_names & globals_declared)
                    local_bound.update(pat_names - globals_declared)
                if case.guard is not None:
                    _walk_scope(
                        (case.guard,),
                        is_top=is_top,
                        local_bound=local_bound,
                        globals_declared=globals_declared,
                        immediate_need=immediate_need,
                        deferred_need=deferred_need,
                        bind=bind,
                        mutate=mutate,
                        star_flag=star_flag,
                    )
                _walk_scope(
                    case.body,
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
        elif isinstance(node, ast.ExceptHandler):
            sub_local = set(local_bound)
            if node.type is not None:
                _walk_scope(
                    (node.type,),
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )
            if node.name:
                if is_top:
                    bind.add(node.name)
                else:
                    sub_local.add(node.name)
            _walk_scope(
                node.body,
                is_top=is_top,
                local_bound=sub_local,
                globals_declared=globals_declared,
                immediate_need=immediate_need,
                deferred_need=deferred_need,
                bind=bind,
                mutate=mutate,
                star_flag=star_flag,
            )
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                if is_top:
                    if node.id not in bind:
                        need.add(node.id)
                elif node.id in globals_declared or node.id not in local_bound:
                    need.add(node.id)
        else:
            children = list(ast.iter_child_nodes(node))
            if children:
                _walk_scope(
                    children,
                    is_top=is_top,
                    local_bound=local_bound,
                    globals_declared=globals_declared,
                    immediate_need=immediate_need,
                    deferred_need=deferred_need,
                    bind=bind,
                    mutate=mutate,
                    star_flag=star_flag,
                )


def _precollect_locals(
    nodes: Sequence[ast.AST],
    local_bound: set[str],
    globals_declared: set[str],
) -> None:
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            local_bound.add(node.name)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    local_bound.add(alias.asname or alias.name.split(".", 1)[0])
        elif isinstance(node, ast.Assign):
            names_out: set[str] = set()
            for tgt in node.targets:
                _collect_target_names(tgt, names_out)
            local_bound.update(names_out - globals_declared)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id not in globals_declared:
                local_bound.add(node.target.id)
        elif isinstance(node, ast.NamedExpr):
            if node.target.id not in globals_declared:
                local_bound.add(node.target.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            local_bound.add(node.name)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names_out = set()
            _collect_target_names(node.target, names_out)
            local_bound.update(names_out - globals_declared)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names_out = set()
                    _collect_target_names(item.optional_vars, names_out)
                    local_bound.update(names_out - globals_declared)
        elif isinstance(node, ast.Match):
            for case in node.cases:
                pat_names: set[str] = set()
                _collect_pattern_names(case.pattern, pat_names)
                local_bound.update(pat_names - globals_declared)
        if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            continue
        _precollect_locals(list(ast.iter_child_nodes(node)), local_bound, globals_declared)


@functools.lru_cache(maxsize=2048)
def _cell_analysis(code: str) -> _CellAnalysis:
    try:
        tree = ast.parse(code, filename="cell")
    except SyntaxError:
        return _CellAnalysis(frozenset(), frozenset(), frozenset(), frozenset(), False)
    immediate_need: set[str] = set()
    deferred_need: set[str] = set()
    bind: set[str] = set()
    mutate: set[str] = set()
    star_flag = [False]
    _walk_scope(
        tree.body,
        is_top=True,
        local_bound=set(),
        globals_declared=set(),
        immediate_need=immediate_need,
        deferred_need=deferred_need,
        bind=bind,
        mutate=mutate,
        star_flag=star_flag,
    )
    clean_imm = frozenset(n for n in immediate_need if n not in _BUILTIN_NAMES and n != "osd")
    clean_def = frozenset(n for n in deferred_need if n not in _BUILTIN_NAMES and n != "osd")
    clean_mut = frozenset(n for n in mutate if n not in _BUILTIN_NAMES and n != "osd")
    return _CellAnalysis(clean_imm, clean_def, frozenset(bind), clean_mut, star_flag[0])


@functools.lru_cache(maxsize=2048)
def names(code: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return (module-level names needed before binding, module-level names bound)."""
    ana = _cell_analysis(code)
    if ana.has_star_import:
        return frozenset(), ana.bind
    need = ana.immediate_need | (ana.deferred_need - ana.bind)
    return need, ana.bind


def select(runs: Sequence[RunRec]) -> tuple[list[RunRec], list[str]]:
    """Select runnable local cells in ledger order, keeping failed cells only when needed."""
    ordered = sorted(runs, key=lambda r: r.ledger_no)
    analyses = [_cell_analysis(r.code) if r.lang == "python" else None for r in ordered]

    keep_map: dict[str, RunRec] = {}
    missing: list[str] = []
    missing_seen: set[str] = set()
    resolved_indices: set[int] = set()

    def _needed_for(idx: int) -> frozenset[str]:
        ana = analyses[idx]
        if ana is None or ana.has_star_import:
            return frozenset()
        return ana.immediate_need | (ana.deferred_need - ana.bind)

    def _resolve_deps(target_idx: int) -> None:
        """Resolve direct, mutating, and transitive failed-cell dependencies for `ordered[target_idx]`."""
        stack = [target_idx]
        while stack:
            cur_idx = stack.pop()
            if cur_idx in resolved_indices:
                continue
            resolved_indices.add(cur_idx)
            cur = ordered[cur_idx]
            if cur.lang != "python":
                continue
            cur_ana = analyses[cur_idx]
            if cur_ana is None:
                continue
            cur_scope = (cur.kernel_id, cur.kernel_epoch)
            needed = _needed_for(cur_idx)
            if not needed:
                continue

            # Check whether an earlier kept or failed cell in the same kernel scope has `import *`.
            scope_has_star = cur_ana.has_star_import or any(
                ordered[j].lang == "python"
                and (ordered[j].kernel_id, ordered[j].kernel_epoch) == cur_scope
                and analyses[j] is not None
                and analyses[j].has_star_import
                for j in range(cur_idx)
            )

            for n in sorted(needed):
                found_binder = False
                for j in range(cur_idx - 1, -1, -1):
                    q = ordered[j]
                    if q.lang != "python" or q.target != "local":
                        continue
                    if (q.kernel_id, q.kernel_epoch) != cur_scope:
                        continue
                    q_ana = analyses[j]
                    if q_ana is None:
                        continue
                    binds_n = n in q_ana.bind
                    mutates_n = n in q_ana.mutate
                    if q.status == "ok":
                        if binds_n:
                            found_binder = True
                            break
                        continue
                    # Failed cell in the same kernel epoch before `cur`:
                    if binds_n or mutates_n:
                        if q.id not in keep_map:
                            keep_map[q.id] = replace(q, guarded=True)
                        stack.append(j)
                        if binds_n:
                            found_binder = True
                            break
                if not found_binder and not scope_has_star:
                    # Only report missing for ok cells (or cells whose dependency truly has no binder).
                    if cur.status == "ok":
                        msg = f"{n} (run {cur.ledger_no})"
                        if msg not in missing_seen:
                            missing_seen.add(msg)
                            missing.append(msg)

    for i, r in enumerate(ordered):
        if r.status != "ok" or r.target != "local" or (r.lang == "bash" and not r.writes):
            continue
        keep_map[r.id] = r
        if r.lang == "python":
            _resolve_deps(i)

    keep = sorted(keep_map.values(), key=lambda r: r.ledger_no)
    return keep, missing


def export_formats_for(runs: Sequence[RunRec]) -> tuple[str, ...]:
    """Choose export formats; bidirectional Python/R file exchange offers qmd only."""
    selected, _ = select(runs)
    langs = {r.lang for r in selected}
    py_in = {inp.get("path") for r in selected if r.lang == "python" for inp in r.inputs if inp.get("path")}
    py_out = {a.path for r in selected if r.lang == "python" for a in r.artifacts}
    r_in = {inp.get("path") for r in selected if r.lang == "r" for inp in r.inputs if inp.get("path")}
    r_out = {a.path for r in selected if r.lang == "r" for a in r.artifacts}
    if (py_in & r_out) and (r_in & py_out):
        return ("qmd",)
    fmts: list[str] = []
    if langs & {"python", "bash"}:
        fmts.extend(("py", "ipynb"))
    if "r" in langs:
        fmts.append("r")
    fmts.append("qmd")
    return tuple(fmts)


def _one_line_title(title: str) -> str:
    return " ".join(title.splitlines()).strip()


def _split_future_imports(code: str) -> tuple[list[str], str]:
    """Extract all `from __future__ import ...` statements (including multiline forms)."""
    try:
        tree = ast.parse(code, filename="cell")
    except SyntaxError:
        futures: list[str] = []
        body_lines: list[str] = []
        in_header = True
        for line in code.splitlines():
            stripped = line.strip()
            if in_header and stripped.startswith("from __future__ import "):
                futures.append(stripped)
                continue
            if in_header and (not stripped or stripped.startswith("#")):
                body_lines.append(line)
                continue
            in_header = False
            body_lines.append(line)
        return futures, "\n".join(body_lines).strip()

    futures = []
    remove_ranges: list[tuple[int, int]] = []
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            for alias in node.names:
                stmt = f"from __future__ import {alias.name}" + (f" as {alias.asname}" if alias.asname else "")
                if stmt not in futures:
                    futures.append(stmt)
            start_ln = node.lineno
            end_ln = node.end_lineno or node.lineno
            remove_ranges.append((start_ln, end_ln))

    if not remove_ranges:
        return [], code.strip()

    src_lines = code.splitlines()
    kept_lines = [
        line
        for lineno, line in enumerate(src_lines, start=1)
        if not any(lo <= lineno <= hi for lo, hi in remove_ranges)
    ]
    return futures, "\n".join(kept_lines).strip()


def _guarded_python_code(r: RunRec) -> str:
    return (
        "try:\n"
        f"    exec(compile({r.code!r}, {'run_' + str(r.ledger_no) + '.py'!r}, 'exec'), globals())\n"
        "except Exception as _osd_exc:\n"
        f"    print(f'[osd] guarded run {r.ledger_no} failed as recorded: {{_osd_exc!r}}')"
    )


def _guarded_r_code(r: RunRec) -> str:
    indented = "\n".join("  " + ln for ln in r.code.rstrip().splitlines())
    return (
        "tryCatch({\n"
        f"{indented}\n"
        "}, error = function(e) {\n"
        f'  message(sprintf("[osd] guarded run {r.ledger_no} failed as recorded: %s", conditionMessage(e)))\n'
        "})"
    )


_OSD_PY_BOOTSTRAP = (
    "import pathlib as _osd_pathlib, sys as _osd_sys\n"
    "for _osd_dir in (_osd_pathlib.Path.cwd(), _osd_pathlib.Path.cwd() / 'code'):\n"
    "    if (_osd_dir / 'osd.py').is_file() and str(_osd_dir) not in _osd_sys.path:\n"
    "        _osd_sys.path.insert(0, str(_osd_dir))\n"
    "import osd  # offline stand-in, see osd.py\n"
    "osd._reset()\n"
)

_OSD_R_BOOTSTRAP = (
    'if (file.exists("osd.R")) {\n'
    '  source("osd.R")\n'
    '} else if (file.exists("code/osd.R")) {\n'
    '  source("code/osd.R")\n'
    "}\n"
)


def _uses_osd_py(runs: Sequence[RunRec]) -> bool:
    return any(r.lang == "python" and ("osd." in r.code or "import osd" in r.code) for r in runs)


def _uses_osd_r(runs: Sequence[RunRec]) -> bool:
    return any(r.lang == "r" and "osd$" in r.code for r in runs)


def _prepend_after_futures(code: str, preamble: str) -> str:
    futures, body = _split_future_imports(code)
    parts: list[str] = []
    if futures:
        parts.append("\n".join(futures))
    parts.append(preamble.rstrip())
    if body:
        parts.append(body)
    return "\n\n".join(parts) + "\n"


def _cell_source_lines(text: str) -> list[str]:
    if not text:
        return []
    return text.splitlines(keepends=True)


def render_python(data: ExportData, *, selected: Sequence[RunRec] | None = None) -> str:
    """Export Python and bash runs as a runnable percent-cell script."""
    runs = list(selected) if selected is not None else select(data.runs)[0]
    py_runs = [r for r in runs if r.lang in ("python", "bash")]
    futures: list[str] = []
    seen_futures: set[str] = set()
    blocks: list[str] = []
    for r in py_runs:
        redacted = " [REDACTED]" if r.redacted_at else ""
        header = f"# %% [{r.ledger_no}] {_one_line_title(r.title)}  (run {r.id}){redacted}"
        if r.lang == "bash":
            body = (
                "import subprocess\n"
                f"subprocess.run(['bash', '-euo', 'pipefail', '-c', {r.code!r}], check=True)"
            )
        elif r.guarded:
            body = _guarded_python_code(r)
        else:
            f_lines, body = _split_future_imports(r.code)
            for fl in f_lines:
                if fl not in seen_futures:
                    futures.append(fl)
                    seen_futures.add(fl)
        blocks.append(f"{header}\n{body}\n")

    # Single-line repr() docstring prevents triple-quote injection and raw-backslash syntax errors.
    doc_text = f"{_one_line_title(data.title)} — Exported from OpenSciDesk. Run: python code/run.py && python code/verify.py"
    head_lines = [repr(doc_text)]
    if futures:
        head_lines.append("")
        head_lines.extend(futures)
    head_lines.extend(
        [
            "import os",
            "import pathlib",
            "import sys",
            "",
            "_OSD_SCRIPT_DIR = pathlib.Path(__file__).resolve().parent",
            "if str(_OSD_SCRIPT_DIR) not in sys.path:",
            "    sys.path.insert(0, str(_OSD_SCRIPT_DIR))",
            "import osd  # offline stand-in, see osd.py",
            "",
            "_OSD_WORK_DIR = _OSD_SCRIPT_DIR.parent / 'work'",
            "os.chdir(_OSD_WORK_DIR if _OSD_WORK_DIR.is_dir() else _OSD_SCRIPT_DIR)",
            "osd._reset()",
            "",
        ]
    )
    return "\n".join(head_lines) + "\n".join(blocks)


def render_r(data: ExportData, *, selected: Sequence[RunRec] | None = None) -> str:
    """Export R runs as a runnable script using the offline osd.R stand-in."""
    runs = list(selected) if selected is not None else select(data.runs)[0]
    r_runs = [r for r in runs if r.lang == "r"]
    lines = [
        f"# {_one_line_title(data.title)}",
        "# Exported from OpenSciDesk. Run: Rscript code/run.R",
        'script_args <- commandArgs(trailingOnly = FALSE)',
        'file_arg <- grep("^--file=", script_args, value = TRUE)',
        'script_dir <- if (length(file_arg) > 0) dirname(normalizePath(sub("^--file=", "", file_arg[1]))) else getwd()',
        'source(file.path(script_dir, "osd.R"))',
        'work_dir <- normalizePath(file.path(script_dir, "..", "work"), mustWork = FALSE)',
        'if (dir.exists(work_dir)) setwd(work_dir)',
        "",
    ]
    for r in r_runs:
        redacted = " [REDACTED]" if r.redacted_at else ""
        lines.append(f"# %% [{r.ledger_no}] {_one_line_title(r.title)}  (run {r.id}){redacted}")
        lines.append(_guarded_r_code(r) if r.guarded else r.code.rstrip())
        lines.append("")
    return "\n".join(lines)


def render_ipynb(data: ExportData, *, selected: Sequence[RunRec] | None = None) -> str:
    """Export Python and bash runs as a valid nbformat 4.5 JSON notebook."""
    runs = list(selected) if selected is not None else select(data.runs)[0]
    need_osd = _uses_osd_py(runs)
    osd_injected = False
    cells: list[dict[str, Any]] = [
        {
            "id": "osd-header",
            "cell_type": "markdown",
            "metadata": {},
            "source": _cell_source_lines(
                f"# {_one_line_title(data.title)}\n\nExported from OpenSciDesk (`{data.app_version}`)."
            ),
        }
    ]
    for r in runs:
        if r.lang not in ("python", "bash"):
            continue
        if r.lang == "bash":
            code = (
                "import subprocess\n"
                f"subprocess.run(['bash', '-euo', 'pipefail', '-c', {r.code!r}], check=True)"
            )
        elif r.guarded:
            code = _guarded_python_code(r)
        else:
            code = r.code

        if r.lang == "python" and need_osd and not osd_injected:
            code = _prepend_after_futures(code, _OSD_PY_BOOTSTRAP)
            osd_injected = True

        outputs: list[dict[str, Any]] = []
        if r.output:
            outputs.append(
                {
                    "output_type": "stream",
                    "name": "stdout",
                    "text": _cell_source_lines(r.output),
                }
            )
        for art in r.artifacts:
            if art.mime in ("image/png", "image/jpeg"):
                outputs.append(
                    {
                        "output_type": "display_data",
                        "data": {art.mime: base64.b64encode(art.data).decode("ascii")},
                        "metadata": {},
                    }
                )
            elif art.mime == "image/svg+xml":
                outputs.append(
                    {
                        "output_type": "display_data",
                        "data": {art.mime: _cell_source_lines(art.data.decode("utf-8", "replace"))},
                        "metadata": {},
                    }
                )
        cell_id = f"run-{r.ledger_no}-{r.id}"[:64].replace("_", "-")
        cells.append(
            {
                "id": cell_id,
                "cell_type": "code",
                "execution_count": r.ledger_no,
                "metadata": {
                    "openscidesk": {
                        "run_id": r.id,
                        "ledger_no": r.ledger_no,
                        "lang": r.lang,
                        "code_sha256": r.code_sha256,
                        "env_sha256": r.env_sha256,
                        "result_digest": r.result_digest,
                        "redacted": bool(r.redacted_at),
                        "guarded": bool(r.guarded),
                    }
                },
                "source": _cell_source_lines(code),
                "outputs": outputs,
            }
        )
    notebook = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {
                "name": "python",
                "file_extension": ".py",
                "mimetype": "text/x-python",
            },
        },
        "cells": cells,
    }
    return json.dumps(notebook, indent=2, ensure_ascii=False) + "\n"


def render_qmd(data: ExportData, *, selected: Sequence[RunRec] | None = None) -> str:
    """Export runs across any language mix as a Quarto .qmd document."""
    runs = list(selected) if selected is not None else select(data.runs)[0]
    engine = "engine: knitr" if any(r.lang == "r" for r in runs) else "jupyter: python3"
    title_yaml = json.dumps(_one_line_title(data.title), ensure_ascii=False)
    need_osd_py = _uses_osd_py(runs)
    need_osd_r = _uses_osd_r(runs)
    py_osd_injected = False
    r_osd_injected = False

    lines = [
        "---",
        f"title: {title_yaml}",
        "format:",
        "  html:",
        "    embed-resources: true",
        engine,
        "---",
        "",
    ]
    for r in runs:
        redacted = " [REDACTED]" if r.redacted_at else ""
        lines.append(f"## [{r.ledger_no}] {_one_line_title(r.title)}{redacted}")
        lines.append("")
        lines.append(f"```{{{r.lang}}}")
        lines.append(f"#| label: run-{r.ledger_no}")
        if r.lang == "python":
            chunk_code = _guarded_python_code(r) if r.guarded else r.code.rstrip()
            if need_osd_py and not py_osd_injected:
                chunk_code = _prepend_after_futures(chunk_code, _OSD_PY_BOOTSTRAP).rstrip()
                py_osd_injected = True
        elif r.lang == "r":
            chunk_code = _guarded_r_code(r) if r.guarded else r.code.rstrip()
            if need_osd_r and not r_osd_injected:
                chunk_code = _OSD_R_BOOTSTRAP + "\n" + chunk_code
                r_osd_injected = True
        else:
            chunk_code = r.code.rstrip()
        lines.append(chunk_code)
        lines.append("```")
        lines.append("")
    return "\n".join(lines)


def build_expected(data: ExportData, *, selected: Sequence[RunRec] | None = None, rel_tol: float = 1e-6) -> dict[str, Any]:
    """Build expected.json payload for verify.py."""
    runs = list(selected) if selected is not None else select(data.runs)[0]
    reported: dict[str, dict[str, Any]] = {}
    for r in runs:
        for rv in r.reported:
            reported[rv.name] = {"raw": rv.raw, "value": rv.value}
    files: list[dict[str, str]] = []
    seen: set[str] = set()
    for a in data.artifacts:
        if a.path in seen:
            continue
        seen.add(a.path)
        files.append({"path": a.path, "sha256": a.sha256, "kind": a.kind})
    return {"rel_tol": rel_tol, "reported": dict(sorted(reported.items())), "files": sorted(files, key=lambda x: x["path"])}


def expected_json(data: ExportData, *, selected: Sequence[RunRec] | None = None, rel_tol: float = 1e-6) -> str:
    return json.dumps(build_expected(data, selected=selected, rel_tol=rel_tol), indent=2, sort_keys=True) + "\n"


def render_osd_py() -> str:
    """Offline stand-in providing all 12 CellHostBridge methods."""
    return '''"""Offline osd stand-in exported by OpenSciDesk (12 CellHostBridge methods)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import pathlib
from typing import Any, Optional, Sequence, Tuple

_CODE_DIR = pathlib.Path(__file__).resolve().parent
_WORK_DIR = _CODE_DIR.parent / "work"
_DEFAULT_STATE = (_WORK_DIR if _WORK_DIR.is_dir() else _CODE_DIR) / ".osd_run_results.json"
_STATE_FILE = (
    pathlib.Path(os.environ["OSD_RESULTS_FILE"]).resolve()
    if "OSD_RESULTS_FILE" in os.environ
    else _DEFAULT_STATE.resolve()
)
_RECORDED_DIR = _CODE_DIR / "recorded"


def _to_py(v: Any) -> Any:
    """Coerce numpy/scalar values (e.g. np.int64, np.float32) to native Python types."""
    if hasattr(v, "item") and callable(v.item):
        try:
            return v.item()
        except Exception:
            pass
    return v


def _load_state() -> dict[str, Any]:
    if _STATE_FILE.is_file():
        return json.loads(_STATE_FILE.read_text("utf-8"))
    return {"reported": {}, "files": {}, "inputs": []}


def _save_state(state: dict[str, Any]) -> None:
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True), "utf-8")


def _reset() -> None:
    _save_state({"reported": {}, "files": {}, "inputs": []})


def _sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def report(
    name: str,
    value: Any,
    *,
    unit: Optional[str] = None,
    n: Optional[int] = None,
    ci: Optional[Tuple[float, float]] = None,
    ci_level: float = 0.95,
    p: Optional[float] = None,
    method: Optional[str] = None,
) -> None:
    state = _load_state()
    py_val = _to_py(value)
    num = (
        float(py_val)
        if isinstance(py_val, (int, float)) and not isinstance(py_val, bool) and math.isfinite(py_val)
        else None
    )
    ci_py = [float(_to_py(x)) for x in ci] if ci is not None else None
    n_py = int(_to_py(n)) if n is not None else None
    p_py = float(_to_py(p)) if p is not None else None
    state["reported"][name] = {
        "raw": repr(py_val),
        "value": num,
        "unit": unit,
        "n": n_py,
        "ci": ci_py,
        "ci_level": float(_to_py(ci_level)),
        "p": p_py,
        "method": method,
    }
    _save_state(state)


def save(path: str, *, title: str = "", caption: str = "") -> str:
    p = pathlib.Path(path)
    digest = _sha256_file(p) if p.is_file() else ""
    state = _load_state()
    state["files"][path] = {"sha256": digest, "title": title, "caption": caption}
    _save_state(state)
    return f"av_{digest[:12]}" if digest else "av_missing"


def figure(fig: Any, path: str, *, caption: str = "", dpi: int = 200) -> str:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(fig, "savefig"):
        fig.savefig(p, dpi=dpi)
    return save(path, caption=caption)


def table(df: Any, path: str, *, caption: str = "", index: bool = False) -> str:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(df, "to_csv"):
        df.to_csv(p, index=index)
    return save(path, caption=caption)


def load(ref: str) -> str:
    return str(ref)


def input(path: str) -> str:
    state = _load_state()
    if path not in state["inputs"]:
        state["inputs"].append(path)
        _save_state(state)
    return str(path)


def progress(done: float, note: str = "") -> None:
    print(f"[progress] {done:.0%} {note}".strip())


def _recorded(method: str, key: str) -> Any:
    f = _RECORDED_DIR / f"{method}.json"
    if f.is_file():
        data = json.loads(f.read_text("utf-8"))
        if key in data:
            return data[key]
    raise RuntimeError(f"Offline stand-in: osd.{method}() has no recorded response for {key!r}")


def tool(name: str, args: dict[str, Any]) -> Any:
    return _recorded("tool", name)


def llm(prompt: str, *, schema: Optional[dict[str, Any]] = None, max_tokens: int = 1024) -> Any:
    return _recorded("llm", hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16])


def ask(question: str, options: Sequence[str] = ()) -> str:
    return str(_recorded("ask", hashlib.sha256(question.encode("utf-8")).hexdigest()[:16]))


def submit(
    script: str,
    *,
    host: str,
    lang: str = "bash",
    resources: Optional[dict[str, Any]] = None,
    inputs: Sequence[str] = (),
) -> str:
    return str(_recorded("submit", hashlib.sha256(f"{host}:{script}".encode("utf-8")).hexdigest()[:16]))


def job(job_id: str, *, wait_s: float = 0) -> dict[str, Any]:
    return dict(_recorded("job", job_id))
'''


def render_osd_r() -> str:
    """Offline R stand-in providing the same 12 methods and persisting results for verify.py."""
    return '''# Offline osd stand-in exported by OpenSciDesk (12 CellHostBridge methods).
.osd_resolve_state_file <- function() {
  env_path <- Sys.getenv("OSD_RESULTS_FILE", unset = "")
  if (nzchar(env_path)) {
    return(normalizePath(env_path, mustWork = FALSE))
  }
  base_dir <- if (exists("script_dir", inherits = TRUE)) get("script_dir", inherits = TRUE) else getwd()
  work_dir <- normalizePath(file.path(base_dir, "..", "work"), mustWork = FALSE)
  target_dir <- if (dir.exists(work_dir)) work_dir else base_dir
  normalizePath(file.path(target_dir, ".osd_run_results.json"), mustWork = FALSE)
}

.osd_state_file <- .osd_resolve_state_file()
.osd_state <- new.env(parent = emptyenv())
.osd_state$reported <- list()
.osd_state$files <- list()
.osd_state$inputs <- character()

.osd_json_escape <- function(s) {
  s <- gsub("\\\\", "\\\\\\\\", as.character(s))
  s <- gsub('"', '\\\\"', s, fixed = TRUE)
  s <- gsub("\n", "\\\\n", s, fixed = TRUE)
  s <- gsub("\r", "\\\\r", s, fixed = TRUE)
  s <- gsub("\t", "\\\\t", s, fixed = TRUE)
  paste0('"', s, '"')
}

.osd_json_num <- function(v) {
  if (is.null(v) || length(v) != 1 || !is.numeric(v) || !is.finite(v)) {
    return("null")
  }
  format(v, digits = 17, trim = TRUE, scientific = FALSE)
}

.osd_flush <- function() {
  rep_names <- sort(names(.osd_state$reported))
  rep_entries <- vapply(rep_names, function(nm) {
    rec <- .osd_state$reported[[nm]]
    sprintf(
      "%s: {\"raw\": %s, \"value\": %s}",
      .osd_json_escape(nm),
      .osd_json_escape(rec$raw),
      .osd_json_num(rec$value)
    )
  }, character(1))
  file_names <- sort(names(.osd_state$files))
  file_entries <- vapply(file_names, function(fp) {
    rec <- .osd_state$files[[fp]]
    sprintf(
      "%s: {\"title\": %s, \"caption\": %s}",
      .osd_json_escape(fp),
      .osd_json_escape(rec$title),
      .osd_json_escape(rec$caption)
    )
  }, character(1))
  inp_entries <- vapply(.osd_state$inputs, .osd_json_escape, character(1))
  payload <- paste0(
    "{\n",
    '  "files": {', paste(file_entries, collapse = ", "), "},\n",
    '  "inputs": [', paste(inp_entries, collapse = ", "), "],\n",
    '  "reported": {', paste(rep_entries, collapse = ", "), "}\n",
    "}\n"
  )
  dir.create(dirname(.osd_state_file), recursive = TRUE, showWarnings = FALSE)
  writeLines(payload, con = .osd_state_file, useBytes = TRUE)
}

.osd_flush()

osd <- list(
  report = function(name, value, unit = NULL, n = NULL, ci = NULL, ci_level = 0.95, p = NULL, method = NULL) {
    num_val <- if (is.numeric(value) && length(value) == 1 && is.finite(value)) as.numeric(value) else NULL
    raw_val <- if (!is.null(num_val)) format(num_val, digits = 15, trim = TRUE) else as.character(value)[1]
    .osd_state$reported[[as.character(name)]] <- list(raw = raw_val, value = num_val)
    .osd_flush()
    message(sprintf("[osd.report] %s = %s", name, raw_val))
    invisible(value)
  },
  save = function(path, title = "", caption = "") {
    .osd_state$files[[as.character(path)]] <- list(title = title, caption = caption)
    .osd_flush()
    invisible(path)
  },
  figure = function(fig, path, caption = "", dpi = 200) {
    .osd_state$files[[as.character(path)]] <- list(title = "", caption = caption)
    .osd_flush()
    invisible(path)
  },
  table = function(df, path, caption = "", index = FALSE) {
    dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
    write.csv(df, path, row.names = isTRUE(index))
    .osd_state$files[[as.character(path)]] <- list(title = "", caption = caption)
    .osd_flush()
    invisible(path)
  },
  load = function(ref) ref,
  input = function(path) {
    p <- as.character(path)
    if (!(p %in% .osd_state$inputs)) {
      .osd_state$inputs <- c(.osd_state$inputs, p)
      .osd_flush()
    }
    p
  },
  progress = function(done, note = "") message(sprintf("[progress] %.0f%% %s", done * 100, note)),
  tool = function(name, args) stop(sprintf("Offline stand-in: osd$tool(%s) unavailable", name)),
  llm = function(prompt, schema = NULL, max_tokens = 1024) stop("Offline stand-in: osd$llm unavailable"),
  ask = function(question, options = character()) stop("Offline stand-in: osd$ask unavailable"),
  submit = function(script, host, lang = "bash", resources = NULL, inputs = character()) stop("Offline stand-in: osd$submit unavailable"),
  job = function(job_id, wait_s = 0) stop("Offline stand-in: osd$job unavailable")
)
'''


def render_verify_py() -> str:
    """Verification script comparing reproduced outputs with expected.json."""
    return '''"""Compare reproduced run outputs against expected.json."""
from __future__ import annotations

import hashlib
import json
import math
import pathlib
import sys


def main() -> int:
    code_dir = pathlib.Path(__file__).resolve().parent
    work_dir = code_dir.parent / "work"
    base_dir = work_dir if work_dir.is_dir() else code_dir
    expected = json.loads((code_dir / "expected.json").read_text("utf-8"))
    results_file = base_dir / ".osd_run_results.json"
    actual = json.loads(results_file.read_text("utf-8")) if results_file.is_file() else {"reported": {}, "files": {}}
    rel_tol = float(expected.get("rel_tol", 1e-6))
    errors: list[str] = []
    notes: list[str] = []

    for name, want in expected.get("reported", {}).items():
        got = actual.get("reported", {}).get(name)
        if got is None:
            errors.append(f"missing reported value: {name}")
            continue
        wv, gv = want.get("value"), got.get("value")
        if wv is not None and gv is not None:
            if not math.isclose(float(gv), float(wv), rel_tol=rel_tol, abs_tol=1e-12):
                errors.append(f"value mismatch for {name}: got {gv!r}, expected {wv!r}")
        elif str(got.get("raw")) != str(want.get("raw")):
            errors.append(f"raw mismatch for {name}: got {got.get('raw')!r}, expected {want.get('raw')!r}")

    for item in expected.get("files", []):
        path = base_dir / item["path"]
        if not path.is_file():
            notes.append(f"file not regenerated: {item['path']}")
            continue
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if sha != item["sha256"]:
            if item.get("kind") == "figure":
                notes.append(f"figure bytes differ (fonts/versions): {item['path']}")
            else:
                errors.append(f"hash mismatch for {item['path']}: got {sha[:12]}, expected {item['sha256'][:12]}")

    for note in notes:
        print(f"NOTE: {note}")
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("OK: reproduced within tolerance")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
