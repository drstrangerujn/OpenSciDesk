"""Full-text archive search over the OSD knowledge database.

Indexes projects (name/description/context), memories (body/evidence), frames
and their parsed message text, verbatim compaction archives, artifact code,
and historical Python/R execution transcripts. The primary path uses SQLite
FTS5 for BM25 ranking and snippets. Without FTS5 it falls back to a tokenized
LIKE scan with term-frequency scoring. Either way ``search_archive`` returns
``kind``-tagged results with snippet, project/frame references, timestamp and
evidence tier.

The FTS index is maintained lazily: a cheap row-count/max-id fingerprint of
the knowledge tables decides when a rebuild is needed, so CRUD writes and
re-imports are picked up without a per-query reindex.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from openscidesk.migration.evidence_memory import (
    connect_knowledge_db,
    knowledge_db_path,
)

SEARCH_KINDS: tuple[str, ...] = (
    "project",
    "memory",
    "message",
    "compaction",
    "artifact",
    "cell",
)

#: Test hook: force the no-FTS5 fallback path.
_FORCE_NO_FTS = False

_FINGERPRINT_KEY = "archive_fts_fingerprint"
_FINGERPRINT_TABLES = (
    "osd_projects",
    "osd_memories",
    "osd_frames",
    "osd_frame_messages",
    "osd_compaction_archives",
    "osd_artifacts",
    "osd_artifact_versions",
)
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def fts_available() -> bool:
    """Whether this Python's SQLite build can serve FTS5 queries."""
    if _FORCE_NO_FTS:
        return False
    try:
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE fts_probe USING fts5(x)")
        finally:
            probe.close()
        return True
    except sqlite3.Error:
        return False


def warm_archive_index(data_dir: Path | str) -> bool:
    """Pre-build or refresh the FTS5 index so the first search is instantaneous."""
    if not _archive_exists(data_dir) or not fts_available():
        return False
    with _connections(data_dir) as (conn, native):
        if not _ensure_fts_table(conn):
            return False
        _ensure_fts_index(conn, native, data_dir)
        return True


def _archive_exists(data_dir: Path | str) -> bool:
    return knowledge_db_path(data_dir).exists() or _store_path(data_dir).is_file()


