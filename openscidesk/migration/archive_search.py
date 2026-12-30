"""Full-text archive search over the OSD knowledge database.

Indexes projects (name/description/context), memories (body/evidence), frames
and their parsed message text, verbatim compaction archives, artifact code,
and historical Python/R execution transcripts. The primary path uses SQLite
FTS5 for BM25 ranking and extracts snippets from the display text. Without
FTS5 it falls back to a tokenized LIKE scan with term-frequency scoring. Either
way ``search_archive`` returns
``kind``-tagged results with snippet, project/frame references, timestamp and
evidence tier.

``search_archive`` and ``read_archive_entry`` are strictly read-only: both
databases are opened with ``mode=ro`` and neither query ever creates a table,
runs ``BEGIN IMMEDIATE``, writes a row, or touches the FTS index. The FTS
index is refreshed only by ``warm_archive_index`` / ``sync_archive_index``,
which open the knowledge database for writing on purpose. A search first
checks, read-only, whether the stored index is present and describes the
current rows; when it is missing or stale the query falls back to the pure
in-memory LIKE scan instead of rebuilding while another reader holds the file.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import NamedTuple

from openscidesk.migration.cjk_fts import cjk_index_text, cjk_query_groups
from openscidesk.migration.evidence_memory import (
    _open_read_only,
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
_ARCHIVE_FTS_VERSION = "cjk_bigram_v4_contentless"
#: v4 hashes ordered native row/project pairs and adds memory scope gating.
_FINGERPRINT_VERSION = "v4"
_FINGERPRINT_TABLES = (
    "osd_projects",
    "osd_memories",
    "osd_frames",
    "osd_frame_messages",
    "osd_compaction_archives",
    "osd_artifacts",
    "osd_artifact_versions",
)
#: Native tables whose row counts and max rowid stand in for an mtime stamp.
_NATIVE_FINGERPRINT_TABLES = (
    "execution_log",
    "cells",
    "execution_cells",
    "compaction_archives",
    "frames",
)
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_BASE64_RE = re.compile(
    r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]{128,}"
    r"|(?<![A-Za-z0-9+/=])[A-Za-z0-9+/=]{128,}",
    re.IGNORECASE | re.ASCII,
)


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


def warm_archive_index(data_dir: Path | str, *, force_rebuild: bool = False) -> bool:
    """Pre-build or refresh the FTS5 index so the first search is instantaneous."""
    return sync_archive_index(data_dir, force_rebuild=force_rebuild)


def sync_archive_index(data_dir: Path | str, *, force_rebuild: bool = False) -> bool:
    """Explicitly refresh the FTS5 index on a writable knowledge connection.

    This is the only path that writes: it opens ``osd_knowledge.db`` for
    writing (creating it when absent) and keeps the native store read-only.
    """
    if not _archive_exists(data_dir) or not fts_available():
        return False
    with _connections(data_dir, read_only=False) as (conn, native):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if native is not None:
                native.execute("BEGIN")
            _ensure_fts_index(conn, native, force_rebuild=force_rebuild)
    return True


def _archive_exists(data_dir: Path | str) -> bool:
    return knowledge_db_path(data_dir).exists() or _store_path(data_dir).is_file()


def _store_path(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / "openai4s.db"


@contextmanager
def _connections(data_dir, *, read_only: bool = True):
    """Yield ``(knowledge, native)``; both read-only unless explicitly writing.

    With ``read_only=True`` a missing ``osd_knowledge.db`` yields ``conn=None``
    instead of creating an empty database, and neither file is ever mutated.
    """
    knowledge_path = knowledge_db_path(data_dir)
    native_path = _store_path(data_dir)
    if read_only:
        conn = _open_read_only(knowledge_path) if knowledge_path.is_file() else None
        try:
            native = _open_read_only(native_path) if native_path.is_file() else None
            try:
                yield conn, native
            finally:
                if native is not None:
                    native.close()
        finally:
            if conn is not None:
                conn.close()
        return

    with closing(connect_knowledge_db(data_dir)) as conn:
        native = _open_read_only(native_path) if native_path.is_file() else None
        try:
            yield conn, native
        finally:
            if native is not None:
                native.close()


def search_archive(
    data_dir: Path | str,
    query: str,
    project_id: str | None = None,
    kind: str | None = None,
    limit: int = 20,
    *,
    workbench_scope: bool = False,
    include_profile: bool = True,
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
    with _connections(data_dir, read_only=True) as (conn, native):
        if conn is not None:
            conn.execute("BEGIN")
        if native is not None:
            native.execute("BEGIN")
        if _fts_ready(conn, native):
            return _search_fts(
                conn,
                native,
                query,
                tokens,
                project_id,
                kind,
                limit,
                scope,
                include_profile=include_profile,
            )
        scan = _Scan(
            tokens=tuple(token.lower() for token in tokens),
            projects=_source_projects(project_id, scope),
        )
        return _search_like(
            _documents(conn, native, kind, scan=scan),
            tokens,
            project_id,
            kind,
            limit,
            scope,
            include_profile=include_profile,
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
    include_profile: bool = True,
) -> dict:
    """Read Unicode character offsets and hash the entire unsliced UTF-8 source."""
    if kind is not None and kind not in SEARCH_KINDS:
        raise ValueError("unknown archive kind")
    if offset < 0 or limit < 1:
        raise ValueError("offset must be nonnegative and limit positive")
    if not _archive_exists(data_dir):
        raise KeyError("archive entry not found")
    with _connections(data_dir, read_only=True) as (conn, native):
        scope = "workbench_project" if workbench_scope else "project_id"
        matches = (
            doc
            for doc in _documents(conn, native, kind, str(ref_id))
            if (include_profile or doc.get("scope") != "profile")
            and (project_id is None or doc[scope] == project_id)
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


class _Scan(NamedTuple):
    """What a full scan may skip early. ``_search_like`` still decides."""

    #: Lower-cased query tokens; a document needs at least one.
    tokens: tuple[str, ...]
    #: Source project IDs that can match, or ``None`` for every project.
    projects: tuple[str, ...] | None


def _source_projects(project_id: str | None, scope: str) -> tuple[str, ...] | None:
    if project_id is None:
        return None
    if scope == "workbench_project" and str(project_id).startswith("operon_"):
        return (project_id, str(project_id)[len("operon_") :])
    return (project_id, project_id)


def _tokens(query: str) -> list[str]:
    return _TOKEN_RE.findall(str(query or ""))


def _compact_indexable_text(text: str) -> str:
    return _BASE64_RE.sub("[base64 omitted]", text)[:120_000]


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _fts_state(conn: sqlite3.Connection | None) -> bool:
    """Read-only: is an archive index present and non-empty?

    The contentless FTS table carries no queryable content table, so existence
    and non-emptiness are proved from the metadata sidecar that pairs every
    indexed row with its source reference.
    """
    if conn is None:
        return False
    tables = _tables(conn)
    if "osd_archive_fts" not in tables or "osd_archive_meta" not in tables:
        return False
    try:
        row = conn.execute("SELECT COUNT(*) FROM osd_archive_meta").fetchone()
    except sqlite3.Error:
        return False
    return bool(row[0])


def _table_fingerprint(conn: sqlite3.Connection | None) -> str:
    """Row statistics for the knowledge rows, read without any file metadata."""
    parts = []
    available = _tables(conn) if conn is not None else set()
    for table in _FINGERPRINT_TABLES:
        if table not in available:
            parts.append(f"{table}:-:-")
            continue
        row = conn.execute(
            f"SELECT COUNT(*), COALESCE(MAX(id), 0) FROM {table}"
        ).fetchone()
        parts.append(f"{table}:{row[0]}:{row[1]}")
    if "osd_memories" in available:
        row = conn.execute(
            "SELECT COALESCE(MAX(COALESCE(updated_at, '')), '') FROM osd_memories"
        ).fetchone()
        parts.append(f"memories_updated:{row[0]}")
    return "|".join(parts)


def _native_fingerprint(conn: sqlite3.Connection | None) -> str:
    """Row counts and max rowid of the native store, in place of an mtime.

    A writer can update ``stdout`` without inserting a row, so the count and
    max id alone would miss it; the store fingerprint therefore also folds in
    the ``frames``/``compaction_archives`` ids the writer bumps on replacement.
    """
    if conn is None:
        return ""
    available = _tables(conn)
    parts = []
    for table in _NATIVE_FINGERPRINT_TABLES:
        if table not in available:
            continue
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        key = next(
            (name for name in ("id", "rowid") if name in columns),
            "rowid",
        )
        try:
            row = conn.execute(
                f"SELECT COUNT(*), COALESCE(MAX({key}), 0) FROM {table}"
            ).fetchone()
            if "project_id" in columns:
                id_expr = (
                    "frame_id"
                    if table == "frames" and "frame_id" in columns
                    else (
                        next(
                            (
                                col
                                for col in ("archive_id", "producing_cell_id", "cell_id", "id")
                                if col in columns
                            ),
                            key,
                        )
                    )
                )
                digest = hashlib.sha256()
                for row_id, pid in conn.execute(
                    f"SELECT {id_expr}, COALESCE(project_id, '') FROM {table} ORDER BY {id_expr}"
                ):
                    digest.update(
                        f"{row_id}\0{pid}\n".encode("utf-8", "surrogatepass")
                    )
                parts.append(f"{table}:{row[0]}:{row[1]}:{digest.hexdigest()[:16]}")
                continue
        except sqlite3.Error:
            continue
        parts.append(f"{table}:" + ":".join(str(v) for v in row))
    return "|".join(parts)


def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    if "osd_meta" not in _tables(conn):
        return None
    row = conn.execute("SELECT value FROM osd_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row is not None else None


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO osd_meta(key, value) VALUES(?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _knowledge_key() -> str:
    return f"{_FINGERPRINT_KEY}_{_FINGERPRINT_VERSION}_knowledge"


def _native_key() -> str:
    return f"{_FINGERPRINT_KEY}_{_FINGERPRINT_VERSION}_store"


def _native_fingerprint_matches(
    conn: sqlite3.Connection | None, expected: str | None
) -> bool:
    """Compare row counts and max ids first; hash project_id rows only on match."""
    if conn is None:
        return expected == ""
    if expected is None:
        return False
    expected_parts = expected.split("|") if expected else []
    available = _tables(conn)
    observed_counts: list[tuple[str, int, Any]] = []
    for table in _NATIVE_FINGERPRINT_TABLES:
        if table not in available:
            continue
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        key = next(
            (name for name in ("id", "rowid") if name in columns),
            "rowid",
        )
        try:
            row = conn.execute(
                f"SELECT COUNT(*), COALESCE(MAX({key}), 0) FROM {table}"
            ).fetchone()
        except sqlite3.Error:
            continue
        observed_counts.append((table, row[0], row[1]))
    if len(observed_counts) != len(expected_parts):
        return False
    for (table, count, max_id), part in zip(observed_counts, expected_parts):
        fields = part.split(":")
        if len(fields) not in (3, 4):
            return _native_fingerprint(conn) == expected
        if fields[0] != table or fields[1] != str(count) or fields[2] != str(max_id):
            return False
    return _native_fingerprint(conn) == expected


def _fts_ready(conn: sqlite3.Connection | None, native: sqlite3.Connection | None) -> bool:
    """Read-only freshness proof: the index exists and matches the current rows."""
    if not fts_available() or not _fts_state(conn):
        return False
    return (
        _meta_get(conn, "archive_fts_version") == _ARCHIVE_FTS_VERSION
        and _meta_get(conn, _knowledge_key()) == _table_fingerprint(conn)
        and _native_fingerprint_matches(native, _meta_get(conn, _native_key()))
    )


def _ensure_fts_index(conn: sqlite3.Connection, native, *, force_rebuild: bool) -> None:
    existing = _tables(conn)
    rebuild = (
        force_rebuild
        or _meta_get(conn, "archive_fts_version") != _ARCHIVE_FTS_VERSION
        or "osd_archive_fts" not in existing
        or "osd_archive_meta" not in existing
    )
    knowledge_stamp = _table_fingerprint(conn)
    native_stamp = _native_fingerprint(native)
    if not rebuild:
        if (
            _meta_get(conn, _knowledge_key()) == knowledge_stamp
            and _meta_get(conn, _native_key()) == native_stamp
        ):
            return
        rebuild = True
    # Contentless FTS5 refuses DELETE, so any change is a clean rebuild of the
    # virtual table plus its metadata sidecar inside the caller's transaction.
    # Dropping and recreating both keeps the operation atomic: a reader either
    # sees the previous complete index or the next complete one.
    conn.execute("DROP TABLE IF EXISTS osd_archive_fts")
    conn.execute("DROP TABLE IF EXISTS osd_archive_meta")
    conn.execute(
        "CREATE VIRTUAL TABLE osd_archive_fts USING fts5("
        "search_text, tokenize='unicode61', content='')"
    )
    conn.execute(
        "CREATE TABLE osd_archive_meta ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " kind TEXT NOT NULL,"
        " ref_id TEXT NOT NULL,"
        " project_id TEXT,"
        " frame_id TEXT,"
        " ts TEXT,"
        " evidence_tier TEXT,"
        " source TEXT NOT NULL,"
        " workbench_project TEXT,"
        " entry_ref TEXT,"
        " scope TEXT)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_osd_archive_meta_source"
        " ON osd_archive_meta(source)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_osd_archive_meta_kind_ref"
        " ON osd_archive_meta(kind, ref_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_osd_archive_meta_project"
        " ON osd_archive_meta(project_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_osd_archive_meta_workbench"
        " ON osd_archive_meta(workbench_project)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_osd_archive_meta_scope"
        " ON osd_archive_meta(scope)"
    )
    if "osd_artifact_versions" in existing:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_osd_artifact_versions_origin_art"
            " ON osd_artifact_versions(source_origin, artifact_id)"
        )
    # Imports may update a row in place while retaining the same external ID
    # and timestamp. Drop the derived cache stamp in the source transaction.
    for table in _FINGERPRINT_TABLES:
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS osd_archive_update_{table} AFTER UPDATE ON {table} "
            f"BEGIN DELETE FROM osd_meta WHERE key='{_knowledge_key()}'; END"
        )
    for source, stamp, key, documents in (
        ("knowledge", knowledge_stamp, _knowledge_key(), _knowledge_documents(conn)),
        ("store", native_stamp, _native_key(), _native_documents(native)),
    ):
        for doc in documents:
            cleaned = _compact_indexable_text(doc["text"])
            cursor = conn.execute(
                "INSERT INTO osd_archive_fts(search_text) VALUES(?)",
                (cjk_index_text(cleaned),),
            )
            conn.execute(
                "INSERT INTO osd_archive_meta(id, kind, ref_id, project_id, frame_id,"
                " ts, evidence_tier, source, workbench_project, entry_ref, scope)"
                " VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    cursor.lastrowid,
                    doc["kind"],
                    doc["ref_id"],
                    doc["project_id"],
                    doc["frame_id"],
                    doc["ts"],
                    doc["evidence_tier"],
                    source,
                    doc["workbench_project"],
                    doc["entry_ref"],
                    doc.get("scope"),
                ),
            )
        _meta_set(conn, key, stamp)
    _meta_set(conn, "archive_fts_version", _ARCHIVE_FTS_VERSION)


def _search_fts(
    conn: sqlite3.Connection,
    native: sqlite3.Connection | None,
    query: str,
    tokens: list[str],
    project_id: str | None,
    kind: str | None,
    limit: int,
    scope: str,
    *,
    include_profile: bool = True,
) -> list[dict]:
    groups = cjk_query_groups(query)
    if not groups:
        return []
    fetch_limit = min(max(limit * 4, limit + 16), 400)
    rows = _fts_query(
        conn,
        " AND ".join(groups),
        project_id,
        kind,
        fetch_limit,
        scope,
        include_profile=include_profile,
    )
    if not rows and len(groups) > 1:
        rows = _fts_query(
            conn,
            " OR ".join(groups),
            project_id,
            kind,
            fetch_limit,
            scope,
            include_profile=include_profile,
        )
    lowered_tokens = [token.lower() for token in tokens]
    results: list[dict] = []
    for row in rows:
        # The contentless index stores no text. Only matched rows are re-read
        # from their authoritative source by primary key, and live scope is
        # re-checked so an in-place frame move cannot leak under its old scope.
        doc = _source_document(conn, native, row["entry_ref"], row["kind"])
        if doc is None:
            continue
        if not include_profile and doc.get("scope") == "profile":
            continue
        if project_id is not None and doc.get(scope) != project_id:
            continue
        display = _compact_indexable_text(doc["text"])
        if not display:
            continue
        results.append(
            {
                "kind": row["kind"],
                "ref_id": row["ref_id"],
                "project_id": doc["project_id"],
                "frame_id": doc["frame_id"],
                "timestamp": doc["ts"] if doc.get("ts") is not None else row["ts"],
                "evidence_tier": row["evidence_tier"],
                "snippet": _snippet(display, lowered_tokens),
                "score": round(-float(row["rank_score"] or 0.0), 4),
            }
        )
        if len(results) >= limit:
            break
    return results


def _fts_query(
    conn: sqlite3.Connection,
    match_expr: str,
    project_id: str | None,
    kind: str | None,
    limit: int,
    scope: str,
    *,
    include_profile: bool = True,
) -> list[sqlite3.Row]:
    clauses = ["osd_archive_fts MATCH ?"]
    params: list[object] = [match_expr]
    if not include_profile:
        clauses.append("COALESCE(m.scope, '') != 'profile'")
    if kind is not None:
        clauses.append("m.kind = ?")
        params.append(kind)
    if project_id is not None:
        clauses.append(f"m.{scope} = ?")
        params.append(project_id)
    params.append(limit)
    return conn.execute(
        "SELECT m.id, m.kind, m.ref_id, m.project_id, m.frame_id, m.ts,"
        " m.evidence_tier, m.source, m.entry_ref,"
        " bm25(osd_archive_fts) AS rank_score"
        " FROM osd_archive_fts"
        " JOIN osd_archive_meta m ON m.id = osd_archive_fts.rowid"
        f" WHERE {' AND '.join(clauses)} ORDER BY rank_score LIMIT ?",
        params,
    ).fetchall()


def _search_like(
    documents,
    tokens: list[str],
    project_id: str | None,
    kind: str | None,
    limit: int,
    scope: str,
    *,
    include_profile: bool = True,
) -> list[dict]:
    lowered = [token.lower() for token in tokens]
    phrase = " ".join(lowered)
    private_matters = scope == "workbench_project" and project_id is not None
    hits: list[tuple[float, dict]] = []
    cutoff = 0.0
    for doc in documents:
        if kind is not None and doc["kind"] != kind:
            continue
        if not include_profile and doc.get("scope") == "profile":
            continue
        if project_id is not None and doc[scope] != project_id:
            continue
        text = doc["text"].lower()
        score = sum(text.count(token) for token in lowered)
        if not score:
            continue
        if phrase and phrase in text:
            score *= 2
        if score <= cutoff:
            # Equal scores keep their scan order, so this one comes too late.
            continue
        hits.append((float(score), doc))
        if len(hits) >= 4 * limit:
            # Cutting early keeps a common word from holding the whole archive.
            hits = _best_hits(hits, limit, private_matters)
            if len(hits) == limit:
                cutoff = hits[-1][0]
    return [
        _result(doc, _snippet(doc["text"], lowered), score)
        for score, doc in _best_hits(hits, limit, private_matters)
    ]


def _best_hits(hits: list[tuple[float, dict]], limit: int, private_matters: bool):
    """The first ``limit`` hits by score that may be disclosed.

    The privacy check parses a whole message envelope, so only a hit that would
    otherwise be returned gets one.
    """
    best = []
    for hit in sorted(hits, key=lambda hit: hit[0], reverse=True):
        envelope = hit[1].pop("unchecked_messages", None) if private_matters else None
        if envelope is not None and _has_private_messages(envelope):
            continue
        best.append(hit)
        if len(best) == limit:
            break
    return best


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
# Each entry is ``(prefix, kind, query, fields)``; ``prefix`` names the table in
# the ``entry_ref`` so the matched rows can be re-read by primary key later.
_KNOWLEDGE_ROWS = (
    (
        "project",
        "project",
        """SELECT 'osd:project:' || id AS entry_ref, id AS _id, source_id AS ref_id,
        source_origin, source_id AS project_id,
        NULL AS frame_id, COALESCE(updated_at, created_at) AS ts, name, description, context
        FROM osd_projects""",
        ("name", "description", "context"),
    ),
    (
        "memory",
        "memory",
        """SELECT 'osd:memory:' || id AS entry_ref, id AS _id, COALESCE(source_id, CAST(id AS TEXT)) AS ref_id, source_origin,
        project_id, frame_id, updated_at AS ts, body, evidence, evidence_tier, scope
        FROM osd_memories""",
        ("body", "evidence"),
    ),
    (
        "frame",
        "message",
        """SELECT 'osd:frame:' || id AS entry_ref, id AS _id, 'frame:' || source_id AS ref_id, source_origin, project_id,
        source_id AS frame_id, COALESCE(updated_at, created_at) AS ts, name, task_summary
        FROM osd_frames""",
        ("name", "task_summary"),
    ),
    (
        "message",
        "message",
        """SELECT 'osd:message:' || m.id AS entry_ref, m.id AS _id, m.source_id AS ref_id, m.source_origin, f.project_id,
        m.frame_id, COALESCE(f.updated_at, f.created_at) AS ts, m.msg_json
        FROM osd_frame_messages m LEFT JOIN osd_frames f
        ON f.source_id=m.frame_id AND f.source_origin=m.source_origin""",
        ("msg_json",),
    ),
    (
        "compaction",
        "compaction",
        """SELECT 'osd:compaction:' || c.id AS entry_ref, c.id AS _id, c.source_id AS ref_id, c.source_origin, f.project_id,
        c.frame_id, c.created_at AS ts, c.summary, c.messages
        FROM osd_compaction_archives c LEFT JOIN osd_frames f
        ON f.source_id=c.frame_id AND f.source_origin=c.source_origin""",
        ("summary", "messages"),
    ),
    (
        "artifact",
        "artifact",
        """SELECT 'osd:artifact:' || a.id AS entry_ref, a.id AS _id, a.source_id AS ref_id, a.source_origin, a.project_id, a.frame_id,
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

