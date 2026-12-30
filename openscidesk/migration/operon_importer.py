"""Lossless, strictly read-only importer for a Claude Science ``operon-cli.db``.

The source database is opened through a ``mode=ro`` SQLite URI and additionally
guarded with ``PRAGMA query_only``; its SHA-256 is verified byte-identical
before and after the import, so a run either completes without ever mutating
the source or leaves nothing behind. Secret tables (``anthropic_api_keys``,
``user_secrets``, ``cloud_credentials``, ``oauth_tokens``) are never read;
they are only detected and reported under ``skipped_secret_tables``.

Everything lands in ``<data_dir>/osd_knowledge.db`` keyed by
``(source_origin, source_id)`` with ``INSERT OR IGNORE`` plus a content-hash
upsert, so re-running the import is a no-op. When a live OpenAI4S ``store`` is
passed, projects, sessions (``frames`` + ``session_branches``), cleaned chat
transcripts (``messages`` + ``frame_steps``), notebook cells
(``execution_log``), active project memories (``memories``), and artifact files
(zero-copy hardlinked into ``<data_dir>/artifact-versions/operon/`` and session
workspaces) are also bridged idempotently into the main workbench database, and
non-proprietary sibling ``skills/`` are synced into ``<data_dir>/user-skills/``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openscidesk.conda_isolation import _SAFE_ENV_NAME
from openscidesk.migration.evidence_memory import (
    EVIDENCE_TIERS,
    connect_knowledge_db,
    default_data_dir,
    imported_store_id,
    knowledge_db_path,
    normalized_scope,
    workbench_projection,
    now_iso,
)

#: Tables that must never be imported, in any source database.
SECRET_TABLES: tuple[str, ...] = (
    "anthropic_api_keys",
    "user_secrets",
    "cloud_credentials",
    "oauth_tokens",
)

_EXPECTED_TABLES = (
    "projects",
    "memory_categories",
    "memories",
    "frames",
    "frame_messages",
    "compaction_archives",
    "artifacts",
    "artifact_versions",
    "compute_providers",
)

_PROJECT_COLUMNS = {
    "name": "name",
    "description": "description",
    "context": "context",
    "created_at": "created_at",
    "updated_at": "updated_at",
    "archived_at": "archived_at",
}

_MEMORY_COLUMNS = {
    "project_id": "subject_project_id",
    "artifact_id": "subject_artifact_id",
    "frame_id": "subject_frame_id",
    "source_frame_id": "source_frame_id",
    "body": "body",
    "origin": "origin",
    "evidence": "evidence",
    "superseded_by": "superseded_by",
    "created_at": "created_at",
    "updated_at": "updated_at",
    "category": "category_id",
}

_FRAME_COLUMNS = {
    "parent_frame_id": "parent_frame_id",
    "root_frame_id": "root_frame_id",
    "agent_name": "agent_name",
    "status": "status",
    "model": "model",
    "project_id": "project_id",
    "name": "name",
    "conversation_type": "conversation_type",
    "task_summary": "task_summary",
    "created_at": "created_at",
    "updated_at": "updated_at",
}

_COMPACTION_COLUMNS = {
    "frame_id": "frame_id",
    "compaction_index": "compaction_index",
    "message_count": "message_count",
    "summary": "summary",
    "messages": "messages",
    "created_at": "created_at",
}

_ARTIFACT_COLUMNS = {
    "project_id": "project_id",
    "root_frame_id": "root_frame_id",
    "frame_id": "frame_id",
    "filename": "filename",
    "latest_version_id": "latest_version_id",
    "priority": "priority",
    "created_at": "created_at",
}

_ARTIFACT_VERSION_COLUMNS = {
    "artifact_id": "artifact_id",
    "version_number": "version_number",
    "content_type": "content_type",
    "size_bytes": "size_bytes",
    "checksum": "checksum",
    "storage_path": "storage_path",
    "extracted_code": "extracted_code",
    "code_description": "code_description",
    "language": "language",
    "created_at": "created_at",
}

_RUNBOOK_COLUMNS = {
    "name": "name",
    "family": "family",
    "memory_md": "memory_md",
    "environments": "environments",
    "memory_rev": "memory_rev",
    "scratch_root": "scratch_root",
    "scheduler": "scheduler",
    "data_roots": "data_roots",
}

_COUNT_KEYS = (
    "projects_imported",
    "memories_imported",
    "frames_imported",
    "messages_imported",
    "compaction_slices_imported",
    "artifacts_imported",
    "artifact_versions_imported",
    "compute_runbooks_imported",
)

_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_FILENAME = re.compile(r"[^A-Za-z0-9._\u4e00-\u9fff-]+")
_SAFE_PATH_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_AUTO_HASH_BYTES = 256 * 1024 * 1024

_TOOL_KIND_MAP = {
    "repl": "code",
    "python": "code",
    "r": "code",
    "bash": "bash",
    "shell": "bash",
    "read_file": "read",
    "write_file": "write",
    "edit_file": "edit",
    "list_files": "files",
    "glob": "files",
    "grep": "search",
    "search_memory": "search",
    "read_memory": "read",
    "write_memory": "write",
    "web_search": "search",
    "web_fetch": "fetch",
    "manage_packages": "env",
    "list_compute": "env",
    "delegate": "delegate",
    "spawn_agent": "delegate",
    "load_tools": "skill",
    "search_skills": "skill",
}


def import_operon_sqlite(
    source_db_path: Path | str,
    data_dir: Path | str | None = None,
    store: object | None = None,
    source_blobs_dir: Path | str | None = None,
    source_skills_dir: Path | str | None = None,
) -> dict:
    """Import one ``operon-cli.db`` into the knowledge database and workbench store."""
    if source_db_path is None:
        raise FileNotFoundError("no source database given (pass db=<path to operon-cli.db>)")
    source = Path(source_db_path).expanduser()
    if not source.is_file():
        raise FileNotFoundError(f"source database not found: {source}")
    source = source.resolve()
    sha_before = _sha256_file(source)
    if data_dir is None:
        data_dir = default_data_dir()
    data_dir = Path(data_dir).expanduser()

    resolved_blobs_dir: Path | None = None
    if source_blobs_dir is not None:
        resolved_blobs_dir = Path(source_blobs_dir).expanduser()
    elif (source.parent / "artifacts").is_dir():
        resolved_blobs_dir = source.parent / "artifacts"

    resolved_skills_dir: Path | None = None
    if source_skills_dir is not None:
        resolved_skills_dir = Path(source_skills_dir).expanduser()
    elif (source.parent / "skills").is_dir():
        resolved_skills_dir = source.parent / "skills"

    result: dict = {
        "source_db": str(source),
        "source_sha256": sha_before,
        "knowledge_db": str(knowledge_db_path(data_dir)),
        "projects_imported": 0,
        "memories_imported": 0,
        "frames_imported": 0,
        "messages_imported": 0,
        "compaction_slices_imported": 0,
        "artifacts_imported": 0,
        "artifact_versions_imported": 0,
        "compute_runbooks_imported": 0,
        "rows_updated": 0,
        "skipped_secret_tables": [],
        "missing_tables": [],
        "blobs_copied": 0,
        "blobs_missing": 0,
        "skills_imported": 0,
        "skills_skipped_proprietary": 0,
        "store_projects_bridged": 0,
        "store_frames_bridged": 0,
        "store_messages_bridged": 0,
        "store_steps_bridged": 0,
        "store_cells_bridged": 0,
        "store_memories_bridged": 0,
        "store_artifacts_bridged": 0,
        "store_artifact_versions_bridged": 0,
        "store_bridge_errors": [],
    }

    blob_paths_by_version: dict[str, tuple[str, int, str | None]] = {}
    conn = _connect_readonly(source)
    target = connect_knowledge_db(data_dir)
    try:
        tables = _tables(conn)
        result["skipped_secret_tables"] = sorted(tables.intersection(SECRET_TABLES))
        result["missing_tables"] = [name for name in _EXPECTED_TABLES if name not in tables]
        origin = f"operon-sqlite:{source}"
        writer = _TargetWriter(target)
        # Trusted snapshot root (<data_dir>/artifact-versions/operon) so both
        # osd_knowledge.db and OpenAI4S Delivery/Artifact serving share one
        # zero-copy hardlink per version.
        blob_dest = data_dir / "artifact-versions" / "operon"
        with target:
            _import_simple(
                conn, writer, origin, "projects", "osd_projects",
                _PROJECT_COLUMNS, "id", "projects_imported", result,
            )
            _import_memories(conn, writer, origin, result)
            _import_simple(
                conn, writer, origin, "frames", "osd_frames",
                _FRAME_COLUMNS, "id", "frames_imported", result,
            )
            _import_frame_messages(conn, writer, origin, result)
            _import_simple(
                conn, writer, origin, "compaction_archives", "osd_compaction_archives",
                _COMPACTION_COLUMNS, "id", "compaction_slices_imported", result,
            )
            _import_simple(
                conn, writer, origin, "artifacts", "osd_artifacts",
                _ARTIFACT_COLUMNS, "id", "artifacts_imported", result,
            )
            _import_artifact_versions(
                conn, writer, origin, result,
                resolved_blobs_dir,
                blob_dest,
                blob_paths_by_version,
            )
            _import_simple(
                conn, writer, origin, "compute_providers", "osd_compute_runbooks",
                _RUNBOOK_COLUMNS, "name", "compute_runbooks_imported", result,
            )
            _verify_imported_counts(conn, target, origin)
            sha_after = _sha256_file(source)
            if sha_after != sha_before:
                raise RuntimeError("source database changed during import; keeping nothing")
            result["rows_updated"] = writer.updated
            target.execute(
                "INSERT INTO osd_import_runs(source_db, source_sha256, imported_at, counts_json)"
                " VALUES(?, ?, ?, ?)",
                (
                    str(source),
                    sha_before,
                    now_iso(),
                    json.dumps({key: result[key] for key in _COUNT_KEYS}, ensure_ascii=False),
                ),
            )
            result["store_projects_bridged"] = _bridge_projects_to_store(store, conn, result)
            if store is not None:
                _bridge_archive_to_workbench(
                    store=store,
                    conn=conn,
                    knowledge=target,
                    origin=origin,
                    data_dir=data_dir,
                    blob_paths_by_version=blob_paths_by_version,
                    result=result,
                )
        if resolved_skills_dir is not None and resolved_skills_dir.is_dir():
            _import_non_proprietary_skills(resolved_skills_dir, data_dir, result)
        result["source_sha256_after"] = sha_after
    finally:
        conn.close()
        target.close()
    from openscidesk.migration.archive_search import warm_archive_index
    warm_archive_index(data_dir)
    return result


class _TargetWriter:
    """Idempotent writer keyed by ``(source_origin, source_id)``."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.updated = 0

    def upsert(self, table: str, source_origin: str, source_id: str, values: dict) -> bool:
        content_hash = _content_hash(values)
        columns = ["source_origin", "source_id", *values.keys(), "content_hash"]
        placeholders = ", ".join("?" for _ in columns)
        conflict_clause = (
            "ON CONFLICT(source_origin, source_id) WHERE source_id IS NOT NULL DO NOTHING"
            if table == "osd_memories"
            else "ON CONFLICT(source_origin, source_id) DO NOTHING"
        )
        inserted = self._conn.execute(
            f"INSERT INTO {table}({', '.join(columns)}) VALUES({placeholders}) {conflict_clause}",
            (source_origin, source_id, *values.values(), content_hash),
        )
        if inserted.rowcount == 1:
            return True
        row = self._conn.execute(
            f"SELECT content_hash FROM {table} WHERE source_origin = ? AND source_id = ?",
            (source_origin, source_id),
        ).fetchone()
        if row is not None and row[0] != content_hash:
            assignments = ", ".join(
                "superseded_by = CASE WHEN superseded_at IS NULL THEN ? ELSE superseded_by END"
                if table == "osd_memories" and column == "superseded_by"
                else f"{column} = ?"
                for column in (*values.keys(), "content_hash")
            )
            self._conn.execute(
                f"UPDATE {table} SET {assignments} WHERE source_origin = ? AND source_id = ?",
                (*values.values(), content_hash, source_origin, source_id),
            )
            self.updated += 1
        return False


