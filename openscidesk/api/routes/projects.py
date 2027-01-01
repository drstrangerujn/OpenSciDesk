"""openscidesk/api/routes/projects.py - project CRUD, memories, and project run ledger."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import (
    MemoryCreateBody,
    MemoryPatchBody,
    ProjectCreate,
    ProjectPatch,
)
from openscidesk.api.http_util import (
    decode_body,
    get_ctx,
    get_project_or_404,
    is_synthetic_uri_root,
    map_db_error,
    parse_int_param,
    row_dict,
)
from openscidesk.api.security import ApiHttpError, conflict_error, json_response
from openscidesk.control.ledger import now_ms
from openscidesk.store import DbError


async def list_projects(request: Request) -> Response:
    ctx = get_ctx(request)
    include_archived = request.query_params.get("archived") in ("1", "true", "yes")
    if include_archived:
        rows = ctx.store.fetchall("SELECT * FROM project ORDER BY created_at DESC")
    else:
        rows = ctx.store.fetchall(
            "SELECT * FROM project WHERE archived_at IS NULL ORDER BY created_at DESC"
        )
    return json_response({"items": [row_dict(r) for r in rows], "next": None})


async def create_project(request: Request) -> Response:
    ctx = get_ctx(request)
    body: ProjectCreate = await decode_body(request, ProjectCreate)
    if not (1 <= len(body.name.strip()) <= 200):
        raise ApiHttpError(
            422, "validation_error", "Project name must be 1..200 characters."
        )
    rp = body.root_path
    if not rp or not rp.strip() or "\x00" in rp:
        raise ApiHttpError(
            422, "validation_error", "Project root_path must not be empty."
        )
    if not is_synthetic_uri_root(rp) and not Path(rp).is_absolute():
        raise ApiHttpError(
            422,
            "validation_error",
            "Project root_path must be an absolute path.",
        )
    pid = f"p_{uuid.uuid4().hex[:12]}"
    stamp = now_ms()
    try:
        with ctx.store.tx() as db:
            db.execute(
                """INSERT INTO project (id, name, root_path, data_class, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (pid, body.name.strip(), rp, body.data_class, stamp),
            )
            row = db.execute("SELECT * FROM project WHERE id = ?", (pid,)).fetchone()
    except DbError as exc:
        raise map_db_error(exc) from exc
    return json_response(row_dict(row), status_code=201)


async def get_project(request: Request) -> Response:
    ctx = get_ctx(request)
    row = get_project_or_404(ctx.store, request.path_params["pid"])
    return json_response(row_dict(row))


