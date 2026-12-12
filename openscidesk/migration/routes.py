"""HTTP routes for ``/api/v1/osd/migration/*``.

The lazy router (``openscidesk.router``) dispatches here with ``rest`` holding
everything after ``/osd/migration`` — ``"/import-operon"``, ``"/stats"``, ``""``
for the bare prefix. Bodies are read through ``handler._body()`` (the gateway
already rejects malformed JSON); responses go through ``handler._json()``,
which enriches non-200 bodies with ``code``/``request_id``/``status``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from openai4s.server import team_policy

from openscidesk.migration.archive_search import SEARCH_KINDS, search_archive
from openscidesk.migration.evidence_memory import (
    EvidenceMemory,
    connect_knowledge_db,
    default_data_dir,
    knowledge_db_path,
    normalized_scope,
    validate_grounding,
)
from openscidesk.migration.operon_importer import import_operon_sqlite

_KNOWN_METHODS = {
    "/import-operon": {"POST"},
    "/stats": {"GET"},
    "/memories": {"GET", "POST"},
    "/memories/supersede": {"POST"},
    "/memories/recall": {"POST"},
    "/search": {"GET"},
}

_COUNT_TABLES = (
    ("projects", "osd_projects"),
    ("memories", "osd_memories"),
    ("frames", "osd_frames"),
    ("messages", "osd_frame_messages"),
    ("compaction_slices", "osd_compaction_archives"),
    ("artifacts", "osd_artifacts"),
    ("artifact_versions", "osd_artifact_versions"),
    ("compute_runbooks", "osd_compute_runbooks"),
)

# Importing an archive rewrites the shared knowledge database every member
# reads, and writes rows into the store *as itself* (projects, frames,
# messages, memories). It is the same class as `/skills/import`: an
# instance-global mutation, so it stays admin-only. Stats and search stay
# open for the reads the archive pane needs.
_ADMIN_ONLY_METHODS = {"/import-operon": {"POST"}}


class _HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _identity(handler: Any) -> Any:
    return getattr(handler, "_team_identity", None)


def _require_admin(handler: Any) -> None:
    if not team_policy.may_change_instance_config(handler):
        raise _HttpError(403, "administrator permission required")


def _requester(handler: Any, store: Any) -> tuple[Any, Any] | None:
    """``(store, identity)`` when a scope decision is actually needed."""
    identity = _identity(handler)
    if identity is None or getattr(identity, "is_admin", False) or store is None:
        return None
    return store, identity


def _norm_opt_scope(scope: Any) -> str | None:
    if scope is None:
        return None
    if isinstance(scope, str) and not scope.strip():
        return None
    return normalized_scope(scope)


def _guard_project(
    handler: Any,
    store: Any,
    project_id: str | None,
    scope: str | None = None,
    *,
    implicit_default: bool = True,
) -> None:
    """A project-addressed memory write/read, mirroring the gateway's
    `_team_guard_memory_scope`: standing context rides into every turn of
    the project, so non-participation is answered as non-existence.

    `scope="profile"` is the whole-instance tier (it is injected into every
    project's prompt), so it is the operator's, like `GLOBAL_MEMORY_SCOPES`
    in `team_policy`. An omitted project otherwise means the seeded
    `default` project, which stays open exactly as it does for the
    workbench memory routes. A route that resolves its scope from an
    existing row passes `implicit_default=False`, because there an omitted
    project means "the row's", not `default`.
    """
    norm_scope = _norm_opt_scope(scope)
    context = _requester(handler, store)
    if context is None:
        return
    store, identity = context
    if norm_scope == "profile":
        raise _HttpError(403, "administrator permission required")
    if project_id is None and not implicit_default:
        return
    target = str(project_id) if project_id else "default"
    if not team_policy.may_use_memory_scope(store, identity, target):
        raise _HttpError(404, "project not found")


def _guard_frame(handler: Any, store: Any, frame_id: str | None) -> None:
    context = _requester(handler, store)
    if context is None or not frame_id:
        return
    store, identity = context
    frame = store.get_frame(str(frame_id))
    root = (frame or {}).get("root_frame_id") or str(frame_id)
    if frame is None or not team_policy.may_use_session(store, identity, str(root)):
        raise _HttpError(404, "session not found")


def _guard_artifact(handler: Any, store: Any, artifact_id: str | None) -> None:
    context = _requester(handler, store)
    if context is None or not artifact_id:
        return
    store, identity = context
    try:
        artifact = store.get_artifact(str(artifact_id))
    except Exception:  # noqa: BLE001 — undecidable is refused
        artifact = None
    root = (artifact or {}).get("root_frame_id")
    if not root or not team_policy.may_use_session(store, identity, str(root)):
        raise _HttpError(404, "artifact not found")


def _visible_rows(
    handler: Any, store: Any, rows: list[dict], scope: str | None = None
) -> list[dict]:
    """Drop rows whose project the caller does not participate in.

    The cross-project views (no `project_id=`) are a real feature, so they
    are filtered rather than refused: a member keeps the reads of their own
    projects and never sees another team's standing context.
    """
    norm_scope = _norm_opt_scope(scope)
    context = _requester(handler, store)
    if context is None:
        return rows
    store, identity = context
    if norm_scope == "profile":
        raise _HttpError(403, "administrator permission required")
    kept = []
    for row in rows:
        if str(row.get("scope") or "").strip().lower() == "profile":
            continue
        if team_policy.may_use_memory_scope(store, identity, row.get("project_id")):
            kept.append(row)
    return kept


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    data_dir = _data_dir(cfg)
    rest = (rest or "/").rstrip("/") or "/"
    try:
        if rest == "/":
            if method != "GET":
                raise _HttpError(405, f"method {method} is not allowed for /osd/migration")
            payload, status = _overview(), 200
        elif rest in _KNOWN_METHODS:
            if method not in _KNOWN_METHODS[rest]:
                raise _HttpError(405, f"method {method} is not allowed for {rest}")
            if method in _ADMIN_ONLY_METHODS.get(rest, ()):
                _require_admin(handler)
            payload, status = _dispatch(handler, method, rest, query, data_dir, store)
        else:
            raise _HttpError(404, f"unknown migration route: {rest}")
    except _HttpError as exc:
        payload, status = {"error": str(exc)}, exc.status
    except KeyError as exc:
        payload, status = {"error": str(exc.args[0] if exc.args else "not found")}, 404
    except (TypeError, ValueError, FileNotFoundError) as exc:
        payload, status = {"error": str(exc)}, 400
    except RuntimeError as exc:
        payload, status = {"error": str(exc)}, 500
    except (OSError, sqlite3.Error) as exc:
        payload, status = {"error": f"migration storage error: {exc}"}, 500
    handler._json(payload, status)
    return True


def _dispatch(
    handler: Any, method: str, rest: str, query: dict, data_dir: Path, store: Any
) -> tuple[dict, int]:
    if rest == "/import-operon":
        body = _request_body(handler)
        db_path = body.get("db_path")
        if not isinstance(db_path, str) or not db_path.strip():
            raise ValueError("db_path is required")
        result = import_operon_sqlite(
            source_db_path=db_path.strip(), data_dir=data_dir, store=store
        )
        return {"ok": True, "result": result}, 200
    if rest == "/stats":
        return _stats_payload(data_dir), 200
    if rest == "/memories":
        memory = EvidenceMemory(data_dir, store=store)
        if method == "GET":
            tier = _q1(query, "tier")
            project_id = _q1(query, "project_id")
            frame_id = _q1(query, "frame_id")
            artifact_id = _q1(query, "artifact_id")
            scope = _norm_opt_scope(_q1(query, "scope"))
            if (
                scope == "profile"
                or project_id is not None
                or frame_id is not None
                or artifact_id is not None
            ):
                _guard_project(handler, store, project_id, scope)
                _guard_frame(handler, store, frame_id)
                _guard_artifact(handler, store, artifact_id)
            rows = memory.list_memories(
                project_id=project_id,
                tier=tier,
                scope=scope,
                artifact_id=artifact_id,
                frame_id=frame_id,
                evidence_refs=query.get("evidence_refs"),
                include_superseded=_q1(query, "include_superseded")
                in ("1", "true", "yes"),
            )
            if project_id is None and frame_id is None and artifact_id is None:
                rows = _visible_rows(handler, store, rows, scope)
            elif _requester(handler, store) is not None:
                rows = [
                    r for r in rows
                    if str(r.get("scope") or "").strip().lower() != "profile"
                ]
            return {"ok": True, "memories": rows}, 200
        body = _request_body(handler)
        validate_grounding(
            body.get("evidence_tier", "observed"),
            body.get("evidence_refs"),
            body.get("evidence"),
        )
        norm_scope = _norm_opt_scope(body.get("scope"))
        _guard_project(handler, store, body.get("project_id"), norm_scope)
        _guard_frame(handler, store, body.get("frame_id"))
        _guard_frame(handler, store, body.get("source_frame_id"))
        _guard_artifact(handler, store, body.get("artifact_id"))
        return {
            "ok": True,
            "memory": memory.add_memory(
                body=body.get("body"),
                evidence_tier=body.get("evidence_tier", "observed"),
                project_id=body.get("project_id"),
                origin=body.get("origin"),
                category=body.get("category"),
                scope=norm_scope or "project",
                artifact_id=body.get("artifact_id"),
                frame_id=body.get("frame_id"),
                source_frame_id=body.get("source_frame_id"),
                evidence=body.get("evidence"),
                evidence_refs=body.get("evidence_refs"),
            ),
        }, 200
    if rest == "/memories/supersede":
        body = _request_body(handler)
        if body.get("old_id") is None:
            raise ValueError("old_id is required")
        validate_grounding(
            body.get("evidence_tier"), body.get("evidence_refs"), body.get("evidence")
        )
        norm_scope = _norm_opt_scope(body.get("scope"))
        _guard_project(
            handler,
            store,
            body.get("project_id"),
            norm_scope,
            implicit_default=False,
        )
        _guard_frame(handler, store, body.get("frame_id"))
        _guard_artifact(handler, store, body.get("artifact_id"))
        memory = EvidenceMemory(data_dir, store=store)
        existing = memory.get_memory(body["old_id"])
        if existing is not None:
            # The replacement inherits the old row's scope, so the caller
            # must own *that* scope even when the body omits it.
            _guard_project(
                handler,
                store,
                existing.get("project_id"),
                _norm_opt_scope(existing.get("scope")),
            )
            _guard_frame(handler, store, existing.get("frame_id"))
            _guard_artifact(handler, store, existing.get("artifact_id"))
        return {
            "ok": True,
            "memory": memory.supersede_memory(
                body["old_id"],
                body.get("new_body"),
                body.get("evidence_tier"),
                project_id=body.get("project_id"),
                scope=norm_scope,
                artifact_id=body.get("artifact_id"),
                frame_id=body.get("frame_id"),
                evidence=body.get("evidence"),
                evidence_refs=body.get("evidence_refs"),
            ),
        }, 200
    if rest == "/memories/recall":
        body = _request_body(handler)
        _guard_project(
            handler, store, body.get("project_id"), _norm_opt_scope(body.get("scope"))
        )
        _guard_frame(handler, store, body.get("frame_id"))
        for artifact_id in body.get("artifact_ids") or ():
            _guard_artifact(handler, store, artifact_id)
        memory = EvidenceMemory(data_dir)
        args = dict(
            project_id=body.get("project_id"),
            frame_id=body.get("frame_id"),
            artifact_ids=body.get("artifact_ids") or (),
            limit=int(body.get("limit", 6)),
        )
        query_text = body.get("query_text") or body.get("query") or ""
        return {
            "ok": True,
            "recall": memory.recall_for_turn(
                query_text,
                max_chars=min(2000, int(body.get("max_chars", 2000))),
                include_profile=(_requester(handler, store) is None),
                **args,
            ),
        }, 200
    if rest == "/search":
        q = _q1(query, "q")
        if not q:
            raise ValueError("query parameter q is required")
        kind = _q1(query, "kind")
        if kind is not None and kind not in SEARCH_KINDS:
            raise ValueError(f"kind must be one of {list(SEARCH_KINDS)}")
        limit_raw = _q1(query, "limit")
        limit = int(limit_raw) if limit_raw and str(limit_raw).isdigit() else 20
        project_id = _q1(query, "project_id")
        if project_id is not None:
            _guard_project(handler, store, project_id)
        results = search_archive(
            data_dir,
            q,
            project_id=project_id,
            kind=kind,
            limit=limit,
            include_profile=(_requester(handler, store) is None),
        )
        if project_id is None:
            results = _visible_rows(handler, store, results)
        return {"ok": True, "query": q, "results": results}, 200
    raise _HttpError(404, f"unknown migration route: {rest}")


def _overview() -> dict:
    routes = sorted(
        f"{allowed_method} /api/v1/osd/migration{rest}"
        for rest, allowed in _KNOWN_METHODS.items()
        for allowed_method in allowed
    )
    return {"ok": True, "product": "openscidesk-migration", "routes": routes}


def _stats_payload(data_dir: Path) -> dict:
    from openscidesk.migration.archive_search import fts_available

    db_path = knowledge_db_path(data_dir)
    payload: dict = {
        "ok": True,
        "knowledge_db": str(db_path),
        "exists": db_path.exists(),
        "fts_available": fts_available(),
    }
    if not db_path.exists():
        return payload
    conn = connect_knowledge_db(data_dir)
    try:
        payload["counts"] = {
            name: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for name, table in _COUNT_TABLES
        }
        row = conn.execute(
            "SELECT source_db, source_sha256, imported_at, counts_json"
            " FROM osd_import_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            last = {
                "source_db": row["source_db"],
                "source_sha256": row["source_sha256"],
                "imported_at": row["imported_at"],
            }
            try:
                last["counts"] = json.loads(row["counts_json"] or "{}")
            except ValueError:
                last["counts"] = {}
            payload["last_import"] = last
    finally:
        conn.close()
    return payload


def _data_dir(cfg: Any) -> Path:
    data_dir = getattr(cfg, "data_dir", None)
    if data_dir:
        return Path(data_dir).expanduser()
    return default_data_dir()


def _request_body(handler: Any) -> dict:
    reader = getattr(handler, "_body", None)
    if callable(reader):
        body = reader()
        if body is None:
            return {}
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
        return body
    return {}


def _q1(query: dict, name: str) -> str | None:
    value = (query or {}).get(name)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if value is None:
        return None
    return str(value) or None