def _connect_readonly(source: Path) -> sqlite3.Connection:
    uri = f"file:{urllib.parse.quote(str(source))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _content_hash(payload: object) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def _source_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    quoted = '"' + table.replace('"', '""') + '"'
    return [row[1] for row in conn.execute(f"PRAGMA table_info({quoted})")]


def _import_simple(
    conn: sqlite3.Connection,
    writer: _TargetWriter,
    origin: str,
    source_table: str,
    target_table: str,
    column_map: dict[str, str],
    key_column: str,
    count_key: str,
    result: dict,
) -> None:
    if source_table not in _tables(conn):
        return
    available = set(_source_columns(conn, source_table))
    quoted = '"' + source_table.replace('"', '""') + '"'
    for row in conn.execute(f"SELECT * FROM {quoted}"):
        data = dict(row)
        key_value = data.get(key_column)
        if key_value is None or str(key_value) == "":
            continue
        values = {
            target: data.get(source_col)
            for target, source_col in column_map.items()
            if source_col in available
        }
        if writer.upsert(target_table, origin, str(key_value), values):
            result[count_key] += 1


def _import_memories(
    conn: sqlite3.Connection, writer: _TargetWriter, origin: str, result: dict
) -> None:
    if "memories" not in _tables(conn):
        return
    available = set(_source_columns(conn, "memories"))
    categories = _memory_categories(conn)
    for row in conn.execute('SELECT * FROM "memories"'):
        data = dict(row)
        if data.get("id") is None:
            continue
        values = {
            target: data.get(source_col)
            for target, source_col in _MEMORY_COLUMNS.items()
            if source_col in available
        }
        for key in ("project_id", "artifact_id", "frame_id"):
            if key not in values and key in available:
                values[key] = data.get(key)
        declared_scope = data.get("scope") or data.get("scope_kind") or data.get("subject_scope")
        if declared_scope:
            values["scope"] = normalized_scope(declared_scope)
        elif values.get("artifact_id") is not None:
            values["scope"] = "artifact"
        elif values.get("frame_id") is not None:
            values["scope"] = "frame"
        elif data.get("subject_profile_id") is not None:
            values["scope"] = "profile"
        else:
            values["scope"] = "project"
        if values["scope"] == "profile":
            values["project_id"] = None
            values["artifact_id"] = None
            values["frame_id"] = None
        if data.get("evidence_refs"):
            raw_refs = data["evidence_refs"]
            try:
                refs = json.loads(raw_refs)
            except (ValueError, TypeError):
                refs = raw_refs
            values["evidence_refs"] = json.dumps(refs if isinstance(refs, list) else [refs])
        raw_category = values.get("category")
        if raw_category is not None:
            values["category"] = categories.get(str(raw_category), str(raw_category))
        values["evidence_tier"] = _evidence_tier(data.get("evidence_tier") or values.get("evidence"))
        if values.get("body") is None:
            values["body"] = ""
        created_at = values.get("created_at")
        updated_at = values.get("updated_at")
        if created_at in (None, ""):
            created_at = updated_at if updated_at not in (None, "") else now_iso()
            values["created_at"] = created_at
        if updated_at in (None, ""):
            values["updated_at"] = created_at
        if values.get("superseded_by") is not None:
            values["superseded_by"] = str(values["superseded_by"])
        if writer.upsert("osd_memories", origin, str(data["id"]), values):
            result["memories_imported"] += 1


