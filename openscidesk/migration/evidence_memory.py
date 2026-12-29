"""4-tier evidence-tagged memory stored in ``<data_dir>/osd_knowledge.db``.

The knowledge database is the single local store shared by the lossless
``operon-cli.db`` importer (:mod:`openscidesk.migration.operon_importer`),
this CRUD layer, and the archive search index
(:mod:`openscidesk.migration.archive_search`). Every memory carries one of
four evidence tiers, in descending order of trust:

- ``stated``: explicit user requirements and decisions (highest recall priority)
- ``observed``: verified code/data execution outputs
- ``inferred``: synthesis across observations
- ``hypothesis``: untested scientific hypotheses (never presented as fact)

Instances are cheap, one per request/thread: every method opens its own
short-lived WAL connection, so no instance is shared across threads.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from openscidesk.migration.cjk_fts import cjk_index_text, cjk_match_expression

KNOWLEDGE_DB_NAME = "osd_knowledge.db"
_MEMORY_FTS_VERSION = "cjk_bigram_v2"

MEMORY_SCOPES = ("profile", "project", "artifact", "frame")

EVIDENCE_TIERS: tuple[str, ...] = ("stated", "observed", "inferred", "hypothesis")

#: Tiers surfaced by ``format_project_memory_prompt``, highest priority first.
#: Hypotheses are deliberately excluded so untested ideas never read as
#: established fact inside a prompt; they remain available through the API.
PROMPT_TIERS: tuple[tuple[str, str], ...] = (
    ("stated", "STATED"),
    ("observed", "OBSERVED"),
    ("inferred", "INFERRED"),
)

_SCHEMA = """\
CREATE TABLE IF NOT EXISTS osd_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS osd_projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL,
    source_id TEXT NOT NULL,
    name TEXT,
    description TEXT,
    context TEXT,
    created_at TEXT,
    updated_at TEXT,
    archived_at TEXT,
    content_hash TEXT,
    UNIQUE(source_origin, source_id)
);
CREATE TABLE IF NOT EXISTS osd_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL DEFAULT 'local',
    source_id TEXT,
    project_id TEXT,
    artifact_id TEXT,
    frame_id TEXT,
    source_frame_id TEXT,
    scope TEXT NOT NULL DEFAULT 'project',
    evidence_refs TEXT,
    store_memory_id TEXT,
    body TEXT NOT NULL,
    category TEXT,
    origin TEXT,
    evidence TEXT,
    evidence_tier TEXT,
    superseded_by TEXT,
    superseded_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    content_hash TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_osd_memories_source
    ON osd_memories(source_origin, source_id) WHERE source_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_osd_memories_project ON osd_memories(project_id);