#: The artifact query joins every version of every artifact; one project's scan
#: only needs the versions of that project's artifacts.
_SCOPED_ARTIFACT_VERSIONS = """FROM osd_artifact_versions
                  WHERE (source_origin, artifact_id) IN (
                      SELECT source_origin, source_id FROM osd_artifacts
                      WHERE project_id IN (?1, ?2))
                  ORDER BY version_number, id)"""


def _scoped_knowledge_query(query: str) -> str:
    """The same rows in the same (table) order, for two source project IDs."""
    # A row without a frame has no project either. CROSS JOIN also keeps SQLite
    # reading the messages in table order, with one lookup in frames for each.
    query = query.replace("LEFT JOIN osd_frames f", "CROSS JOIN osd_frames f")
    query = query.replace(
        "FROM osd_artifact_versions ORDER BY version_number, id)",
        _SCOPED_ARTIFACT_VERSIONS,
    )
    return f"SELECT * FROM ({query}) WHERE project_id IN (?1, ?2) ORDER BY _id"


_KNOWLEDGE_BY_PREFIX = {entry[0]: entry for entry in _KNOWLEDGE_ROWS}

_KNOWLEDGE_SINGLE_QUERY = {
    "project": (
        """SELECT 'osd:project:' || id AS entry_ref, id AS _id, source_id AS ref_id,
        source_origin, source_id AS project_id,
        NULL AS frame_id, COALESCE(updated_at, created_at) AS ts, name, description, context
        FROM osd_projects WHERE id = ?""",
        "project",
        ("name", "description", "context"),
    ),
    "memory": (
        """SELECT 'osd:memory:' || id AS entry_ref, id AS _id, COALESCE(source_id, CAST(id AS TEXT)) AS ref_id, source_origin,
        project_id, frame_id, updated_at AS ts, body, evidence, evidence_tier, scope
        FROM osd_memories WHERE id = ?""",
        "memory",
        ("body", "evidence"),
    ),
    "frame": (
        """SELECT 'osd:frame:' || id AS entry_ref, id AS _id, 'frame:' || source_id AS ref_id, source_origin, project_id,
        source_id AS frame_id, COALESCE(updated_at, created_at) AS ts, name, task_summary
        FROM osd_frames WHERE id = ?""",
        "message",
        ("name", "task_summary"),
    ),
    "message": (
        """SELECT 'osd:message:' || m.id AS entry_ref, m.id AS _id, m.source_id AS ref_id, m.source_origin, f.project_id,
        m.frame_id, COALESCE(f.updated_at, f.created_at) AS ts, m.msg_json
        FROM osd_frame_messages m LEFT JOIN osd_frames f
        ON f.source_id=m.frame_id AND f.source_origin=m.source_origin WHERE m.id = ?""",
        "message",
        ("msg_json",),
    ),
    "compaction": (
        """SELECT 'osd:compaction:' || c.id AS entry_ref, c.id AS _id, c.source_id AS ref_id, c.source_origin, f.project_id,
        c.frame_id, c.created_at AS ts, c.summary, c.messages
        FROM osd_compaction_archives c LEFT JOIN osd_frames f
        ON f.source_id=c.frame_id AND f.source_origin=c.source_origin WHERE c.id = ?""",
        "compaction",
        ("summary", "messages"),
    ),
}