def _store_path(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / "openai4s.db"


@contextmanager
def _connections(data_dir):
    with closing(connect_knowledge_db(data_dir)) as conn:
        path = _store_path(data_dir)
        if path.is_file():
            with closing(
                sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            ) as native:
                native.row_factory = sqlite3.Row
                yield conn, native
        else:
            yield conn, None


def search_archive(
    data_dir: Path | str,
    query: str,
    project_id: str | None = None,
    kind: str | None = None,
    limit: int = 20,
    *,
    workbench_scope: bool = False,
) -> list[dict]:
    """Ranked archive hits: snippet, kind, project_id, frame_id, ts, tier."""
    tokens = _tokens(query)
    if not tokens or not _archive_exists(data_dir):
        return []
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 20
    scope = "workbench_project" if workbench_scope else "project_id"
    with _connections(data_dir) as (conn, native):
        if fts_available() and _ensure_fts_table(conn):
            _ensure_fts_index(conn, native, data_dir)
            return _search_fts(conn, tokens, project_id, kind, limit, scope)
        return _search_like(
            _documents(conn, native, kind), tokens, project_id, kind, limit, scope
        )


def read_archive_entry(
    data_dir: Path | str,
    ref_id: str,
    kind: str | None = None,
    offset: int = 0,
    limit: int = 8000,
    *,
    project_id: str | None = None,
    workbench_scope: bool = False,
) -> dict:
    """Read Unicode character offsets and hash the entire unsliced UTF-8 source."""
    if kind is not None and kind not in SEARCH_KINDS:
        raise ValueError("unknown archive kind")
    if offset < 0 or limit < 1:
        raise ValueError("offset must be nonnegative and limit positive")
    if not _archive_exists(data_dir):
        raise KeyError("archive entry not found")
    with _connections(data_dir) as (conn, native):
        scope = "workbench_project" if workbench_scope else "project_id"
        matches = (
            doc
            for doc in _documents(conn, native, kind, str(ref_id))
            if project_id is None or doc[scope] == project_id
        )
        doc = next(matches, None)
        if doc is None:
            raise KeyError("archive entry not found")
        if next(matches, None) is not None:
            raise ValueError(
                "ambiguous archive reference; specify its kind and project"
            )
    text = doc["source_text"]
    return {
        "kind": doc["kind"],
        "ref_id": doc["ref_id"],
        "project_id": doc["project_id"],
        "frame_id": doc["frame_id"],
        "text": text[offset : offset + limit],
        "offset": offset,
        "total_length": len(text),
        "truncated": offset + limit < len(text),
        "source_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


def _tokens(query: str) -> list[str]:
    return _TOKEN_RE.findall(str(query or ""))


def _ensure_fts_table(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS osd_archive_fts USING fts5("
            "text, kind UNINDEXED, ref_id UNINDEXED, project_id UNINDEXED,"
            " frame_id UNINDEXED, ts UNINDEXED, evidence_tier UNINDEXED,"
            " source UNINDEXED, workbench_project UNINDEXED)"
        )
        return True
    except sqlite3.Error:
        return False


def _table_fingerprint(conn: sqlite3.Connection) -> str:
    parts = []
    for table in _FINGERPRINT_TABLES:
        row = conn.execute(
            f"SELECT COUNT(*), COALESCE(MAX(id), 0) FROM {table}"
        ).fetchone()
        parts.append(f"{table}:{row[0]}:{row[1]}")
    memories = conn.execute(
        "SELECT COALESCE(MAX(COALESCE(updated_at, '')), '') FROM osd_memories"
    ).fetchone()
    parts.append(f"memories_updated:{memories[0]}")
    return "|".join(parts)


def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM osd_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row is not None else None


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO osd_meta(key, value) VALUES(?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _ensure_fts_index(conn, native, data_dir) -> None:
    # A writer may update stdout in-place without inserting any rows. Include
    # the WAL as well as the DB file, and refresh the two corpora independently.
    path = _store_path(data_dir)
    store_stamp = []
    for entry in (path, Path(str(path) + "-wal")):
        try:
            stat = entry.stat()
        except FileNotFoundError:
            continue
        store_stamp.append((stat.st_ino, stat.st_size, stat.st_mtime_ns))
    conn.execute("BEGIN IMMEDIATE")
    # Imports may update a row in place while retaining the same external ID
    # and timestamp. Drop the derived cache stamp in the source transaction.
    for table in _FINGERPRINT_TABLES:
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS osd_archive_update_{table} AFTER UPDATE ON {table} "
            f"BEGIN DELETE FROM osd_meta WHERE key='{_FINGERPRINT_KEY}_v2_knowledge'; END"
        )
    for source, stamp, documents in (
        ("knowledge", _table_fingerprint(conn), _knowledge_documents(conn)),
        ("store", str(store_stamp), _native_documents(native)),
    ):
        key = f"{_FINGERPRINT_KEY}_v2_{source}"
        if _meta_get(conn, key) == stamp:
            continue
        conn.execute("DELETE FROM osd_archive_fts WHERE source=?", (source,))
        conn.executemany(
            "INSERT INTO osd_archive_fts(text, kind, ref_id, project_id, frame_id, "
            "ts, evidence_tier, workbench_project, source) VALUES(:text, :kind, :ref_id, "
            ":project_id, :frame_id, :ts, :evidence_tier, :workbench_project, :source)",
            (dict(doc, source=source) for doc in documents),
        )
        _meta_set(conn, key, stamp)
    conn.commit()


def _search_fts(
    conn: sqlite3.Connection,
    tokens: list[str],
    project_id: str | None,
    kind: str | None,
    limit: int,
    scope: str,
) -> list[dict]:
    rows = _fts_query(
        conn, " AND ".join(map(_fts_token, tokens)), project_id, kind, limit, scope
    )
    if not rows and len(tokens) > 1:
        rows = _fts_query(
            conn, " OR ".join(map(_fts_token, tokens)), project_id, kind, limit, scope
        )
    return [
        {
            "kind": row["kind"],
            "ref_id": row["ref_id"],
            "project_id": row["project_id"],
            "frame_id": row["frame_id"],
            "timestamp": row["ts"],
            "evidence_tier": row["evidence_tier"],
            "snippet": row["snip"],
            "score": round(-float(row["rank_score"] or 0.0), 4),
        }
        for row in rows
    ]


def _fts_query(
    conn: sqlite3.Connection,
    match_expr: str,
    project_id: str | None,
    kind: str | None,
    limit: int,
    scope: str,
) -> list[sqlite3.Row]:
    clauses = ["osd_archive_fts MATCH ?"]
    params: list[object] = [match_expr]
    if kind is not None:
        clauses.append("kind = ?")
        params.append(kind)
    if project_id is not None:
        clauses.append(f"{scope} = ?")
        params.append(project_id)
    params.append(limit)
    return conn.execute(
        "SELECT kind, ref_id, project_id, frame_id, ts, evidence_tier,"
        " snippet(osd_archive_fts, 0, '[', ']', ' … ', 18) AS snip,"
        " bm25(osd_archive_fts) AS rank_score"
        f" FROM osd_archive_fts WHERE {' AND '.join(clauses)} ORDER BY rank_score LIMIT ?",
        params,
    ).fetchall()


def _fts_token(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


def _search_like(
    documents,
    tokens: list[str],
    project_id: str | None,
    kind: str | None,
    limit: int,
    scope: str,
) -> list[dict]:
    lowered = [token.lower() for token in tokens]
    phrase = " ".join(lowered)
    hits = []
    for doc in documents:
        if kind is not None and doc["kind"] != kind:
            continue
        if project_id is not None and doc[scope] != project_id:
            continue
        text = doc["text"].lower()
        score = sum(text.count(token) for token in lowered)
        if not score:
            continue
        if phrase and phrase in text:
            score *= 2
        hits.append(_result(doc, _snippet(doc["text"], lowered), float(score)))
    hits.sort(key=lambda hit: hit["score"], reverse=True)
    return hits[:limit]


def _result(doc: dict, snippet: str, score: float) -> dict:
    return {
        "kind": doc["kind"],
        "ref_id": doc["ref_id"],
        "project_id": doc["project_id"],
        "frame_id": doc["frame_id"],
        "timestamp": doc["ts"],
        "evidence_tier": doc["evidence_tier"],
        "snippet": snippet,
        "score": round(score, 4),
    }


def _snippet(text: str, lowered_tokens: list[str], width: int = 160) -> str:
    position = -1
    for token in lowered_tokens:
        position = text.lower().find(token)
        if position >= 0:
            break
    if position < 0:
        return text[:width]
    start = max(0, position - 40)
    end = min(len(text), start + width)
    prefix = " … " if start > 0 else ""
    suffix = " … " if end < len(text) else ""
    return prefix + text[start:end].strip() + suffix


def _joined(*parts: object) -> str:
    return "\n".join(str(part) for part in parts if part is not None and part != "")


# Queries project a stable source text separately from searchable context.
# Joining on the import origin as well as the ID keeps foreign imports apart.
_KNOWLEDGE_ROWS = (
    (
        "project",
        """SELECT 'osd:project:' || id AS entry_ref, source_id AS ref_id,
        source_origin, source_id AS project_id,
        NULL AS frame_id, COALESCE(updated_at, created_at) AS ts, name, description, context
        FROM osd_projects""",
        ("name", "description", "context"),
    ),
    (
        "memory",
        """SELECT 'osd:memory:' || id AS entry_ref, COALESCE(source_id, CAST(id AS TEXT)) AS ref_id, source_origin,
        project_id, frame_id, updated_at AS ts, body, evidence, evidence_tier
        FROM osd_memories""",
        ("body", "evidence"),
    ),
    (
        "message",
        """SELECT 'osd:frame:' || id AS entry_ref, 'frame:' || source_id AS ref_id, source_origin, project_id,
        source_id AS frame_id, COALESCE(updated_at, created_at) AS ts, name, task_summary
        FROM osd_frames""",
        ("name", "task_summary"),
    ),
    (
        "message",
        """SELECT 'osd:message:' || m.id AS entry_ref, m.source_id AS ref_id, m.source_origin, f.project_id,
        m.frame_id, COALESCE(f.updated_at, f.created_at) AS ts, m.msg_json
        FROM osd_frame_messages m LEFT JOIN osd_frames f
        ON f.source_id=m.frame_id AND f.source_origin=m.source_origin""",
        ("msg_json",),
    ),
    (
        "compaction",
        """SELECT 'osd:compaction:' || c.id AS entry_ref, c.source_id AS ref_id, c.source_origin, f.project_id,
        c.frame_id, c.created_at AS ts, c.summary, c.messages
        FROM osd_compaction_archives c LEFT JOIN osd_frames f
        ON f.source_id=c.frame_id AND f.source_origin=c.source_origin""",
        ("summary", "messages"),
    ),
    (
        "artifact",
        """SELECT 'osd:artifact:' || a.id AS entry_ref, a.source_id AS ref_id, a.source_origin, a.project_id, a.frame_id,
        a.created_at AS ts, a.filename, v.code
        FROM osd_artifacts a LEFT JOIN (
            SELECT source_origin, artifact_id, group_concat(part, char(10)) AS code
            FROM (SELECT source_origin, artifact_id,
                    CASE WHEN COALESCE(code_description, '') = '' THEN NULLIF(extracted_code, '')
                         WHEN COALESCE(extracted_code, '') = '' THEN code_description
                         ELSE code_description || char(10) || extracted_code END AS part
                  FROM osd_artifact_versions ORDER BY version_number, id)
            GROUP BY source_origin, artifact_id
        ) v ON v.source_origin=a.source_origin AND v.artifact_id=a.source_id""",
        ("filename", "code"),
    ),
)


def _read_rows(conn, query, ref_id, *, imported=False):
    if ref_id is None:
        return conn.execute(query)
    # Older clients retain source IDs. New hits name the local immutable row,
    # which stays unique when independent imports reuse the same external ID.
    key = "entry_ref" if imported and ref_id.startswith("osd:") else "ref_id"
    return conn.execute(f"SELECT * FROM ({query}) WHERE {key}=?", (ref_id,))


def _knowledge_documents(conn, kind=None, ref_id=None):
    for row_kind, query, fields in _KNOWLEDGE_ROWS:
        if kind is not None and kind != row_kind:
            continue
        for row in _read_rows(conn, query, ref_id, imported=True):
            doc = dict(row)
            text = _joined(*(doc[field] for field in fields))
            source = text
            if "msg_json" in doc:
                source = doc["msg_json"]
                text = _message_text(source)
            elif "messages" in doc:
                source = (
                    doc["messages"] if doc["messages"] is not None else doc["summary"]
                )
            elif "body" in doc:
                source = doc["body"]
            project = doc["project_id"]
            imported = doc["source_origin"].startswith("operon-sqlite:")
            workbench_project = f"operon_{project}" if imported and project else project
            if ("msg_json" in doc or "messages" in doc) and _has_private_messages(
                source
            ):
                workbench_project = None
            if text:
                yield dict(
                    kind=row_kind,
                    ref_id=ref_id or doc["entry_ref"],
                    text=text,
                    source_text=source,
                    project_id=project,
                    frame_id=doc["frame_id"],
                    ts=doc["ts"],
                    evidence_tier=doc.get("evidence_tier"),
                    workbench_project=workbench_project,
                )


def _native_documents(conn, kind=None, ref_id=None):
    if conn is None or kind not in (None, "cell", "compaction"):
        return
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    frame_columns = {r[1] for r in conn.execute("PRAGMA table_info(frames)")}
    for table in ("execution_log", "cells", "execution_cells", "compaction_archives"):
        is_archive = table == "compaction_archives"
        row_kind = "compaction" if is_archive else "cell"
        if table not in tables or kind not in (None, row_kind):
            continue
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}

        # All SQL identifiers originate from these fixed, known column names.
        def col(*names):
            return next((f'r."{name}"' for name in names if name in columns), "NULL")

        ident = (
            col("archive_id", "id")
            if is_archive
            else col("producing_cell_id", "cell_id", "id")
        )
        if ident == "NULL":
            continue
        frame = col("frame_id", "root_frame_id", "session_id")
        project = col("project_id")
        join = ""
        if frame != "NULL" and {"frame_id", "project_id"} <= frame_columns:
            join = f" LEFT JOIN frames f ON f.frame_id={frame}"
            project = f"COALESCE({project}, f.project_id)"
        conditions = []
        if not is_archive:
            if "language" in columns:
                conditions.append(
                    "lower(COALESCE(r.language, 'python')) IN ('python','py','r')"
                )
            if "visibility" in columns:
                conditions.append("r.visibility IN ('scientific', 'scratch')")
        predicates = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        if is_archive:
            fields = [col("compacted", "messages"), col("summary")]
        else:
            fields = [
                col("code", "source", "input"),
                col("stdout", "output"),
                col("stderr"),
                col("error"),
            ]
        values = ", ".join(f"{field} AS part{i}" for i, field in enumerate(fields))
        ts = col("created_at", "timestamp")
        query = (
            f"SELECT CAST({ident} AS TEXT) AS ref_id, {project} AS project_id, "
            f"{frame} AS frame_id, {ts} AS ts, {values} FROM {table} r{join}{predicates}"
        )
        for row in _read_rows(conn, query, ref_id):
            parts = [row[f"part{i}"] for i in range(len(fields))]
            text = _joined(*parts)
            if text:
                yield dict(
                    kind=row_kind,
                    ref_id=row["ref_id"],
                    project_id=row["project_id"],
                    workbench_project=(
                        None
                        if is_archive and _has_private_messages(parts[0])
                        else row["project_id"]
                    ),
                    frame_id=row["frame_id"],
                    ts=row["ts"],
                    text=text,
                    source_text=parts[0]
                    if is_archive and parts[0] is not None
                    else text,
                    evidence_tier=None,
                )


def _documents(conn, native, kind=None, ref_id=None):
    yield from _knowledge_documents(conn, kind, ref_id)
    yield from _native_documents(native, kind, ref_id)


def _has_private_messages(source) -> bool:
    """Native retrieval cannot disclose provider-private message envelopes.

    Keep the original row byte-exact for archival reads. Withhold the whole
    envelope from the agent when redacting it would change those bytes.
    """
    if not isinstance(source, str) or not source.lstrip().startswith(("[", "{")):
        return False
    try:
        stack = [json.loads(source)]
    except ValueError:
        return False
    except RecursionError:
        return True
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            if node.get("role") in ("system", "developer") or node.get("type") in (
                "reasoning",
                "thinking",
                "redacted_thinking",
            ):
                return True
            if any(
                node.get(key) for key in ("reasoning_content", "reasoning", "thinking")
            ):
                return True
            stack.extend(node.values())
    return False


def _message_text(msg_json: object) -> str:
    """All text carried by one ``frame_messages.msg_json`` payload."""
    if msg_json is None or str(msg_json) == "":
        return ""
    raw = str(msg_json)
    try:
        obj = json.loads(raw)
    except ValueError:
        return raw
    parts: list[str] = []
    budget = 200_000

    def walk(node: object, depth: int) -> None:
        nonlocal budget
        if depth > 6 or budget <= 0:
            return
        if isinstance(node, str):
            parts.append(node)
            budget -= len(node)
        elif isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
        elif isinstance(node, dict):
            role = node.get("role")
            if isinstance(role, str):
                parts.append(f"[{role}]")
            for key, value in node.items():
                if key != "role":
                    walk(value, depth + 1)

    walk(obj, 0)
    return "\n".join(parts)
