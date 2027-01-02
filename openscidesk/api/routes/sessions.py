"""openscidesk/api/routes/sessions.py - session CRUD, items, fork, reported values, redact."""

from __future__ import annotations

import uuid
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import Fork, RedactBody, SessionCreate, SessionPatch
from openscidesk.api.http_util import (
    decode_body,
    get_ctx,
    get_project_or_404,
    get_session_or_404,
    item_to_dict,
    parse_int_param,
    row_dict,
)
from openscidesk.api.security import ApiHttpError, conflict_error, json_response
from openscidesk.control.ledger import delete_session, now_ms, read_items


def _parse_session_cursor(raw: str | None) -> tuple[int, str] | None:
    if not raw:
        return None
    if ":" in raw:
        ts_str, sid = raw.split(":", 1)
        try:
            return int(ts_str), sid
        except ValueError as exc:
            raise ApiHttpError(422, "validation_error", "Invalid session cursor.") from exc
    try:
        return int(raw), ""
    except ValueError as exc:
        raise ApiHttpError(422, "validation_error", "Invalid session cursor.") from exc


async def _query_sessions(request: Request, *, pid: str | None) -> Response:
    ctx = get_ctx(request)
    trash = request.query_params.get("trash") in ("1", "true", "yes")
    include_subagents = request.query_params.get("include_subagents") in (
        "1",
        "true",
        "yes",
    )
    cursor = _parse_session_cursor(
        request.query_params.get("cursor") or request.query_params.get("before")
    )
    limit = parse_int_param(
        request.query_params.get("limit"), 100, lo=1, hi=500, name="limit"
    )

    clauses: list[str] = []
    params: list[Any] = []
    if pid is not None:
        clauses.append("project_id = ?")
        params.append(pid)
    if trash:
        clauses.append("deleted_at IS NOT NULL")
    else:
        clauses.append("deleted_at IS NULL")
    if not include_subagents:
        clauses.append("kind = 'chat'")
    if cursor is not None:
        cur_ts, cur_id = cursor
        clauses.append("(updated_at < ? OR (updated_at = ? AND id < ?))")
        params.extend([cur_ts, cur_ts, cur_id])
    params.append(limit + 1)

    rows = ctx.store.fetchall(
        f"SELECT * FROM session WHERE {' AND '.join(clauses)} "
        "ORDER BY updated_at DESC, id DESC LIMIT ?",
        tuple(params),
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    items = [row_dict(r) for r in page]
    nxt = f"{items[-1]['updated_at']}:{items[-1]['id']}" if (has_more and items) else None
    return json_response({"items": items, "next": nxt})


async def list_all_sessions(request: Request) -> Response:
    pid = request.query_params.get("pid") or None
    return await _query_sessions(request, pid=pid)


async def list_sessions(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    return await _query_sessions(request, pid=pid)


async def create_session(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    body: SessionCreate = await decode_body(request, SessionCreate, allow_empty=True)
    sid = f"s_{uuid.uuid4().hex[:12]}"
    stamp = now_ms()
    with ctx.store.tx() as db:
        db.execute(
            """INSERT INTO session
               (id, project_id, kind, origin, readonly, title, last_seq, created_at, updated_at)
               VALUES (?, ?, ?, 'v1', ?, ?, 0, ?, ?)""",
            (sid, pid, body.kind, 1 if body.readonly else 0, body.title, stamp, stamp),
        )
        row = db.execute("SELECT * FROM session WHERE id = ?", (sid,)).fetchone()
    return json_response(row_dict(row), status_code=201)


async def get_session(request: Request) -> Response:
    ctx = get_ctx(request)
    row = get_session_or_404(ctx.store, request.path_params["sid"])
    return json_response(row_dict(row))


async def patch_session(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    row = get_session_or_404(ctx.store, sid)
    body: SessionPatch = await decode_body(request, SessionPatch)
    if body.readonly is False and (
        int(row["readonly"]) == 1 or str(row["origin"]) == "v063"
    ):
        raise conflict_error(
            "read_only_chat",
            "Read-only or migrated sessions cannot be unlocked; fork the session to continue.",
        )
    title = row["title"] if body.title is None else body.title
    readonly = row["readonly"] if body.readonly is None else (1 if body.readonly else 0)
    deleted_at = row["deleted_at"]
    if body.trash is True:
        deleted_at = deleted_at or now_ms()
    elif body.restore is True:
        deleted_at = None
    stamp = now_ms()
    with ctx.store.tx() as db:
        db.execute(
            "UPDATE session SET title = ?, readonly = ?, deleted_at = ?, updated_at = ? WHERE id = ?",
            (title, readonly, deleted_at, stamp, sid),
        )
        updated = db.execute("SELECT * FROM session WHERE id = ?", (sid,)).fetchone()
    return json_response(row_dict(updated))


async def delete_session_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    ledger_mode = request.query_params.get("ledger", "keep")
    if ledger_mode not in ("keep", "purge"):
        raise ApiHttpError(422, "validation_error", "ledger must be 'keep' or 'purge'.")
    purge = request.query_params.get("purge") in ("1", "true", "yes")
    with ctx.store._lock:
        delete_session(
            ctx.store.conn,
            sid,
            purge=purge,
            purge_ledger=(ledger_mode == "purge"),
        )
    return json_response(
        {"id": sid, "deleted": True, "purged": purge, "ledger": ledger_mode}
    )


async def list_session_items(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    after = parse_int_param(
        request.query_params.get("after"), 0, lo=0, hi=10**9, name="after"
    )
    limit = parse_int_param(
        request.query_params.get("limit"), 200, lo=1, hi=500, name="limit"
    )
    with ctx.store._lock:
        items = read_items(ctx.store.conn, sid, after=after, limit=limit)
    out = [item_to_dict(it) for it in items]
    nxt = items[-1].seq if len(items) == limit else None
    return json_response({"items": out, "next": nxt})


async def fork_session_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    src = get_session_or_404(ctx.store, sid)
    body: Fork = await decode_body(request, Fork)
    new_sid = f"s_{uuid.uuid4().hex[:12]}"
    try:
        new_row = ctx.store.fork_session(
            sid,
            new_session_id=new_sid,
            through_seq=body.through_seq,
        )
    except ValueError as exc:
        raise ApiHttpError(422, "validation_error", str(exc)) from exc
    pid = str(src["project_id"])
    mem_cnt = int(
        ctx.store.fetchone(
            "SELECT COUNT(*) AS c FROM memory WHERE project_id = ? AND deleted_at IS NULL",
            (pid,),
        )["c"]
    )
    art_cnt = int(
        ctx.store.fetchone(
            "SELECT COUNT(*) AS c FROM artifact WHERE project_id = ? AND deleted_at IS NULL",
            (pid,),
        )["c"]
    )
    ctx.ws_hub.notify(new_sid)
    result = row_dict(new_row)
    result["memories_preserved"] = mem_cnt
    result["artifacts_preserved"] = art_cnt
    result["plain_text"] = bool(body.plain_text or src["origin"] == "v063")
    return json_response(result, status_code=201)


async def list_session_values(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    rows = ctx.store.fetchall(
        """SELECT rv.* FROM reported_value rv
           JOIN (
               SELECT MAX(rv2.id) AS max_id
               FROM reported_value rv2
               JOIN run r2 ON r2.id = rv2.run_id
               WHERE r2.session_id = ?
               GROUP BY rv2.name
           ) latest ON rv.id = latest.max_id
           ORDER BY rv.id ASC""",
        (sid,),
    )
    return json_response({"items": [row_dict(r) for r in rows], "next": None})


async def redact_session_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    body: RedactBody = await decode_body(request, RedactBody)
    if not body.text:
        raise ApiHttpError(422, "validation_error", "text must be non-empty.")
    summary = ctx.store.redact_items(
        sid,
        seqs=body.seqs,
        secret_text=body.text,
        replacement=body.replacement,
    )
    ctx.ws_hub.notify(sid)
    return json_response(summary)