def _read_rows(conn, query, ref_id, *, imported=False):
    if ref_id is None:
        return conn.execute(query)
    # Older clients retain source IDs. New hits name the local immutable row,
    # which stays unique when independent imports reuse the same external ID.
    key = "entry_ref" if imported and ref_id.startswith("osd:") else "ref_id"
    return conn.execute(f"SELECT * FROM ({query}) WHERE {key}=?", (ref_id,))


def _cannot_match(raw: object, tokens: tuple[str, ...]) -> bool:
    """Whether a message envelope certainly contains no token once parsed.

    A token is a run of word characters, so it survives JSON encoding intact
    unless a character was written as a ``\\u`` escape.
    """
    if not isinstance(raw, str) or "\\u" in raw:
        return False
    lowered = raw.lower()
    return not any(token in lowered for token in tokens)


def _knowledge_doc(
    row: sqlite3.Row, row_kind: str, fields, *, scan: _Scan | None = None
):
    """Map one source row to the document shape used for indexing and snippets.

    With ``scan`` a message envelope is parsed only if it can match, and the
    check for private content is left to the caller, which needs it only for
    the hits it would return.
    """
    doc = dict(row)
    if scan is not None and "msg_json" in doc:
        if _cannot_match(doc["msg_json"], scan.tokens):
            return None
    text = _joined(*(doc[field] for field in fields))
    source = text
    if "msg_json" in doc:
        source = doc["msg_json"]
        text = _message_text(source)
    elif "messages" in doc:
        source = doc["messages"] if doc["messages"] is not None else doc["summary"]
    elif "body" in doc:
        source = doc["body"]
    mem_scope = str(doc.get("scope") or "").strip().lower() or None
    project = doc["project_id"]
    imported = doc["source_origin"].startswith("operon-sqlite:")
    workbench_project = f"operon_{project}" if imported and project else project
    if mem_scope == "profile":
        # Never expose profile memories (including poisoned legacy rows) under project scope.
        project = None
        workbench_project = None
    envelope = "msg_json" in doc or "messages" in doc
    if scan is None and envelope and _has_private_messages(source):
        workbench_project = None
    if not text:
        return None
    unchecked = {"unchecked_messages": source} if scan is not None and envelope else {}
    return dict(
        kind=row_kind,
        ref_id=doc["entry_ref"],
        entry_ref=doc["entry_ref"],
        text=text,
        source_text=source,
        project_id=project,
        frame_id=doc["frame_id"],
        ts=doc["ts"],
        evidence_tier=doc.get("evidence_tier"),
        workbench_project=workbench_project,
        scope=mem_scope,
        **unchecked,
    )