CREATE TABLE IF NOT EXISTS osd_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL,
    source_id TEXT NOT NULL,
    parent_frame_id TEXT,
    root_frame_id TEXT,
    agent_name TEXT,
    status TEXT,
    model TEXT,
    project_id TEXT,
    name TEXT,
    conversation_type TEXT,
    task_summary TEXT,
    created_at TEXT,
    updated_at TEXT,
    content_hash TEXT,
    UNIQUE(source_origin, source_id)
);
CREATE INDEX IF NOT EXISTS ix_osd_frames_project ON osd_frames(project_id);
CREATE TABLE IF NOT EXISTS osd_frame_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL,
    source_id TEXT NOT NULL,
    frame_id TEXT,
    idx INTEGER,
    msg_json TEXT,
    msg_uuid TEXT,
    content_hash TEXT,
    UNIQUE(source_origin, source_id)
);
CREATE TABLE IF NOT EXISTS osd_compaction_archives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL,
    source_id TEXT NOT NULL,
    frame_id TEXT,
    compaction_index INTEGER,
    message_count INTEGER,
    summary TEXT,
    messages TEXT,
    created_at TEXT,
    content_hash TEXT,
    UNIQUE(source_origin, source_id)
);
CREATE TABLE IF NOT EXISTS osd_artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL,
    source_id TEXT NOT NULL,
    project_id TEXT,
    root_frame_id TEXT,
    frame_id TEXT,
    filename TEXT,
    latest_version_id TEXT,
    priority INTEGER,
    created_at TEXT,
    content_hash TEXT,
    UNIQUE(source_origin, source_id)
);
CREATE TABLE IF NOT EXISTS osd_artifact_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL,
    source_id TEXT NOT NULL,
    artifact_id TEXT,
    version_number INTEGER,
    content_type TEXT,
    size_bytes INTEGER,
    checksum TEXT,
    storage_path TEXT,
    extracted_code TEXT,
    code_description TEXT,
    language TEXT,
    created_at TEXT,
    blob_path TEXT,
    blob_missing INTEGER NOT NULL DEFAULT 0,
    content_hash TEXT,
    UNIQUE(source_origin, source_id)
);
CREATE TABLE IF NOT EXISTS osd_compute_runbooks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_origin TEXT NOT NULL,
    source_id TEXT NOT NULL,
    name TEXT,
    family TEXT,
    memory_md TEXT,
    environments TEXT,
    memory_rev TEXT,
    scratch_root TEXT,
    scheduler TEXT,
    data_roots TEXT,
    content_hash TEXT,
    UNIQUE(source_origin, source_id)
);
CREATE TABLE IF NOT EXISTS osd_import_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_db TEXT NOT NULL,
    source_sha256 TEXT,
    imported_at TEXT NOT NULL,
    counts_json TEXT
);
"""

_MEMORY_COLUMNS = (
    "id",
    "source_origin",
    "source_id",
    "project_id",
    "artifact_id",
    "frame_id",
    "source_frame_id",
    "scope",
    "evidence_refs",
    "body",
    "category",
    "origin",
    "evidence",
    "evidence_tier",
    "superseded_by",
    "superseded_at",
    "created_at",
    "updated_at",
)


def default_data_dir() -> Path:
    env = os.environ.get("OPENAI4S_DATA_DIR")
    if env:
        return Path(env).expanduser()
    preferred = Path.home() / ".openscidesk"
    legacy = Path.home() / ".openai4s"
    if not preferred.exists() and legacy.exists():
        return legacy
    return preferred


def knowledge_db_path(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / KNOWLEDGE_DB_NAME


def _open_read_only(path: Path) -> sqlite3.Connection:
    path = path.resolve()
    uri = path.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA schema_version").fetchone()
    except sqlite3.Error as exc:
        conn.close()
        # SQLite needs to initialize WAL sidecars even on a read-only open.
        # A sealed directory without a WAL already has all pages in the DB.
        if (
            "readonly database" not in str(exc)
            or path.parent.stat().st_mode & 0o222
            or path.with_name(path.name + "-wal").exists()
        ):
            raise
        conn = sqlite3.connect(uri + "&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect_knowledge_db(data_dir: Path | str) -> sqlite3.Connection:
    """Open (creating if needed) the shared knowledge database in WAL mode."""
    directory = Path(data_dir).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(directory / KNOWLEDGE_DB_NAME))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(_SCHEMA)
    # Existing v1.1 databases lack scope and reference metadata. Recheck the
    # columns under the write lock when two first requests race an upgrade.
    if "store_memory_id" not in {
        r[1] for r in conn.execute("PRAGMA table_info(osd_memories)")
    }:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in conn.execute("PRAGMA table_info(osd_memories)")}
            if "scope" not in columns:
                conn.execute(
                    "ALTER TABLE osd_memories ADD COLUMN scope TEXT NOT NULL DEFAULT 'project'"
                )
                conn.execute(
                    "UPDATE osd_memories SET scope=CASE WHEN artifact_id IS NOT NULL THEN 'artifact' "
                    "WHEN frame_id IS NOT NULL THEN 'frame' ELSE 'project' END"
                )
            if "evidence_refs" not in columns:
                conn.execute("ALTER TABLE osd_memories ADD COLUMN evidence_refs TEXT")
            if "store_memory_id" not in columns:
                conn.execute("ALTER TABLE osd_memories ADD COLUMN store_memory_id TEXT")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_osd_memories_scope ON osd_memories(scope,project_id)"
        " WHERE superseded_by IS NULL"
    )
    return conn


def normalized_scope(scope: object) -> str:
    value = str(scope or "project").strip().lower()
    if value not in MEMORY_SCOPES:
        raise ValueError(f"scope must be one of {list(MEMORY_SCOPES)}")
    return value


def _refs(refs: object) -> list[str]:
    if refs is None:
        return []
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, (list, tuple)) or any(
        not isinstance(ref, str) or not ref.strip() for ref in refs
    ):
        raise ValueError("evidence_refs must contain non-empty reference strings")
    return list(dict.fromkeys(ref.strip() for ref in refs))


def validate_grounding(tier: str, refs: object, evidence: object) -> None:
    if (
        _validated_tier(tier) == "inferred"
        and not _refs(refs)
        and not (isinstance(evidence, str) and evidence.strip())
    ):
        raise ValueError(
            "an inferred memory requires evidence_refs or an explicit evidence summary"
        )


def _memory_row(row: sqlite3.Row) -> dict:
    result = {key: row[key] for key in _MEMORY_COLUMNS}
    result["evidence_refs"] = json.loads(result["evidence_refs"] or "[]")
    return result


def workbench_projection(memory: dict) -> tuple[str, str, str]:
    """The legacy project-wide prompt reader cannot enforce artifact/frame subjects."""
    scope = memory["scope"]
    tier = memory["evidence_tier"]
    project = memory.get("project_id") or "default"
    if memory.get("source_id") and memory.get("project_id"):
        project = f"operon_{project}"
    if scope == "profile":
        project = "global"
    block = f"osd:{scope}:{tier}"
    if scope in ("artifact", "frame"):
        block += f":{memory.get(scope + '_id') or ''}"
    if memory.get("category"):
        block += f":{memory['category']}"
    content = memory["body"]
    if tier == "hypothesis" or scope in ("artifact", "frame"):
        # Keep an addressable entry in the old pane, without making its
        # subject-specific or speculative text part of every project prompt.
        content = f"Scoped evidence memory {memory['id']} ({scope}, {tier})"
    return str(project), block, content


def imported_store_id(source_id: str) -> str:
    return source_id if source_id.startswith("mem_") else f"operon_mem_{source_id}"


def _fts_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='osd_memory_text'"
    ).fetchone() is not None


def _uses_cjk_fts(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT value FROM osd_meta WHERE key='memory_fts_version'"
    ).fetchone()
    return row is not None and row[0] == _MEMORY_FTS_VERSION


def rebuild_memory_fts(conn: sqlite3.Connection) -> int:
    """Replace and populate the memory index in a single transaction."""
    # A savepoint also permits compaction to include this in its transaction.
    conn.execute("SAVEPOINT rebuild_memory_fts")
    try:
        for suffix in ("add", "edit", "remove"):
            conn.execute(f"DROP TRIGGER IF EXISTS osd_memory_text_{suffix}")
        conn.execute("DROP TABLE IF EXISTS osd_memory_text")
        conn.execute(
            "CREATE VIRTUAL TABLE osd_memory_text USING fts5(body, tokenize='unicode61')"
        )
        conn.execute(
            "CREATE TRIGGER osd_memory_text_remove AFTER DELETE ON osd_memories "
            "BEGIN DELETE FROM osd_memory_text WHERE rowid = old.id; END"
        )
        rows = conn.execute("SELECT id, body FROM osd_memories")
        indexed = conn.executemany(
            "INSERT INTO osd_memory_text(rowid, body) VALUES (?, ?)",
            ((rowid, cjk_index_text(body)) for rowid, body in rows),
        ).rowcount
        conn.execute(
            "INSERT INTO osd_meta(key, value) VALUES ('memory_fts_version', ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (_MEMORY_FTS_VERSION,),
        )
    except BaseException:
        conn.execute("ROLLBACK TO rebuild_memory_fts")
        raise
    finally:
        conn.execute("RELEASE rebuild_memory_fts")
    return indexed


def _fts_ready(conn: sqlite3.Connection) -> bool:
    if _fts_exists(conn):
        return True
    # Recheck under the write lock when two first recalls race initialization.
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if not _fts_exists(conn):
                rebuild_memory_fts(conn)
    except sqlite3.OperationalError as exc:
        if "no such module: fts5" in str(exc):
            return False
        raise
    return True


def escaped_excerpt(text: str, max_chars: int) -> str:
    """Bound an XML text node without cutting an entity or a delimiter."""
    if max_chars <= 0:
        return ""
    escaped = escape(text[:max_chars], quote=False)
    if len(text) <= max_chars and len(escaped) <= max_chars:
        return escaped
    snippet = escaped[: max_chars - 1]
    # A final unclosed entity cannot be part of a valid text node.
    if snippet.rfind("&") > snippet.rfind(";"):
        snippet = snippet[: snippet.rfind("&")]
    return snippet + "…"


def _utc(value):
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (float, int)) or str(value).isdigit():
        stamp = float(value)
        dt = datetime.fromtimestamp(
            stamp / 1000 if stamp >= 1e10 else stamp, timezone.utc
        )
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (
        dt.replace(tzinfo=timezone.utc)
        if dt.tzinfo is None
        else dt.astimezone(timezone.utc)
    )


def _age(timestamp, now):
    try:
        hours = max(0, int((_utc(now) - _utc(timestamp)).total_seconds() // 3600))
    except (ValueError, OverflowError, OSError):
        return "age unknown"
    if hours >= 24:
        return f"{hours // 24}d ago"
    return f"{hours}h ago" if hours else "<1h ago"


def _scope_subject(scope, artifact_id, frame_id, project_id=None):
    if scope == "profile" and (
        (project_id is not None and str(project_id).strip())
        or (artifact_id is not None and str(artifact_id).strip())
        or (frame_id is not None and str(frame_id).strip())
    ):
        raise ValueError(
            "profile scope cannot be bound to a project, artifact, or frame"
        )
    if scope == "artifact" and not artifact_id:
        raise ValueError("artifact scope requires artifact_id")
    if scope == "frame" and not frame_id:
        raise ValueError("frame scope requires frame_id")


class EvidenceMemory:
    """CRUD over the ``osd_memories`` table of the shared knowledge database."""

    def __init__(self, data_dir: Path | str, store=None) -> None:
        self._data_dir = Path(data_dir).expanduser()
        self._store = store

    def _insert(
        self,
        conn,
        *,
        body,
        tier,
        project_id,
        origin,
        category,
        scope,
        artifact_id,
        frame_id,
        source_frame_id,
        evidence,
        evidence_refs,
        store,
        previous_mirror=None,
    ):
        text = str(body or "").strip()
        if not text:
            raise ValueError("memory body must be a non-empty string")
        scope = normalized_scope(scope)
        if scope == "profile" and project_id == "":
            project_id = None
        _scope_subject(scope, artifact_id, frame_id, project_id)
        now = now_iso()
        cursor = conn.execute(
            "INSERT INTO osd_memories(project_id, artifact_id, frame_id, source_frame_id,"
            " body, category, origin, scope, evidence, evidence_refs, evidence_tier,"
            " created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id,
                artifact_id,
                frame_id,
                source_frame_id,
                text,
                category,
                origin,
                scope,
                evidence or tier,
                json.dumps(_refs(evidence_refs)),
                _validated_tier(tier),
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM osd_memories WHERE id=?", (cursor.lastrowid,)
        ).fetchone()
        memory = _memory_row(row)
        # Legacy external-content indexes require the exact source body for
        # their delete/update triggers, so their own insert trigger owns them.
        if _fts_exists(conn) and _uses_cjk_fts(conn):
            conn.execute("DELETE FROM osd_memory_text WHERE rowid = ?", (memory["id"],))
            conn.execute(
                "INSERT INTO osd_memory_text(rowid, body) VALUES (?, ?)",
                (memory["id"], cjk_index_text(text)),
            )
        if store is not None:
            project, block, content = workbench_projection(memory)
            try:
                fields = dict(content=content, block=block, project_id=project)
                edit = getattr(store, "update_memory", None)
                mirrored = (
                    edit(previous_mirror, **fields)
                    if previous_mirror and callable(edit)
                    else None
                )
                if mirrored is None:
                    add_fields = dict(fields)
                    if scope == "project" and (frame_id or source_frame_id):
                        fid = str(frame_id or source_frame_id)
                        get_frame = getattr(store, "get_frame", None)
                        fr = get_frame(fid) if callable(get_frame) else None
                        add_fields["root_frame_id"] = (
                            (fr or {}).get("root_frame_id") or fid
                        )
                    try:
                        mirrored = store.add_memory(**add_fields)
                    except TypeError:
                        if "root_frame_id" not in add_fields:
                            raise
                        mirrored = store.add_memory(**fields)
                    if previous_mirror:
                        store.delete_memory(previous_mirror, project_id=project)
                conn.execute(
                    "UPDATE osd_memories SET store_memory_id=? WHERE id=?",
                    (mirrored["memory_id"], memory["id"]),
                )
            except (AttributeError, KeyError, TypeError, sqlite3.OperationalError):
                # Alternate / older Store implementations may not support memory.
                pass
        return memory

    def add_memory(
        self,
        body: str,
        evidence_tier: str = "observed",
        project_id: str | None = None,
        origin: str | None = None,
        category: str | None = None,
        scope: str = "project",
        artifact_id: str | None = None,
        frame_id: str | None = None,
        source_frame_id: str | None = None,
        evidence: str | None = None,
        evidence_refs=None,
        *,
        store=None,
    ) -> dict:
        conn = connect_knowledge_db(self._data_dir)
        try:
            with conn:
                return self._insert(
                    conn,
                    body=body,
                    tier=evidence_tier,
                    project_id=project_id,
                    origin=origin,
                    category=category,
                    scope=scope,
                    artifact_id=artifact_id,
                    frame_id=frame_id,
                    source_frame_id=source_frame_id,
                    evidence=evidence,
                    evidence_refs=evidence_refs,
                    store=store if store is not None else self._store,
                )
        finally:
            conn.close()

    def get_memory(self, memory_id: int | str) -> dict | None:
        conn = connect_knowledge_db(self._data_dir)
        try:
            row = conn.execute(
                "SELECT * FROM osd_memories WHERE id = ?", (int(memory_id),)
            ).fetchone()
            return _memory_row(row) if row is not None else None
        finally:
            conn.close()

    def supersede_memory(
        self,
        old_id: int | str,
        new_body: str,
        evidence_tier: str,
        *,
        scope=None,
        project_id=None,
        artifact_id=None,
        frame_id=None,
        evidence=None,
        evidence_refs=None,
        store=None,
    ) -> dict:
        """Atomically append a correction in the same scope and retire the prior version."""
        conn = connect_knowledge_db(self._data_dir)
        store = self._store if store is None else store
        try:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                old = conn.execute(
                    "SELECT * FROM osd_memories WHERE id=?", (int(old_id),)
                ).fetchone()
                if old is None:
                    raise KeyError(f"memory not found: {old_id}")
                if old["superseded_by"] is not None:
                    raise ValueError(f"memory {old_id} is already superseded")
                old_memory = _memory_row(old)
                project, _, _ = workbench_projection(old_memory)
                if (
                    old["scope"] == "profile"
                    and project_id is not None
                    and str(project_id).strip()
                ):
                    raise ValueError(
                        "profile scope cannot be bound to a project, artifact, or frame"
                    )
                if (
                    project_id is not None
                    and old["scope"] != "profile"
                    and str(project_id) not in (old["project_id"], project)
                ):
                    raise KeyError(f"memory not found in project: {old_id}")
                norm_expected_scope = (
                    normalized_scope(scope) if scope is not None else None
                )
                for field, expected in (
                    ("scope", norm_expected_scope),
                    ("artifact_id", artifact_id),
                    ("frame_id", frame_id),
                ):
                    if expected is not None and old[field] != str(expected):
                        raise ValueError(
                            f"{field} does not match the superseded memory"
                        )
                replacement = self._insert(
                    conn,
                    body=new_body,
                    tier=evidence_tier,
                    project_id=project if old["source_id"] else old["project_id"],
                    origin=old["origin"],
                    category=old["category"],
                    scope=old["scope"],
                    artifact_id=old["artifact_id"],
                    frame_id=old["frame_id"],
                    source_frame_id=old["source_frame_id"],
                    evidence=evidence,
                    evidence_refs=evidence_refs,
                    store=store,
                    previous_mirror=old["store_memory_id"],
                )
                now = now_iso()
                conn.execute(
                    "UPDATE osd_memories SET superseded_by=?, superseded_at=?, updated_at=? WHERE id=?",
                    (str(replacement["id"]), now, now, old["id"]),
                )
                # Imported IDs belong to the archive importer; keep replacement
                # IDs separate so an idempotent re-import cannot delete them.
                if (
                    store is not None
                    and old["source_id"]
                    and not old["store_memory_id"]
                ):
                    try:
                        store.delete_memory(
                            imported_store_id(old["source_id"]), project_id=project
                        )
                    except (AttributeError, TypeError, sqlite3.OperationalError):
                        pass
                return replacement
        finally:
            conn.close()

    def list_memories(
        self,
        project_id: str | None = None,
        tier: str | None = None,
        include_superseded: bool = False,
        scope=None,
        artifact_id=None,
        frame_id=None,
        evidence_refs=None,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list[object] = []
        if project_id is not None:
            project = str(project_id)
            if project.startswith("operon_"):
                clauses.append(
                    "(project_id=? OR (source_id IS NOT NULL AND project_id=?))"
                )
                params.extend((project, project.removeprefix("operon_")))
            else:
                clauses.append("project_id=?")
                params.append(project)
        for key, value in (
            ("scope", normalized_scope(scope) if scope is not None else None),
            ("artifact_id", artifact_id),
            ("frame_id", frame_id),
        ):
            if value is not None:
                clauses.append(f"{key} = ?")
                params.append(value)
        for ref in _refs(evidence_refs):
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each(osd_memories.evidence_refs) WHERE value=?)"
            )
            params.append(ref)
        if tier is not None:
            clauses.append("evidence_tier = ?")
            params.append(_validated_tier(tier))
        if not include_superseded:
            clauses.append("superseded_by IS NULL")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = connect_knowledge_db(self._data_dir)
        try:
            rows = conn.execute(
                "SELECT * FROM osd_memories"
                + where
                + " ORDER BY CASE evidence_tier WHEN 'stated' THEN 0 WHEN 'observed' THEN 1"
                " WHEN 'inferred' THEN 2 WHEN 'hypothesis' THEN 3 ELSE 4 END,"
                " updated_at DESC, id DESC",
                params,
            ).fetchall()
            return [_memory_row(row) for row in rows]
        finally:
            conn.close()

    def recall_items(
        self,
        query_text: str,
        *,
        project_id=None,
        frame_id=None,
        artifact_ids=(),
        limit=6,
        now=None,
        max_body_chars=None,
        include_profile: bool = True,
    ) -> list[dict]:
        limit = min(100, max(0, int(limit)))
        db_path = knowledge_db_path(self._data_dir)
        if not limit or not db_path.is_file():
            return []
        if isinstance(artifact_ids, str):
            artifact_ids = [artifact_ids]
        artifacts = list(dict.fromkeys(str(a) for a in artifact_ids if a))[:100]
        project = str(project_id or "default")
        origin_project = (
            project[len("operon_") :] if project.startswith("operon_") else project
        )
        scope_sql = [
            "(lower(trim(m.scope))='project' AND (m.project_id IS NOT NULL OR ?='default'))",
        ]
        if include_profile:
            scope_sql.insert(0, "(lower(trim(m.scope))='profile' AND m.project_id IS NULL)")
        scope_args = [project]
        if frame_id:
            scope_sql.append("(scope='frame' AND frame_id=?)")
            scope_args.append(str(frame_id))
        if artifacts:
            placeholders = ",".join("?" for _ in artifacts)
            scope_sql.append(f"(scope='artifact' AND artifact_id IN ({placeholders}))")
            scope_args.extend(artifacts)
        query_text = str(query_text or "")[:4096]
        terms = list(dict.fromkeys(re.findall(r"\w+", query_text.casefold())))[:32]
        conn = _open_read_only(db_path)
        try:
            conn.execute("BEGIN")
            if terms and not _fts_exists(conn):
                conn.close()
                conn = connect_knowledge_db(self._data_dir)
                _fts_ready(conn)
                conn.execute("BEGIN")
            join = ""
            rank = "0.0"
            projection = "m.*"
            args = []
            if max_body_chars is not None:
                projection = ", ".join(
                    "substr(m.body, 1, ?) AS body" if key == "body" else "m." + key
                    for key in _MEMORY_COLUMNS
                )
                args.append(max(0, int(max_body_chars)))
            overlap = "0.0"
            if terms:
                match = ""
                if _fts_exists(conn):
                    match = (
                        cjk_match_expression(query_text, require_all=False)
                        if _uses_cjk_fts(conn)
                        else " OR ".join(f'"{term}"' for term in terms)
                    )
                if match:
                    # ``LIMIT -1`` keeps every hit but stops SQLite flattening the
                    # subquery into the outer join. Flattened, the whole MATCH is
                    # rescanned for each memory row (quadratic in the archive);
                    # unflattened, it runs once and is probed by an automatic index.
                    join = (
                        " LEFT JOIN (SELECT rowid AS memory_id,rank AS score"
                        " FROM osd_memory_text WHERE osd_memory_text MATCH ? LIMIT -1)"
                        " AS hit ON hit.memory_id=m.id "
                    )
                    args.append(match)
                    rank = "coalesce(hit.score,0)"
                # Tokenizers do not necessarily segment Chinese words or
                # preserve punctuation. Literal substrings also break BM25 ties.
                if rank == "0.0" or any(not term.isascii() for term in terms):
                    conn.create_function(
                        "overlap",
                        1,
                        lambda body: sum(term in body.lower() for term in terms),
                    )
                    overlap = "overlap(m.body)"
            args.extend([project, origin_project, *scope_args, limit])
            scope_gate = (
                "((lower(trim(m.scope))='profile' AND m.project_id IS NULL) "
                "OR (lower(trim(m.scope))!='profile' AND "
                "(m.project_id IS NULL OR m.project_id=? OR (m.source_id IS NOT NULL AND m.project_id=?))))"
                if include_profile
                else "(lower(trim(m.scope))!='profile' AND "
                "(m.project_id IS NULL OR m.project_id=? OR (m.source_id IS NOT NULL AND m.project_id=?)))"
            )
            rows = conn.execute(
                f"SELECT {projection} FROM osd_memories m"
                + join
                + " WHERE superseded_by IS NULL "
                " AND evidence_tier IN ('stated','observed','inferred') AND "
                + scope_gate
                + " AND ("
                + " OR ".join(scope_sql)
                + ") "
                "ORDER BY CASE evidence_tier WHEN 'stated' THEN 0 WHEN 'observed' THEN 1 ELSE 2 END, "
                + rank
                + " ASC, "
                + overlap
                + " DESC, julianday(updated_at) DESC, id DESC LIMIT ?",
                args,
            ).fetchall()
            current = datetime.now(timezone.utc) if now is None else now
            return [
                dict(_memory_row(row), age=_age(row["updated_at"], current))
                for row in rows
            ]
        finally:
            conn.close()

    def recall_for_turn(
        self,
        query_text: str,
        *,
        project_id=None,
        frame_id=None,
        artifact_ids=(),
        limit=6,
        max_chars=2000,
        now=None,
        include_profile: bool = True,
    ) -> str:
        opening, closing = "<memory_recall>\n", "\n</memory_recall>"
        remaining = int(max_chars) - len(opening) - len(closing)
        if remaining <= 0:
            return ""
        lines = []
        for memory in self.recall_items(
            query_text,
            project_id=project_id,
            frame_id=frame_id,
            artifact_ids=artifact_ids,
            limit=limit,
            now=now,
            max_body_chars=remaining + 1,
            include_profile=include_profile,
        ):
            label = f"[{memory['scope']}] [{memory['evidence_tier']}] {escape(memory['age'])} — "
            budget = remaining - len(label) - bool(lines)
            if budget < 1:
                break
            body = escaped_excerpt(" ".join(memory["body"].split()), budget)
            line = label + body
            remaining -= len(line) + bool(lines)
            lines.append(line)
        return opening + "\n".join(lines) + closing if lines else ""

    def format_project_memory_prompt(self, project_id: str) -> str:
        """Active memories grouped ``[STATED]``/``[OBSERVED]``/``[INFERRED]``.

        Hypothesis-tier memories are intentionally omitted from the injection:
        they are untested ideas, and a prompt section would present them as
        established project knowledge.
        """
        memories = self.list_memories(project_id=project_id)
        sections: list[str] = []
        for tier, label in PROMPT_TIERS:
            group = [m for m in memories if m["evidence_tier"] == tier]
            if not group:
                continue
            lines = [f"[{label}]"]
            lines.extend(f"- {m['body']}" for m in group)
            sections.append("\n".join(lines))
        return "\n\n".join(sections)


def _validated_tier(evidence_tier: object) -> str:
    tier = str(evidence_tier or "").strip().lower()
    if tier not in EVIDENCE_TIERS:
        raise ValueError(
            f"evidence_tier must be one of {list(EVIDENCE_TIERS)}: {evidence_tier!r}"
        )
    return tier