def _import_frame_messages(
    conn: sqlite3.Connection, writer: _TargetWriter, origin: str, result: dict
) -> None:
    if "frame_messages" not in _tables(conn):
        return
    available = set(_source_columns(conn, "frame_messages"))
    for row in conn.execute('SELECT * FROM "frame_messages"'):
        data = dict(row)
        frame_id = data.get("frame_id") if "frame_id" in available else None
        idx = data.get("idx") if "idx" in available else None
        msg_uuid = data.get("msg_uuid") if "msg_uuid" in available else None
        if msg_uuid and frame_id is not None:
            source_id = f"{frame_id}:{msg_uuid}"
        elif msg_uuid:
            source_id = str(msg_uuid)
        elif frame_id is not None and idx is not None:
            source_id = f"{frame_id}:{idx}"
        else:
            continue
        values = {
            "frame_id": frame_id,
            "idx": idx,
            "msg_json": data.get("msg_json") if "msg_json" in available else None,
            "msg_uuid": msg_uuid,
        }
        if writer.upsert("osd_frame_messages", origin, source_id, values):
            result["messages_imported"] += 1


def _verify_imported_counts(
    conn: sqlite3.Connection, target: sqlite3.Connection, origin: str
) -> None:
    """Abort before commit if any eligible memory or message row was lost."""
    src_tables = _tables(conn)
    if "memories" in src_tables:
        expected_memories = conn.execute(
            'SELECT COUNT(DISTINCT CAST(id AS TEXT)) FROM "memories" WHERE id IS NOT NULL'
        ).fetchone()[0]
        actual_memories = target.execute(
            "SELECT COUNT(*) FROM osd_memories WHERE source_origin = ? AND source_id IS NOT NULL",
            (origin,),
        ).fetchone()[0]
        if actual_memories < expected_memories:
            raise RuntimeError(
                f"lossless import count mismatch for memories: source={expected_memories}, target={actual_memories}"
            )
    if "frame_messages" in src_tables:
        available = set(_source_columns(conn, "frame_messages"))
        seen_ids: set[str] = set()
        for row in conn.execute('SELECT * FROM "frame_messages"'):
            data = dict(row)
            frame_id = data.get("frame_id") if "frame_id" in available else None
            idx = data.get("idx") if "idx" in available else None
            msg_uuid = data.get("msg_uuid") if "msg_uuid" in available else None
            if msg_uuid and frame_id is not None:
                seen_ids.add(f"{frame_id}:{msg_uuid}")
            elif msg_uuid:
                seen_ids.add(str(msg_uuid))
            elif frame_id is not None and idx is not None:
                seen_ids.add(f"{frame_id}:{idx}")
        actual_msgs = target.execute(
            "SELECT COUNT(*) FROM osd_frame_messages WHERE source_origin = ?",
            (origin,),
        ).fetchone()[0]
        if actual_msgs < len(seen_ids):
            raise RuntimeError(
                f"lossless import count mismatch for frame_messages: source={len(seen_ids)}, target={actual_msgs}"
            )


def _import_artifact_versions(
    conn: sqlite3.Connection,
    writer: _TargetWriter,
    origin: str,
    result: dict,
    source_blobs_dir: Path | None,
    blob_dest: Path,
    blob_paths_by_version: dict[str, tuple[str, int, str | None]],
) -> None:
    if "artifact_versions" not in _tables(conn):
        return
    available = set(_source_columns(conn, "artifact_versions"))
    for row in conn.execute('SELECT * FROM "artifact_versions"'):
        data = dict(row)
        if data.get("id") is None:
            continue
        vid = str(data["id"])
        values = {
            target: data.get(source_col)
            for target, source_col in _ARTIFACT_VERSION_COLUMNS.items()
            if source_col in available
        }
        blob_path, missing, size_bytes, checksum = _link_or_copy_blob(
            values.get("storage_path"),
            source_blobs_dir,
            blob_dest,
            vid,
            values.get("checksum"),
            values.get("size_bytes"),
        )
        values["blob_path"] = blob_path
        values["blob_missing"] = missing
        if blob_path is not None:
            blob_paths_by_version[vid] = (blob_path, size_bytes, checksum)
        result["blobs_copied"] += 1 if blob_path else 0
        result["blobs_missing"] += missing
        if writer.upsert("osd_artifact_versions", origin, vid, values):
            result["artifact_versions_imported"] += 1