def _knowledge_documents(conn, kind=None, ref_id=None, *, scan: _Scan | None = None):
    if conn is None:
        # A missing knowledge database has no knowledge rows; the native store
        # may still answer a cell or compaction query.
        return
    for _prefix, row_kind, query, fields in _KNOWLEDGE_ROWS:
        if kind is not None and kind != row_kind:
            continue
        try:
            if scan is not None and scan.projects is not None:
                rows = conn.execute(
                    _scoped_knowledge_query(query), scan.projects
                ).fetchall()
            else:
                rows = _read_rows(conn, query, ref_id, imported=True).fetchall()
        except sqlite3.Error:
            # A partially initialized database has no rows of this kind, and a
            # read-only search must not repair it.
            continue
        for row in rows:
            doc = _knowledge_doc(row, row_kind, fields, scan=scan)
            if doc is not None:
                yield doc


def _native_table_spec(conn: sqlite3.Connection, table: str):
    """Resolve one native source table into its row query and kind, or ``None``."""
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if table not in tables:
        return None
    is_archive = table == "compaction_archives"
    row_kind = "compaction" if is_archive else "cell"
    table_info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    columns = {row[1] for row in table_info}
    col_types = {row[1]: str(row[2] or "").upper() for row in table_info}
    frame_columns = (
        {r[1] for r in conn.execute("PRAGMA table_info(frames)")}
        if "frames" in tables
        else set()
    )

    # All SQL identifiers originate from these fixed, known column names.
    def col_name(*names):
        return next((name for name in names if name in columns), None)

    def col(*names):
        name = col_name(*names)
        return f'r."{name}"' if name else "NULL"

    ident_name = (
        col_name("archive_id", "id")
        if is_archive
        else col_name("producing_cell_id", "cell_id", "id")
    )
    if ident_name is None:
        return None
    ident = f'r."{ident_name}"'
    ident_is_int = "INT" in col_types.get(ident_name, "")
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
    select_from = (
        f"SELECT CAST({ident} AS TEXT) AS ref_id, {project} AS project_id, "
        f"{frame} AS frame_id, {ts} AS ts, {values} FROM {table} r{join}"
    )
    query = f"{select_from}{predicates}"
    single_predicates = " WHERE " + " AND ".join([*conditions, f"{ident} = ?"])
    single_query = f"{select_from}{single_predicates}"
    return dict(
        query=query,
        single_query=single_query,
        scoped_query=(
            f"{select_from} WHERE "
            + " AND ".join([*conditions, f"{project} IN (?1, ?2)"])
            + " ORDER BY r.rowid"
        ),
        ident_is_int=ident_is_int,
        fields=fields,
        row_kind=row_kind,
        is_archive=is_archive,
        table=table,
    )


