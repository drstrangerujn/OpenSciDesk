"""openscidesk/api/routes/turns.py - turn creation, idempotency, attachments, cancel, steer."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from typing import Any, Literal

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import SteerBody, TurnCreate
from openscidesk.api.context import ApiContext
from openscidesk.api.http_util import (
    assert_not_sensitive_path,
    assert_resolved_not_sensitive,
    decode_body,
    ensure_llm_allowed,
    ensure_session_writable,
    get_ctx,
    get_session_or_404,
    map_control_error,
    parse_int_param,
    resolve_workspace_path,
    row_dict,
    sha256_file,
    validate_rel_path,
)
from openscidesk.api.security import ApiHttpError, conflict_error, json_response
from openscidesk.control.events import FileRef, TurnEnd
from openscidesk.control.ledger import append_item, canonical_json, now_ms, sha256_bytes
from openscidesk.control.turns import TurnBudget, TurnRequest
from openscidesk.runtime.ports import EffortLevel, SpeedTier

_ATTACHMENT_LINE_RE = re.compile(
    r"^- (.+) \(\d+ bytes, sha256=[0-9a-f]{12}\)$"
)


def _resolve_attachments(
    root_path: str, attachments: list[str]
) -> list[dict[str, Any]]:
    resolved: list[dict[str, Any]] = []
    for raw_path in attachments:
        safe_rel = validate_rel_path(raw_path)
        assert_not_sensitive_path(safe_rel)
        target = resolve_workspace_path(root_path, safe_rel)
        assert_resolved_not_sensitive(root_path, target, safe_rel)
        if not target.is_file():
            raise ApiHttpError(
                404, "not_found", f"Attachment file {safe_rel!r} not found."
            )
        digest, byte_size = sha256_file(target)
        resolved.append(
            {"path": safe_rel, "sha256": digest, "size": byte_size}
        )
    return resolved


def _format_prompt_with_attachments(
    text: str, resolved_attachments: list[dict[str, Any]]
) -> str:
    if not resolved_attachments:
        return text
    lines = ["[Attachments]"]
    for att in resolved_attachments:
        lines.append(
            f"- {att['path']} ({att['size']} bytes, sha256={att['sha256'][:12]})"
        )
    lines.append("")
    lines.append(text)
    return "\n".join(lines)


def _matches_persisted_user_msg(orig_text: str, body: TurnCreate) -> bool:
    """Compare persisted user_msg text against a replay body without re-reading disk."""
    if not body.attachments:
        return orig_text == body.text
    if not orig_text.startswith("[Attachments]\n"):
        return False
    try:
        expected_paths = [validate_rel_path(p) for p in body.attachments]
    except ApiHttpError:
        return False
    rest = orig_text[len("[Attachments]\n") :]
    sep_idx = rest.find("\n\n")
    if sep_idx < 0:
        return False
    att_block = rest[:sep_idx]
    msg_body = rest[sep_idx + 2 :]
    if msg_body != body.text:
        return False
    parsed_paths: list[str] = []
    for line in att_block.split("\n"):
        m = _ATTACHMENT_LINE_RE.match(line)
        if m is None:
            return False
        parsed_paths.append(m.group(1))
    return parsed_paths == expected_paths


async def launch_turn(
    ctx: ApiContext,
    *,
    session_id: str,
    prompt: str,
    origin: Literal["user", "auto", "subagent", "review_fix"] = "user",
    model: str | None = None,
    effort: EffortLevel | None = None,
    thinking: bool | None = None,
    speed: SpeedTier | None = None,
    attachments: tuple[FileRef, ...] = (),
    client_key: str | None = None,
    budget: TurnBudget | None = None,
) -> dict[str, Any]:
    """Start one turn on ``TurnLoop``, wait for its DB row commit, and register its task."""
    sess_row = ctx.store.fetchone(
        "SELECT project_id FROM session WHERE id = ?", (session_id,)
    )
    project_id = str(sess_row["project_id"]) if sess_row is not None else None
    eff_model = ensure_llm_allowed(ctx, project_id=project_id, model=model)

    active = ctx.store.fetchone(
        "SELECT id FROM turn WHERE session_id = ? AND status IN ('running', 'waiting')",
        (session_id,),
    )
    if active is not None:
        raise conflict_error(
            "turn_active",
            "A turn is already active in this session.",
            detail={"active_turn_id": str(active["id"])},
        )

    prev_ord_row = ctx.store.fetchone(
        "SELECT COALESCE(MAX(ordinal), 0) AS m FROM turn WHERE session_id = ?",
        (session_id,),
    )
    prev_ord = int(prev_ord_row["m"]) if prev_ord_row is not None else 0

    req = TurnRequest(
        session_id=session_id,
        prompt=prompt,
        origin=origin,
        model=eff_model,
        effort=effort,
        thinking=thinking,
        speed=speed,
        attachments=attachments,
        client_key=client_key,
    )
    turn_budget = budget if budget is not None else TurnBudget()

    def _fetch_created_row() -> Any:
        found = (
            ctx.store.fetchone(
                "SELECT * FROM turn WHERE session_id = ? AND client_key = ?",
                (session_id, client_key),
            )
            if client_key is not None
            else None
        )
        if found is None:
            found = ctx.store.fetchone(
                "SELECT * FROM turn WHERE session_id = ? AND ordinal > ? ORDER BY ordinal DESC LIMIT 1",
                (session_id, prev_ord),
            )
        return found

    async def _runner() -> Any:
        try:
            return await ctx.turn_loop.run_turn(req, turn_budget)
        finally:
            ctx.ws_hub.notify(session_id)

    created_ev = asyncio.Event()
    watch_fn = getattr(ctx.turn_loop, "watch_turn_created", None)
    unwatch = watch_fn(session_id, created_ev) if callable(watch_fn) else None

    task = asyncio.create_task(_runner())
    ev_task: asyncio.Task[bool] | None = (
        asyncio.create_task(created_ev.wait()) if callable(unwatch) else None
    )
    try:
        deadline = time.monotonic() + 2.0
        while True:
            if task.done() or created_ev.is_set():
                break
            if _fetch_created_row() is not None:
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if ev_task is not None:
                await asyncio.wait(
                    {task, ev_task},
                    timeout=rem,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            else:
                await asyncio.wait(
                    {task},
                    timeout=min(0.02, rem),
                    return_when=asyncio.FIRST_COMPLETED,
                )
    finally:
        if ev_task is not None and not ev_task.done():
            ev_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ev_task
        if callable(unwatch):
            unwatch()

    if task.done() and task.exception() is not None:
        exc = task.exception()
        assert exc is not None
        if isinstance(exc, Exception):
            raise map_control_error(exc) from exc
        raise ApiHttpError(500, "turn_failed", str(exc)) from exc

    row = _fetch_created_row()
    if row is None:
        raise ApiHttpError(500, "turn_failed", "Turn row was not created.")

    tid = str(row["id"])
    if not task.done():
        ctx.tasks[tid] = task
        task.add_done_callback(lambda _t, k=tid: ctx.tasks.pop(k, None))

    ctx.ws_hub.notify(session_id)
    return row_dict(row)


async def list_session_turns(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    after = parse_int_param(
        request.query_params.get("after"), 0, lo=0, hi=10**9, name="after"
    )
    limit = parse_int_param(
        request.query_params.get("limit"), 100, lo=1, hi=500, name="limit"
    )
    rows = ctx.store.fetchall(
        "SELECT * FROM turn WHERE session_id = ? AND ordinal > ? ORDER BY ordinal ASC LIMIT ?",
        (sid, after, limit),
    )
    items = [row_dict(r) for r in rows]
    nxt = items[-1]["ordinal"] if len(items) == limit else None
    return json_response({"items": items, "next": nxt})


async def create_turn(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    sess = get_session_or_404(ctx.store, sid)
    ensure_session_writable(sess)
    body: TurnCreate = await decode_body(request, TurnCreate)
    client_key = request.headers.get("idempotency-key") or None

    def _prepare_prompt() -> tuple[str, list[dict[str, Any]], tuple[FileRef, ...]]:
        proj = ctx.store.fetchone(
            "SELECT root_path FROM project WHERE id = ?", (sess["project_id"],)
        )
        root_path = str(proj["root_path"]) if proj is not None else "."
        resolved = (
            _resolve_attachments(root_path, body.attachments)
            if body.attachments
            else []
        )
        file_refs = tuple(
            FileRef(path=a["path"], sha256=a["sha256"], size=a["size"])
            for a in resolved
        )
        return _format_prompt_with_attachments(body.text, resolved), resolved, file_refs

    if client_key is not None:
        req_fp = sha256_bytes(
            canonical_json(
                {
                    "text": body.text,
                    "attachments": body.attachments,
                    "model": body.model,
                    "effort": body.effort,
                    "thinking": body.thinking,
                    "speed": body.speed,
                }
            )
        )
        async with ctx.idempotency_lock(sid, client_key):
            existing = ctx.store.fetchone(
                "SELECT * FROM turn WHERE session_id = ? AND client_key = ?",
                (sid, client_key),
            )
            if existing is not None:
                stored_fp = ctx.idempotency_hashes.get((sid, client_key))
                if stored_fp is not None:
                    if stored_fp != req_fp:
                        raise conflict_error(
                            "idempotency_conflict",
                            "Idempotency-Key was already used with a different request body.",
                        )
                else:
                    # Fallback verification across restarts using persisted user_msg & model.
                    u_row = ctx.store.fetchone(
                        "SELECT text FROM item WHERE turn_id = ? AND kind = 'user_msg' ORDER BY seq ASC LIMIT 1",
                        (existing["id"],),
                    )
                    orig_text = str(u_row["text"]) if u_row and u_row["text"] else ""
                    if not _matches_persisted_user_msg(orig_text, body) or (
                        body.model is not None and str(existing["model"]) != body.model
                    ):
                        raise conflict_error(
                            "idempotency_conflict",
                            "Idempotency-Key was already used with a different request body.",
                        )
                return json_response(row_dict(existing), status_code=200)

            prompt, resolved_attachments, file_refs = _prepare_prompt()
            out = await launch_turn(
                ctx,
                session_id=sid,
                prompt=prompt,
                origin="user",
                model=body.model,
                effort=body.effort,
                thinking=body.thinking,
                speed=body.speed,
                attachments=file_refs,
                client_key=client_key,
            )
            ctx.set_idempotency_hash(sid, client_key, req_fp)
            if resolved_attachments:
                out["attachments"] = resolved_attachments
            return json_response(out, status_code=202)

    prompt, resolved_attachments, file_refs = _prepare_prompt()
    out = await launch_turn(
        ctx,
        session_id=sid,
        prompt=prompt,
        origin="user",
        model=body.model,
        effort=body.effort,
        thinking=body.thinking,
        speed=body.speed,
        attachments=file_refs,
        client_key=None,
    )
    if resolved_attachments:
        out["attachments"] = resolved_attachments
    return json_response(out, status_code=202)


async def get_turn(request: Request) -> Response:
    ctx = get_ctx(request)
    tid = request.path_params["tid"]
    row = ctx.store.fetchone("SELECT * FROM turn WHERE id = ?", (tid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Turn {tid!r} not found.")
    return json_response(row_dict(row))


async def cancel_turn(request: Request) -> Response:
    ctx = get_ctx(request)
    tid = request.path_params["tid"]
    row = ctx.store.fetchone("SELECT * FROM turn WHERE id = ?", (tid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Turn {tid!r} not found.")
    sid = str(row["session_id"])
    cancelled_mem = ctx.turn_loop.cancel(tid, "user_cancelled")
    task = ctx.tasks.get(tid)
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except Exception:
            pass
    elif not cancelled_mem and row["status"] in ("running", "waiting"):
        stamp = now_ms()
        with ctx.store.tx() as db:
            cur = db.execute(
                """UPDATE turn
                   SET status = 'cancelled', stop_reason = 'user_cancelled', ended_at = ?
                   WHERE id = ? AND status IN ('running', 'waiting')""",
                (stamp, tid),
            )
            if cur.rowcount:
                sess_ro = db.execute(
                    "SELECT readonly FROM session WHERE id = ?", (sid,)
                ).fetchone()
                if sess_ro is not None and int(sess_ro["readonly"]) == 0:
                    append_item(
                        db,
                        sid,
                        "system",
                        TurnEnd(status="cancelled", stop_reason="user_cancelled"),
                        turn_id=tid,
                        ts=stamp,
                    )
    updated = ctx.store.fetchone("SELECT * FROM turn WHERE id = ?", (tid,))
    ctx.ws_hub.notify(sid)
    return json_response(row_dict(updated))


async def steer_turn(request: Request) -> Response:
    ctx = get_ctx(request)
    tid = request.path_params["tid"]
    row = ctx.store.fetchone("SELECT * FROM turn WHERE id = ?", (tid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Turn {tid!r} not found.")
    body: SteerBody = await decode_body(request, SteerBody)
    if not body.text.strip():
        raise ApiHttpError(
            422, "validation_error", "Steering text must be non-empty."
        )
    if not ctx.turn_loop.steer(tid, body.text):
        raise ApiHttpError(
            409,
            "turn_not_active",
            f"Turn {tid!r} is not actively running.",
            detail={"status": row["status"]},
        )
    return json_response({"steered": True, "turn_id": tid})