def _safe_name(raw: object, fallback: str = "artifact.bin") -> str:
    cleaned = Path(str(raw or "")).name.strip()
    cleaned = _SAFE_FILENAME.sub("_", cleaned).strip("._")
    return cleaned[:180] if cleaned else fallback


def _safe_path_component(raw: object, fallback: str = "imported") -> str:
    """Return a single directory component guaranteed not to traverse paths."""
    text = str(raw or "").strip()
    if not text:
        return fallback
    if _SAFE_PATH_COMPONENT.fullmatch(text) and ".." not in text:
        return text
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]
    cleaned = _SAFE_FILENAME.sub("_", text).strip("._-")
    if cleaned:
        return f"{cleaned[:100]}_{digest}"
    return f"{fallback}_{digest}"


def _link_or_copy_blob(
    storage_path: object,
    source_blobs_dir: Path | None,
    blob_dest: Path,
    version_key: str,
    declared_checksum: object,
    declared_size: object,
) -> tuple[str | None, int, int, str | None]:
    """Copy one blob into trusted snapshot storage (no hardlinks to source archives)."""
    if not storage_path:
        return None, 1 if source_blobs_dir is not None else 0, 0, None
    raw_str = str(storage_path)
    expanded = Path(raw_str).expanduser()
    candidate: Path | None = None
    if expanded.is_absolute():
        resolved = expanded.resolve(strict=False)
        if source_blobs_dir is not None:
            blobs_root = source_blobs_dir.expanduser().resolve(strict=False)
            try:
                resolved.relative_to(blobs_root)
            except ValueError:
                return None, 1, int(declared_size or 0), _normalize_checksum(declared_checksum)
        if resolved.is_file():
            candidate = resolved
    elif source_blobs_dir is not None:
        blobs_root = source_blobs_dir.expanduser().resolve(strict=False)
        rel_candidate = (blobs_root / expanded).resolve(strict=False)
        try:
            rel_candidate.relative_to(blobs_root)
        except ValueError:
            return None, 1, int(declared_size or 0), _normalize_checksum(declared_checksum)
        if rel_candidate.is_file():
            candidate = rel_candidate
    if candidate is None:
        missing = 1 if (source_blobs_dir is not None or raw_str.startswith("~") or expanded.is_absolute()) else 0
        return None, missing, int(declared_size or 0), _normalize_checksum(declared_checksum)

    blob_dest.mkdir(parents=True, exist_ok=True)
    safe_ver = _SAFE_FILENAME.sub("_", version_key)[:80] or "v"
    dest = blob_dest / f"{safe_ver}_{_safe_name(candidate.name)}"
    if not dest.exists():
        shutil.copy2(candidate, dest)
    stat = dest.stat()
    size_bytes = int(stat.st_size)
    checksum = _normalize_checksum(declared_checksum)
    if checksum is None and size_bytes <= _MAX_AUTO_HASH_BYTES:
        checksum = _sha256_file(dest)
    return str(dest), 0, size_bytes, checksum


def _normalize_checksum(raw: object) -> str | None:
    if not raw:
        return None
    text = str(raw).strip()
    if text.lower().startswith("sha256:"):
        text = text[7:].strip()
    return text.lower() if _HEX64.fullmatch(text) else None


def _memory_categories(conn: sqlite3.Connection) -> dict[str, str]:
    if "memory_categories" not in _tables(conn):
        return {}
    columns = _source_columns(conn, "memory_categories")
    name_column = next(
        (name for name in ("name", "title", "label") if name in columns), None
    )
    if name_column is None or "id" not in columns:
        return {}
    quoted = '"' + name_column.replace('"', '""') + '"'
    out: dict[str, str] = {}
    for row in conn.execute(f'SELECT id, {quoted} AS category_name FROM "memory_categories"'):
        if row[0] is not None:
            out[str(row[0])] = str(row[1])
    return out


def _evidence_tier(raw: object) -> str | None:
    if raw is None:
        return None
    tier = str(raw).strip().lower()
    return tier if tier in EVIDENCE_TIERS else None


def _to_epoch_ms(raw: object, fallback_ms: int) -> int:
    if raw is None or isinstance(raw, bool):
        return fallback_ms
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val <= 0:
            return fallback_ms
        return val if val >= 10_000_000_000 else val * 1000
    text = str(raw).strip()
    if not text:
        return fallback_ms
    if text.isdigit():
        val = int(text)
        return val if val >= 10_000_000_000 else val * 1000
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return fallback_ms


def _import_non_proprietary_skills(skills_dir: Path, data_dir: Path, result: dict) -> None:
    from openscidesk.domain_packs.skill_importer import SkillImporter

    importer = SkillImporter(data_dir)
    scanned = importer.scan_directory(skills_dir)
    prop_count = sum(
        1 for item in scanned if "proprietary" in str(item.get("license") or "").lower()
    )
    imported = importer.import_directory(skills_dir, skip_proprietary=True)
    result["skills_imported"] = len(imported)
    result["skills_skipped_proprietary"] = prop_count


def _bridge_projects_to_store(store: object, conn: sqlite3.Connection, result: dict) -> int:
    """Upsert imported projects into a live OpenAI4S store as ``operon_<id>``."""
    create = getattr(store, "create_project", None)
    get_project = getattr(store, "get_project", None)
    update_project = getattr(store, "update_project", None)
    if not callable(create) or not callable(get_project):
        return 0
    if "projects" not in _tables(conn):
        return 0
    available = set(_source_columns(conn, "projects"))
    if "id" not in available:
        return 0
    bridged = 0
    for row in conn.execute('SELECT * FROM "projects"'):
        data = dict(row)
        if data.get("id") is None:
            continue
        project_id = f"operon_{data['id']}"
        fields = {
            "name": str(data.get("name") or f"Imported project {data['id']}"),
            "description": str(data.get("description") or ""),
            "context": str(data.get("context") or ""),
        }
        try:
            existing = get_project(project_id)
            if existing is None:
                create(project_id=project_id, **fields)
            elif callable(update_project) and any(
                str(existing.get(key) or "") != value for key, value in fields.items()
            ):
                update_project(project_id, **fields)
            bridged += 1
        except Exception as exc:  # noqa: BLE001 — bridging must never fail the import
            result["store_bridge_errors"].append(f"{project_id}: {exc}")
    return bridged