def _native_doc(row: sqlite3.Row, spec: dict, *, scan: _Scan | None = None):
    parts = [row[f"part{i}"] for i in range(len(spec["fields"]))]
    text = _joined(*parts)
    if not text:
        return None
    is_archive = spec["is_archive"]
    unchecked = (
        {"unchecked_messages": parts[0]} if scan is not None and is_archive else {}
    )
    return dict(
        kind=spec["row_kind"],
        ref_id=row["ref_id"],
        entry_ref=f"store:{spec['table']}:{row['ref_id']}",
        project_id=row["project_id"],
        workbench_project=(
            None
            if scan is None and is_archive and _has_private_messages(parts[0])
            else row["project_id"]
        ),
        frame_id=row["frame_id"],
        ts=row["ts"],
        text=text,
        source_text=parts[0] if is_archive and parts[0] is not None else text,
        evidence_tier=None,
        **unchecked,
    )


def _native_rows(conn, spec: dict, scan: _Scan | None):
    if scan is not None and scan.projects is not None:
        try:
            return conn.execute(spec["scoped_query"], scan.projects).fetchall()
        except sqlite3.Error:
            # A foreign table without a rowid: read all of it, as unscoped.
            pass
    return conn.execute(spec["query"]).fetchall()


def _native_documents(
    conn, kind=None, ref_id=None, table=None, *, scan: _Scan | None = None
):
    if conn is None or kind not in (None, "cell", "compaction"):
        return
    for name in ("execution_log", "cells", "execution_cells", "compaction_archives"):
        if table is not None and name != table:
            continue
        spec = _native_table_spec(conn, name)
        if spec is None or kind not in (None, spec["row_kind"]):
            continue
        try:
            if ref_id is not None:
                param: object = ref_id
                if spec.get("ident_is_int"):
                    if not str(ref_id).isdigit():
                        continue
                    param = int(ref_id)
                rows = conn.execute(spec["single_query"], (param,)).fetchall()
            else:
                rows = _native_rows(conn, spec, scan)
        except sqlite3.Error:
            continue
        for row in rows:
            doc = _native_doc(row, spec, scan=scan)
            if doc is not None:
                yield doc