async def patch_project(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    row = get_project_or_404(ctx.store, pid)
    body: ProjectPatch = await decode_body(request, ProjectPatch)
    name = row["name"] if body.name is None else body.name.strip()
    root_path = str(row["root_path"])
    if body.root_path is not None:
        rp = body.root_path
        if not rp or not rp.strip() or "\x00" in rp or is_synthetic_uri_root(rp):
            raise ApiHttpError(
                422,
                "validation_error",
                "Project root_path must be an existing local absolute directory.",
            )
        candidate = Path(rp)
        if not candidate.is_absolute():
            raise ApiHttpError(
                422,
                "validation_error",
                "Project root_path must be an absolute path.",
            )
        try:
            if not candidate.exists() or not candidate.is_dir():
                raise ApiHttpError(
                    422,
                    "validation_error",
                    f"Project root_path does not exist or is not a directory: {rp!r}",
                )
            root_path = str(candidate.resolve())
        except OSError as exc:
            raise ApiHttpError(
                422,
                "validation_error",
                f"Invalid project root_path: {rp!r}",
            ) from exc
    data_class = row["data_class"] if body.data_class is None else body.data_class
    archived_at = row["archived_at"]
    if body.archived is True and archived_at is None:
        archived_at = now_ms()
    elif body.archived is False:
        archived_at = None
    try:
        with ctx.store.tx() as db:
            if body.root_path is not None:
                active_turn = db.execute(
                    """SELECT t.id FROM turn t
                       JOIN session s ON s.id = t.session_id
                       WHERE s.project_id = ? AND t.status IN ('running', 'waiting')
                       LIMIT 1""",
                    (pid,),
                ).fetchone()
                if active_turn is not None:
                    raise conflict_error(
                        "turn_active",
                        "Cannot change project root_path while a turn is active.",
                        detail={"active_turn_id": str(active_turn["id"])},
                    )
                project_sids = [
                    str(r["id"])
                    for r in db.execute(
                        "SELECT id FROM session WHERE project_id = ?", (pid,)
                    ).fetchall()
                ]
                if any(
                    kid.startswith(f"k_{sid}_")
                    for kid in ctx.active_kernels
                    for sid in project_sids
                ) or any(sid in ctx.active_cell_sessions for sid in project_sids):
                    raise conflict_error(
                        "turn_active",
                        "Cannot change project root_path while a kernel or cell is active.",
                    )
            db.execute(
                "UPDATE project SET name = ?, root_path = ?, data_class = ?, archived_at = ? WHERE id = ?",
                (name, root_path, data_class, archived_at, pid),
            )
            updated = db.execute(
                "SELECT * FROM project WHERE id = ?", (pid,)
            ).fetchone()
    except DbError as exc:
        raise map_db_error(exc) from exc
    return json_response(row_dict(updated))


async def delete_project(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    stamp = now_ms()
    try:
        with ctx.store.tx() as db:
            # Mark all sessions trashed first so session_trash_first & item_no_delete
            # triggers permit clean cascade deletion when live chats exist.
            db.execute(
                "UPDATE session SET deleted_at = COALESCE(deleted_at, ?) WHERE project_id = ?",
                (stamp, pid),
            )
            db.execute("DELETE FROM project WHERE id = ?", (pid,))
    except DbError as exc:
        raise map_db_error(exc) from exc
    return json_response({"deleted": True, "id": pid})


async def list_project_memories(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    rows = ctx.store.fetchall(
        "SELECT * FROM memory WHERE project_id = ? AND deleted_at IS NULL ORDER BY created_at ASC",
        (pid,),
    )
    return json_response({"items": [row_dict(r) for r in rows], "next": None})


async def create_project_memory(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    body: MemoryCreateBody = await decode_body(request, MemoryCreateBody)
    if not (1 <= len(body.text) <= 4000):
        raise ApiHttpError(
            422, "validation_error", "Memory text must be 1..4000 chars."
        )
    mid = f"mem_{uuid.uuid4().hex[:12]}"
    stamp = now_ms()
    with ctx.store.tx() as db:
        db.execute(
            """INSERT INTO memory (id, project_id, text, source, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (mid, pid, body.text, body.source, stamp, stamp),
        )
        row = db.execute("SELECT * FROM memory WHERE id = ?", (mid,)).fetchone()
    return json_response(row_dict(row), status_code=201)


async def patch_memory(request: Request) -> Response:
    ctx = get_ctx(request)
    mid = request.path_params["mid"]
    row = ctx.store.fetchone(
        "SELECT * FROM memory WHERE id = ? AND deleted_at IS NULL", (mid,)
    )
    if row is None:
        raise ApiHttpError(404, "not_found", f"Memory {mid!r} not found.")
    body: MemoryPatchBody = await decode_body(request, MemoryPatchBody)
    new_text = row["text"] if body.text is None else body.text
    if not (1 <= len(new_text) <= 4000):
        raise ApiHttpError(
            422, "validation_error", "Memory text must be 1..4000 chars."
        )
    new_source = row["source"] if body.source is None else body.source
    stamp = now_ms()
    with ctx.store.tx() as db:
        db.execute(
            "UPDATE memory SET text = ?, source = ?, updated_at = ? WHERE id = ?",
            (new_text, new_source, stamp, mid),
        )
        updated = db.execute("SELECT * FROM memory WHERE id = ?", (mid,)).fetchone()
    return json_response(row_dict(updated))


async def delete_memory(request: Request) -> Response:
    ctx = get_ctx(request)
    mid = request.path_params["mid"]
    row = ctx.store.fetchone(
        "SELECT * FROM memory WHERE id = ? AND deleted_at IS NULL", (mid,)
    )
    if row is None:
        raise ApiHttpError(404, "not_found", f"Memory {mid!r} not found.")
    stamp = now_ms()
    with ctx.store.tx() as db:
        db.execute(
            "UPDATE memory SET deleted_at = ?, updated_at = ? WHERE id = ?",
            (stamp, stamp, mid),
        )
    return json_response({"deleted": True, "id": mid})


async def list_project_runs(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    sid = request.query_params.get("sid") or None
    status = request.query_params.get("status") or None
    after = parse_int_param(
        request.query_params.get("after"), 0, lo=0, hi=10**9, name="after"
    )
    limit = parse_int_param(
        request.query_params.get("limit"), 100, lo=1, hi=500, name="limit"
    )
    clauses = ["project_id = ?", "ledger_no > ?"]
    params: list[Any] = [pid, after]
    if sid:
        clauses.append("session_id = ?")
        params.append(sid)
    if status:
        clauses.append("status = ?")
        params.append(status)
    params.append(limit)
    rows = ctx.store.fetchall(
        f"SELECT * FROM run WHERE {' AND '.join(clauses)} ORDER BY ledger_no ASC LIMIT ?",
        tuple(params),
    )
    items = [row_dict(r) for r in rows]
    nxt = items[-1]["ledger_no"] if len(items) == limit else None
    return json_response({"items": items, "next": nxt})