def _store_sqlite_conn(store: object) -> tuple[sqlite3.Connection | None, Any]:
    for attr in ("_conn", "_connection"):
        candidate = getattr(store, attr, None)
        if isinstance(candidate, sqlite3.Connection):
            return candidate, getattr(store, "_lock", None)
    frames_repo = getattr(store, "_frames", None)
    if frames_repo is not None:
        candidate = getattr(frames_repo, "_connection", None)
        if isinstance(candidate, sqlite3.Connection):
            return candidate, getattr(frames_repo, "_lock", None)
    return None, None


def _bridge_archive_to_workbench(
    *,
    store: object,
    conn: sqlite3.Connection,
    knowledge: sqlite3.Connection,
    origin: str,
    data_dir: Path,
    blob_paths_by_version: dict[str, tuple[str, int, str | None]],
    result: dict,
) -> None:
    """Bridge historical sessions, messages, cells, memories, and artifacts into Store."""
    sconn, slock = _store_sqlite_conn(store)
    if sconn is None:
        return
    now_ms = int(time.time() * 1000)
    src_tables = _tables(conn)

    def _run_tx() -> None:
        with sconn:
            _bridge_project_timestamps(sconn, conn, src_tables, now_ms)
            root_frames, frame_meta = _bridge_frames(sconn, conn, src_tables, now_ms, result)
            _bridge_messages_and_steps(sconn, conn, src_tables, root_frames, frame_meta, now_ms, result)
            _bridge_execution_log(sconn, conn, src_tables, frame_meta, now_ms, result)
            _bridge_memories_to_store(sconn, knowledge, origin, now_ms, result)
            _bridge_artifacts_to_store(
                sconn, conn, src_tables, data_dir, frame_meta, blob_paths_by_version, now_ms, result
            )

    try:
        if slock is not None:
            with slock:
                _run_tx()
        else:
            _run_tx()
    except Exception as exc:  # noqa: BLE001
        result["store_bridge_errors"].append(f"workbench_bridge: {exc}")


def _bridge_project_timestamps(
    sconn: sqlite3.Connection, conn: sqlite3.Connection, src_tables: set[str], now_ms: int
) -> None:
    if "projects" not in src_tables:
        return
    cols = set(_source_columns(conn, "projects"))
    if "id" not in cols:
        return
    for row in conn.execute('SELECT * FROM "projects"'):
        data = dict(row)
        if data.get("id") is None:
            continue
        pid = f"operon_{data['id']}"
        c_ms = _to_epoch_ms(data.get("created_at"), now_ms)
        u_ms = _to_epoch_ms(data.get("updated_at"), c_ms)
        sconn.execute(
            "UPDATE projects SET created_at = ?, updated_at = ? WHERE project_id = ?",
            (c_ms, u_ms, pid),
        )