def _artifact_document_by_id(conn: sqlite3.Connection, artifact_pk: int):
    row = conn.execute(
        "SELECT 'osd:artifact:' || id AS entry_ref, id AS _id, source_id AS ref_id,"
        " source_origin, project_id, frame_id, created_at AS ts, filename"
        " FROM osd_artifacts WHERE id = ?",
        (artifact_pk,),
    ).fetchone()
    if row is None:
        return None
    parts: list[str] = []
    try:
        versions = conn.execute(
            "SELECT code_description, extracted_code FROM osd_artifact_versions"
            " WHERE source_origin = ? AND artifact_id = ? ORDER BY version_number, id",
            (row["source_origin"], row["ref_id"]),
        ).fetchall()
        for ver in versions:
            desc = ver["code_description"] or ""
            code = ver["extracted_code"] or ""
            if desc and code:
                parts.append(f"{desc}\n{code}")
            elif desc or code:
                parts.append(desc or code)
    except sqlite3.Error:
        pass
    joined_code = "\n".join(parts) if parts else None
    synthetic = {
        "entry_ref": row["entry_ref"],
        "_id": row["_id"],
        "ref_id": row["ref_id"],
        "source_origin": row["source_origin"],
        "project_id": row["project_id"],
        "frame_id": row["frame_id"],
        "ts": row["ts"],
        "filename": row["filename"],
        "code": joined_code,
    }
    return _knowledge_doc(synthetic, "artifact", ("filename", "code"))


