"""openscidesk/api/routes/approvals.py - approvals, standing grants, and answer forwarding."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import ApprovalCreateBody, Decide
from openscidesk.api.http_util import (
    decode_body,
    get_ctx,
    get_session_or_404,
    map_db_error,
)
from openscidesk.api.security import ApiHttpError, conflict_error, json_response
from openscidesk.control.approvals import ActionChangedError, ApprovalError
from openscidesk.store import ApprovalStateError, DbError


async def list_approvals_route(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.query_params.get("pid") or None
    sid = request.query_params.get("sid") or None
    status = request.query_params.get("status") or None
    active_raw = (request.query_params.get("active") or "").strip().lower()
    active_only = active_raw in ("1", "true")
    with ctx.store._lock:
        items = ctx.approvals.list_approvals(
            project_id=pid, session_id=sid, status=status, active_only=active_only
        )
    return json_response({"items": items, "next": None})


async def create_approval_route(request: Request) -> Response:
    ctx = get_ctx(request)
    body: ApprovalCreateBody = await decode_body(request, ApprovalCreateBody)
    sess = get_session_or_404(ctx.store, body.session_id)
    pid = str(sess["project_id"])
    if body.turn_id is not None:
        trow = ctx.store.fetchone(
            "SELECT id, session_id FROM turn WHERE id = ?", (body.turn_id,)
        )
        if trow is None:
            raise ApiHttpError(
                404, "not_found", f"Turn {body.turn_id!r} not found."
            )
        if str(trow["session_id"]) != body.session_id:
            raise ApiHttpError(
                422,
                "validation_error",
                f"Turn {body.turn_id!r} does not belong to session {body.session_id!r}.",
            )
    try:
        with ctx.store._lock:
            apid, sha = ctx.approvals.request(
                project_id=pid,
                session_id=body.session_id,
                turn_id=body.turn_id,
                trigger=body.trigger,
                rule=body.rule,
                summary=body.summary,
                action=body.action,
            )
    except ValueError as exc:
        raise ApiHttpError(422, "validation_error", str(exc)) from exc
    except DbError as exc:
        raise map_db_error(exc) from exc
    ctx.ws_hub.notify(body.session_id)
    return json_response(
        {
            "id": apid,
            "project_id": pid,
            "session_id": body.session_id,
            "turn_id": body.turn_id,
            "trigger": body.trigger,
            "rule": body.rule,
            "summary": body.summary,
            "action": body.action,
            "action_sha256": sha,
            "status": "pending",
            "scope": "once",
        },
        status_code=201,
    )


async def decide_approval_route(request: Request) -> Response:
    ctx = get_ctx(request)
    apid = request.path_params["apid"]
    body: Decide = await decode_body(request, Decide)
    existing = ctx.store.fetchone(
        "SELECT session_id FROM approval WHERE id = ?", (apid,)
    )
    orig_sid = (
        str(existing["session_id"]) if existing and existing["session_id"] else None
    )
    try:
        with ctx.store._lock:
            result = ctx.approvals.decide(
                apid,
                decision=body.decision,
                action_sha256=body.action_sha256,
                scope=body.scope,
                answer=body.answer,
            )
    except ActionChangedError as exc:
        raise conflict_error("action_changed", exc.message) from exc
    except ApprovalStateError as exc:
        raise conflict_error("approval_already_decided", str(exc)) from exc
    except ApprovalError as exc:
        code = (
            "approval_already_decided"
            if exc.code == "already_decided"
            else exc.code
        )
        raise ApiHttpError(exc.status_code, code, exc.message) from exc

    ctx.resolve_approval_waiter(apid, (body.decision, body.answer))
    if orig_sid is not None:
        ctx.ws_hub.notify(orig_sid)
    return json_response(result)


async def revoke_grant_route(request: Request) -> Response:
    ctx = get_ctx(request)
    gid = request.path_params.get("gid") or request.path_params.get("apid") or ""
    with ctx.store._lock:
        revoked = ctx.approvals.revoke_grant(gid)
    if not revoked:
        raise ApiHttpError(404, "not_found", f"Standing grant {gid!r} not found.")
    return json_response({"id": gid, "revoked": True})