def _bridge_frames(
    sconn: sqlite3.Connection,
    conn: sqlite3.Connection,
    src_tables: set[str],
    now_ms: int,
    result: dict,
) -> tuple[set[str], dict[str, dict[str, Any]]]:
    root_frames: set[str] = set()
    frame_meta: dict[str, dict[str, Any]] = {}
    if "frames" not in src_tables:
        return root_frames, frame_meta

    frames_with_artifacts: set[str] = set()
    if "artifacts" in src_tables:
        acols = set(_source_columns(conn, "artifacts"))
        if "root_frame_id" in acols:
            for (rfid,) in conn.execute(
                'SELECT DISTINCT root_frame_id FROM "artifacts" WHERE root_frame_id IS NOT NULL'
            ):
                frames_with_artifacts.add(str(rfid))

    frames_with_messages: set[str] = set()
    if "frame_messages" in src_tables:
        mcols = set(_source_columns(conn, "frame_messages"))
        if "frame_id" in mcols:
            for (fid,) in conn.execute(
                'SELECT DISTINCT frame_id FROM "frame_messages" WHERE frame_id IS NOT NULL'
            ):
                frames_with_messages.add(str(fid))

    bridged = 0
    for row in conn.execute('SELECT * FROM "frames"'):
        data = dict(row)
        if data.get("id") is None:
            continue
        fid = str(data["id"])
        raw_parent = data.get("parent_frame_id")
        parent_id = str(raw_parent) if raw_parent not in (None, "") else None
        raw_root = data.get("root_frame_id")
        root_id = str(raw_root) if raw_root not in (None, "") else fid
        raw_proj = data.get("project_id")
        proj_id = f"operon_{raw_proj}" if raw_proj not in (None, "") else "default"
        conv_type = str(data.get("conversation_type") or "").strip().lower()

        if parent_id is None and conv_type == "uploads":
            if fid not in frames_with_artifacts and fid not in frames_with_messages:
                continue
            name = str(data.get("name") or "").strip() or "项目上传文件"
            task_summary = str(data.get("task_summary") or "").strip() or "原工作台项目级上传文件与参考附件"
        else:
            name = str(data.get("name") or "").strip() or None
            task_summary = str(data.get("task_summary") or "").strip() or None
            if parent_id is None and not name:
                name = (task_summary[:60] if task_summary else f"历史会话 {fid[:8]}")

        raw_status = str(data.get("status") or "done").strip().lower()
        status = "failed" if raw_status in {"failed", "error"} else "done"
        kind = "turn" if parent_id is None else "delegate"
        depth = 0 if parent_id is None else 1
        c_ms = _to_epoch_ms(data.get("created_at"), now_ms)
        u_ms = _to_epoch_ms(data.get("updated_at"), c_ms)
        in_tok = int(data["input_tokens"]) if data.get("input_tokens") is not None else None
        out_tok = int(data["output_tokens"]) if data.get("output_tokens") is not None else None
        cost = float(data["total_cost"]) if data.get("total_cost") is not None else None

        sconn.execute(
            """
            INSERT INTO frames(
                frame_id, parent_id, project_id, root_frame_id, kind, name,
                task_summary, model, effort, status, depth, input_tokens,
                output_tokens, cost_usd, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(frame_id) DO UPDATE SET
                parent_id = excluded.parent_id,
                project_id = excluded.project_id,
                root_frame_id = excluded.root_frame_id,
                kind = excluded.kind,
                name = COALESCE(frames.name, excluded.name),
                task_summary = COALESCE(excluded.task_summary, frames.task_summary),
                model = excluded.model,
                effort = excluded.effort,
                status = excluded.status,
                depth = excluded.depth,
                input_tokens = excluded.input_tokens,
                output_tokens = excluded.output_tokens,
                cost_usd = excluded.cost_usd,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (
                fid, parent_id, proj_id, root_id, kind, name,
                task_summary, data.get("model"), data.get("effort"),
                status, depth, in_tok, out_tok, cost, c_ms, u_ms,
            ),
        )
        if parent_id is None:
            root_frames.add(fid)
            sconn.execute(
                "INSERT OR IGNORE INTO session_branches(branch_id, root_frame_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (fid, fid, c_ms, u_ms),
            )
            sconn.execute(
                "INSERT OR IGNORE INTO session_branch_selection(root_frame_id, current_branch_id, updated_at)"
                " VALUES (?, ?, ?)",
                (fid, fid, u_ms),
            )
        frame_meta[fid] = {
            "root_frame_id": root_id,
            "project_id": proj_id,
            "conversation_type": conv_type,
            "created_at": c_ms,
            "updated_at": u_ms,
        }
        bridged += 1

    result["store_frames_bridged"] = bridged
    return root_frames, frame_meta


def _format_user_text_and_refs(text: str) -> tuple[str, list[dict[str, str]]]:
    """Convert Operon leading attachment JSON envelopes into readable attachments."""
    lines = text.splitlines()
    attachments: list[dict[str, str]] = []
    idx = 0
    while idx < len(lines):
        candidate = lines[idx].strip()
        if not candidate.startswith('{"type":"attachment"'):
            break
        try:
            obj = json.loads(candidate)
        except ValueError:
            break
        if not isinstance(obj, dict) or obj.get("type") != "attachment":
            break
        fname = str(obj.get("filename") or "attachment")
        vid = str(obj.get("version_id") or "")
        aid = str(obj.get("id") or "")
        attachments.append({"filename": fname, "version_id": vid, "artifact_id": aid})
        idx += 1

    remainder = "\n".join(lines[idx:]).strip()
    if not attachments:
        return text.strip(), []
    chips = []
    for att in attachments:
        if att["version_id"]:
            chips.append(f"📎 [{att['filename']}](/api/v1/artifacts/versions/{att['version_id']})")
        else:
            chips.append(f"📎 {att['filename']}")
    header = "\n".join(chips)
    return (f"{header}\n\n{remainder}" if remainder else header), attachments


def _bridge_messages_and_steps(
    sconn: sqlite3.Connection,
    conn: sqlite3.Connection,
    src_tables: set[str],
    root_frames: set[str],
    frame_meta: dict[str, dict[str, Any]],
    now_ms: int,
    result: dict,
) -> None:
    if "frame_messages" not in src_tables or not root_frames:
        return
    mcols = set(_source_columns(conn, "frame_messages"))
    if not {"frame_id", "idx", "msg_json"}.issubset(mcols):
        return

    msg_bridged = 0
    step_bridged = 0
    for fid in sorted(root_frames):
        meta = frame_meta.get(fid) or {}
        if meta.get("conversation_type") == "uploads":
            continue
        rows = conn.execute(
            'SELECT idx, msg_json FROM "frame_messages" WHERE frame_id = ? ORDER BY idx ASC',
            (fid,),
        ).fetchall()
        if not rows:
            continue

        c_ms = int(meta.get("created_at") or now_ms)
        u_ms = max(c_ms, int(meta.get("updated_at") or c_ms))
        span = max(1, len(rows))

        cleaned_msgs: list[tuple[str, str, dict | None, int]] = []
        cleaned_steps: list[tuple[str, str, str | None, dict | None, int]] = []

        for pos, r in enumerate(rows):
            raw_json = r["msg_json"]
            if not raw_json:
                continue
            try:
                msg = json.loads(raw_json)
            except (TypeError, ValueError):
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("_harness_notice") or msg.get("_system_hint"):
                continue

            ts = _to_epoch_ms(
                msg.get("timestamp") or msg.get("created_at"),
                c_ms + int((u_ms - c_ms) * pos / span),
            )
            role = str(msg.get("role") or "")
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                blocks: list[Any] = [{"type": "text", "text": raw_content}]
            elif isinstance(raw_content, list):
                blocks = raw_content
            else:
                continue

            if role == "user":
                parts: list[str] = []
                refs: list[dict[str, str]] = []
                for b in blocks:
                    if not isinstance(b, dict) or b.get("type") != "text" or b.get("_viewport_stub"):
                        continue
                    t = str(b.get("text") or "").strip()
                    if (
                        not t
                        or t.startswith("[System] ")
                        or t.startswith("[Memory] ")
                        or t.startswith("<system-reminder>")
                    ):
                        continue
                    formatted, att_refs = _format_user_text_and_refs(t)
                    if formatted:
                        parts.append(formatted)
                        refs.extend(att_refs)
                if parts:
                    body = "\n\n".join(parts)
                    m_meta = {"imported_from": "operon"}
                    if refs:
                        m_meta["attachments"] = refs
                    cleaned_msgs.append(("user", body, m_meta, ts))

            elif role == "assistant":
                parts = []
                for b in blocks:
                    if not isinstance(b, dict):
                        continue
                    btype = b.get("type")
                    if btype == "text":
                        t = str(b.get("text") or "").strip()
                        if t and t != "[results elided]":
                            parts.append(t)
                    elif btype == "tool_use":
                        tname = str(b.get("name") or "tool")
                        tinput = b.get("input") if isinstance(b.get("input"), dict) else {}
                        desc = str(tinput.get("human_description") or tname)[:200]
                        skind = _TOOL_KIND_MAP.get(tname.lower(), "code")
                        # Keep step input compact so large code blobs don't bloat frame_steps.
                        compact_in = {
                            k: (v[:400] + "…" if isinstance(v, str) and len(v) > 400 else v)
                            for k, v in list(tinput.items())[:8]
                        }
                        cleaned_steps.append((skind, desc, tname, compact_in, ts))
                if parts:
                    cleaned_msgs.append(("assistant", "\n\n".join(parts), {"imported_from": "operon"}, ts))

        # Remove any trailing stale operon_msg_* rows from an earlier import of this session,
        # without touching live messages created later in OpenSciDesk (m-*).
        sconn.execute(
            "DELETE FROM messages WHERE root_frame_id = ? AND message_id LIKE 'operon_msg_%'",
            (fid,),
        )
        for seq, (role, content, m_meta, ts) in enumerate(cleaned_msgs):
            mid = f"operon_msg_{fid}_{seq}"
            sconn.execute(
                """
                INSERT INTO messages(
                    message_id, root_frame_id, branch_id, frame_id,
                    seq, role, content, metadata, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mid,
                    fid,
                    fid,
                    fid,
                    seq,
                    role,
                    content,
                    json.dumps(m_meta, ensure_ascii=False) if m_meta else None,
                    ts,
                ),
            )
            msg_bridged += 1

        sconn.execute(
            "DELETE FROM frame_steps WHERE frame_id = ? AND step_id LIKE 'operon_step_%'",
            (fid,),
        )
        for s_seq, (skind, title, summary, s_in, ts) in enumerate(cleaned_steps):
            sid = f"operon_step_{fid}_{s_seq}"
            sconn.execute(
                """
                INSERT INTO frame_steps(
                    step_id, frame_id, seq, kind, title, summary,
                    input, output, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 'done', ?, ?)
                """,
                (
                    sid,
                    fid,
                    s_seq,
                    skind,
                    title,
                    summary,
                    json.dumps(s_in, ensure_ascii=False, default=str) if s_in else None,
                    ts,
                    ts,
                ),
            )
            step_bridged += 1

    result["store_messages_bridged"] = msg_bridged
    result["store_steps_bridged"] = step_bridged