def _source_document(conn, native, entry_ref, kind):
    """Re-read one indexed row's authoritative text by its exact entry reference.

    This is the only place a snippet's source text is fetched, and it is driven
    by a primary-key/reference lookup for a row already selected by the index —
    never a scan over the whole archive.
    """
    if not isinstance(entry_ref, str):
        return None
    if entry_ref.startswith("store:"):
        if native is None:
            return None
        parts = entry_ref.split(":", 2)
        if len(parts) != 3:
            return None
        _, table, ident = parts
        return next(
            _native_documents(native, kind=kind, ref_id=ident, table=table), None
        )
    if entry_ref.startswith("osd:"):
        if conn is None:
            return None
        parts = entry_ref.split(":", 2)
        if len(parts) != 3:
            return None
        _, prefix, ident = parts
        if not ident.isdigit():
            return None
        if prefix == "artifact":
            try:
                return _artifact_document_by_id(conn, int(ident))
            except sqlite3.Error:
                return None
        spec = _KNOWLEDGE_SINGLE_QUERY.get(prefix)
        if spec is None:
            return None
        single_query, row_kind, fields = spec
        try:
            row = conn.execute(single_query, (int(ident),)).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        return _knowledge_doc(row, row_kind, fields)
    return None


def _documents(conn, native, kind=None, ref_id=None, *, scan: _Scan | None = None):
    yield from _knowledge_documents(conn, kind, ref_id, scan=scan)
    yield from _native_documents(native, kind, ref_id, scan=scan)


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