def _normalize_cell_file_list(raw: Any) -> str:
    """Normalize Operon `files_read` / `files_written` into a JSON `list[str]`."""
    parsed: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return "[]"
        try:
            parsed = json.loads(text)
        except ValueError:
            return json.dumps([os.path.basename(text)])
    if isinstance(parsed, dict):
        parsed = parsed.get("files") or parsed.get("paths") or []
    if not isinstance(parsed, list):
        return "[]"
    out: list[str] = []
    for item in parsed:
        candidate = ""
        if isinstance(item, str):
            candidate = item.strip()
        elif isinstance(item, dict):
            candidate = str(
                item.get("filename") or item.get("name") or item.get("path") or ""
            ).strip()
        if not candidate:
            continue
        name = os.path.basename(candidate) or candidate
        if name not in out:
            out.append(name)
    return json.dumps(out, ensure_ascii=False)


def _bridge_execution_log(
    sconn: sqlite3.Connection,
    conn: sqlite3.Connection,
    src_tables: set[str],
    frame_meta: dict[str, dict[str, Any]],
    now_ms: int,
    result: dict,
) -> None:
    if "execution_log" not in src_tables:
        return
    ecols = set(_source_columns(conn, "execution_log"))
    if "id" not in ecols:
        return

    bridged = 0
    for row in conn.execute('SELECT * FROM "execution_log"'):
        data = dict(row)
        if data.get("id") is None:
            continue
        cid = str(data["id"])
        fid = str(data["frame_id"]) if data.get("frame_id") not in (None, "") else None
        fmeta = frame_meta.get(fid or "") or {}
        root_id = str(fmeta.get("root_frame_id") or fid or "") or None
        proj_id = str(fmeta.get("project_id") or "default")
        code = str(data.get("source") or data.get("code") or "")
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()[:16]
        cell_idx = int(data["cell_index"]) if data.get("cell_index") is not None else 0
        lang = str(data.get("language") or "python").lower()
        kernel_id = str(data.get("conda_env") or data.get("kernel_id") or lang)
        raw_exit = str(data.get("exit_status") or "ok").lower()
        status = "error" if raw_exit in {"error", "failed"} else "ok"
        stdout = data.get("stdout")
        stderr = data.get("stderr")
        error = (str(stderr)[:1000] if status == "error" and stderr else None)
        files_read = _normalize_cell_file_list(data.get("files_read"))
        files_written = _normalize_cell_file_list(data.get("files_written"))
        c_ms = _to_epoch_ms(data.get("created_at"), now_ms)

        sconn.execute(
            """
            INSERT INTO execution_log(
                producing_cell_id, frame_id, root_frame_id, project_id,
                cell_seq, cell_index, state_revision, kernel_id, language,
                status, origin, code, code_hash, visibility, pin, replay_policy,
                stdout, stderr, error, figures, files_read, files_written,
                interrupted, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'scientific', 0, 'conditional', ?, ?, ?, '[]', ?, ?, 0, ?)
            ON CONFLICT(producing_cell_id) DO UPDATE SET
                frame_id = excluded.frame_id,
                root_frame_id = excluded.root_frame_id,
                project_id = excluded.project_id,
                code = excluded.code,
                stdout = excluded.stdout,
                stderr = excluded.stderr,
                status = excluded.status,
                files_read = excluded.files_read,
                files_written = excluded.files_written,
                created_at = excluded.created_at
            """,
            (
                cid, fid, root_id, proj_id,
                cell_idx, cell_idx, cell_idx, kernel_id, lang,
                status, str(data.get("origin") or "agent"), code, code_hash,
                stdout, stderr, error, files_read, files_written,
                c_ms,
            ),
        )
        bridged += 1
        cenv = str(data.get("conda_env") or "").strip()
        if root_id and cenv:
            mapped_env = "python" if cenv == "_operon" else cenv
            if _SAFE_ENV_NAME.fullmatch(mapped_env):
                sconn.execute(
                    "UPDATE frames SET runtime_env = CASE "
                    "WHEN runtime_env IS NULL OR runtime_env = '' OR runtime_env = 'python' "
                    "THEN ? ELSE runtime_env END WHERE frame_id = ?",
                    (mapped_env, root_id),
                )

    sconn.execute(
        "UPDATE frames SET runtime_env = 'python' "
        "WHERE parent_id IS NULL AND (runtime_env IS NULL OR runtime_env = '')"
    )
    result["store_cells_bridged"] = bridged


def _bridge_memories_to_store(
    sconn: sqlite3.Connection,
    knowledge: sqlite3.Connection,
    origin: str,
    now_ms: int,
    result: dict,
) -> None:
    # Project from the canonical imported rows so a later import cannot
    # resurrect a locally superseded copy in the workbench.
    bridged = 0
    for row in knowledge.execute("SELECT * FROM osd_memories WHERE source_origin=?", (origin,)):
        memory = dict(row)
        mem_id = imported_store_id(memory["source_id"])
        if memory["superseded_by"] is not None:
            sconn.execute("DELETE FROM memories WHERE memory_id=?", (mem_id,))
            continue
        if not str(memory.get("body") or "").strip():
            continue
        proj_id, block, body = workbench_projection(memory)
        c_ms = _to_epoch_ms(memory.get("created_at"), now_ms)
        u_ms = _to_epoch_ms(memory.get("updated_at"), c_ms)

        sconn.execute(
            """
            INSERT INTO memories(memory_id, project_id, block, content, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(memory_id) DO UPDATE SET
                project_id = excluded.project_id,
                block = excluded.block,
                content = excluded.content,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (mem_id, proj_id, block, body, c_ms, u_ms),
        )
        bridged += 1

    result["store_memories_bridged"] = bridged
    if bridged > 0:
        now_ms = int(time.time() * 1000)
        sconn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            SELECT 'memory_enabled', '1', ?
            WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key = 'memory_enabled')
            """,
            (now_ms,),
        )


def _bridge_artifacts_to_store(
    sconn: sqlite3.Connection,
    conn: sqlite3.Connection,
    src_tables: set[str],
    data_dir: Path,
    frame_meta: dict[str, dict[str, Any]],
    blob_paths_by_version: dict[str, tuple[str, int, str | None]],
    now_ms: int,
    result: dict,
) -> None:
    if "artifacts" not in src_tables:
        return
    acols = set(_source_columns(conn, "artifacts"))
    if "id" not in acols:
        return

    # Index source versions by artifact_id first so artifacts get their latest content_type
    # and workspace paths deterministically.
    versions_by_artifact: dict[str, list[dict[str, Any]]] = {}
    if "artifact_versions" in src_tables:
        for vrow in conn.execute('SELECT * FROM "artifact_versions"'):
            vdata = dict(vrow)
            if vdata.get("id") is None or vdata.get("artifact_id") is None:
                continue
            versions_by_artifact.setdefault(str(vdata["artifact_id"]), []).append(vdata)

    workspaces_root = data_dir / "agent-workspaces"
    used_ws_names: dict[str, set[str]] = {}
    art_bridged = 0
    ver_bridged = 0

    for row in conn.execute('SELECT * FROM "artifacts"'):
        data = dict(row)
        if data.get("id") is None:
            continue
        aid = str(data["id"])
        raw_proj = data.get("project_id")
        raw_root = data.get("root_frame_id")
        root_id = str(raw_root) if raw_root not in (None, "") else None
        if raw_proj not in (None, ""):
            proj_id = f"operon_{raw_proj}"
        elif root_id and root_id in frame_meta:
            proj_id = str(frame_meta[root_id]["project_id"])
        else:
            proj_id = "default"

        filename = str(data.get("filename") or f"artifact_{aid[:8]}")
        is_upload = 1 if data.get("is_user_upload") else 0
        raw_prio = data.get("priority")
        priority = int(raw_prio) if isinstance(raw_prio, int) and not isinstance(raw_prio, bool) else 0
        c_ms = _to_epoch_ms(data.get("created_at"), now_ms)
        latest_vid = str(data["latest_version_id"]) if data.get("latest_version_id") not in (None, "") else None

        vlist = versions_by_artifact.get(aid, [])
        vlist.sort(key=lambda item: int(item.get("version_number") or 0))
        if not latest_vid and vlist:
            latest_vid = str(vlist[-1]["id"])

        latest_ctype: str | None = None
        for v in vlist:
            if str(v["id"]) == latest_vid and v.get("content_type"):
                latest_ctype = str(v["content_type"])
                break
        if latest_ctype is None and vlist and vlist[-1].get("content_type"):
            latest_ctype = str(vlist[-1]["content_type"])

        # Allocate workspace path strictly inside <data_dir>/agent-workspaces/<safe_id>/
        workspaces_root_resolved = workspaces_root.resolve(strict=False)
        safe_ws_comp = _safe_path_component(root_id or proj_id)
        ws_dir = (workspaces_root_resolved / safe_ws_comp).resolve(strict=False)
        try:
            ws_dir.relative_to(workspaces_root_resolved)
            ws_dir_safe = ws_dir != workspaces_root_resolved
        except ValueError:
            ws_dir_safe = False
        if not ws_dir_safe:
            result["store_bridge_errors"].append(f"{aid}: unsafe workspace path component")
            continue
        safe_fn = _safe_name(filename)
        taken = used_ws_names.setdefault(str(ws_dir), set())
        ws_name = safe_fn
        if ws_name in taken:
            stem, ext = os.path.splitext(safe_fn)
            ws_name = f"{stem}_{aid[:8]}{ext}"
        taken.add(ws_name)
        ws_file = (ws_dir / ws_name).resolve(strict=False)
        try:
            ws_file.relative_to(ws_dir)
        except ValueError:
            result["store_bridge_errors"].append(f"{aid}: unsafe workspace filename")
            continue

        u_ms = c_ms
        for v in vlist:
            vid = str(v["id"])
            vc_ms = _to_epoch_ms(v.get("created_at"), c_ms)
            u_ms = max(u_ms, vc_ms)
            blob_info = blob_paths_by_version.get(vid)
            snap_path = blob_info[0] if blob_info else None
            size_bytes = (
                blob_info[1]
                if blob_info
                else (int(v["size_bytes"]) if v.get("size_bytes") is not None else 0)
            )
            checksum = (
                blob_info[2]
                if blob_info
                else _normalize_checksum(v.get("checksum"))
            )
            if snap_path and vid == latest_vid:
                ws_dir.mkdir(parents=True, exist_ok=True)
                if not ws_file.exists():
                    shutil.copy2(snap_path, ws_file)
            live_path = str(ws_file) if (snap_path and vid == latest_vid) else (snap_path or str(ws_file))
            vfid = str(v["frame_id"]) if v.get("frame_id") not in (None, "") else root_id
            pcell = str(v["producing_cell_id"]) if v.get("producing_cell_id") not in (None, "") else None

            sconn.execute(
                """
                INSERT INTO artifact_versions(
                    version_id, artifact_id, filename, content_type, size_bytes,
                    checksum, path, snapshot_path, producing_cell_id, frame_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version_id) DO UPDATE SET
                    artifact_id = excluded.artifact_id,
                    filename = excluded.filename,
                    content_type = excluded.content_type,
                    size_bytes = excluded.size_bytes,
                    checksum = COALESCE(excluded.checksum, artifact_versions.checksum),
                    path = excluded.path,
                    snapshot_path = COALESCE(excluded.snapshot_path, artifact_versions.snapshot_path),
                    producing_cell_id = excluded.producing_cell_id,
                    frame_id = excluded.frame_id,
                    created_at = excluded.created_at
                """,
                (
                    vid, aid, filename, v.get("content_type") or latest_ctype,
                    size_bytes, checksum, live_path, snap_path, pcell, vfid, vc_ms,
                ),
            )
            ver_bridged += 1

        sconn.execute(
            """
            INSERT INTO artifacts(
                artifact_id, project_id, root_frame_id, filename, content_type,
                is_user_upload, priority, latest_version_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(artifact_id) DO UPDATE SET
                project_id = excluded.project_id,
                root_frame_id = excluded.root_frame_id,
                filename = excluded.filename,
                content_type = excluded.content_type,
                is_user_upload = excluded.is_user_upload,
                priority = excluded.priority,
                latest_version_id = excluded.latest_version_id,
                created_at = excluded.created_at,
                updated_at = excluded.updated_at
            """,
            (
                aid, proj_id, root_id, filename, latest_ctype,
                is_upload, priority, latest_vid, c_ms, u_ms,
            ),
        )
        art_bridged += 1

    result["store_artifacts_bridged"] = art_bridged
    result["store_artifact_versions_bridged"] = ver_bridged
