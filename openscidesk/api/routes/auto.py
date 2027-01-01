"""openscidesk/api/routes/auto.py - Auto Mode lifecycle routes sharing pause/resume/cancel helpers."""

from __future__ import annotations

import asyncio
import math
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import INT64_MAX, AutoPauseBody, AutoSet, AutoStart, CapsPatch
from openscidesk.api.context import ApiContext
from openscidesk.api.http_util import (
    decode_body,
    ensure_llm_allowed,
    ensure_session_writable,
    get_ctx,
    get_session_or_404,
    map_control_error,
    row_dict,
)
from openscidesk.api.security import ApiHttpError, conflict_error, json_response
from openscidesk.control.auto_mode import TurnActiveConflictError
from openscidesk.control.turns import Stop, UnknownModelPriceError


def _spawn_auto_drive(ctx: ApiContext, aid: str, sid: str) -> None:
    if not ctx.auto_drive:
        return
    key = f"auto:{aid}"
    existing = ctx.tasks.get(key)
    if existing is not None and not existing.done():
        return

    async def _drive() -> None:
        try:
            await ctx.auto_mode.drive(aid)
        finally:
            ctx.ws_hub.notify(sid)

    task = asyncio.create_task(_drive())
    ctx.tasks[key] = task
    task.add_done_callback(lambda _t, k=key: ctx.tasks.pop(k, None))


def _checked_int64(val: int, name: str) -> int:
    if not (1 <= val <= INT64_MAX):
        raise ApiHttpError(
            422, "validation_error", f"Cap '{name}' exceeds int64 bounds."
        )
    return val


def _checked_spend_uusd(usd: float | None) -> int | None:
    if usd is None:
        return None
    if not math.isfinite(usd) or usd <= 0:
        raise ApiHttpError(
            422, "validation_error", "max_spend_usd must be a positive finite number."
        )
    uusd = int(round(usd * 1_000_000))
    return _checked_int64(uusd, "max_spend_usd")


def _caps_patch_kwargs(caps: CapsPatch | None) -> dict[str, Any]:
    if caps is None:
        return {}
    out: dict[str, Any] = {}
    if caps.max_steps is not None:
        out["max_steps"] = caps.max_steps
    if caps.max_tokens is not None:
        out["max_tokens"] = _checked_int64(caps.max_tokens, "max_tokens")
    if caps.max_active_min is not None:
        out["max_active_ms"] = _checked_int64(caps.max_active_min * 60_000, "max_active_min")
    if caps.max_spend_usd is not None:
        out["max_spend_uusd"] = _checked_spend_uusd(caps.max_spend_usd)
    return out


def _do_pause_auto(
    ctx: ApiContext, aid: str, *, interrupt_cell: bool = False
) -> dict[str, Any]:
    try:
        with ctx.store._lock:
            ctx.auto_mode.pause(aid, interrupt_cell=interrupt_cell)
            row = ctx.auto_mode.row(aid)
    except LookupError as exc:
        raise ApiHttpError(404, "not_found", str(exc)) from exc
    ctx.ws_hub.notify(str(row["session_id"]))
    return row_dict(row)


def _do_resume_auto(
    ctx: ApiContext, aid: str, caps: CapsPatch | None = None
) -> dict[str, Any]:
    kwargs = _caps_patch_kwargs(caps)
    try:
        with ctx.store._lock:
            cur = ctx.auto_mode.row(aid)
            if str(cur["state"]) in ("cancelled", "done"):
                raise conflict_error(
                    "auto_cancelled",
                    f"Cannot resume Auto Mode run in state '{cur['state']}'.",
                    detail={"state": str(cur["state"])},
                )
            sess_row = ctx.store.fetchone(
                "SELECT project_id FROM session WHERE id = ?", (str(cur["session_id"]),)
            )
            pid = str(sess_row["project_id"]) if sess_row is not None else None
            ensure_llm_allowed(
                ctx, project_id=pid, model=ctx.auto_mode.model_for(aid)
            )
            ctx.auto_mode.resume(aid, **kwargs)
            row = ctx.auto_mode.row(aid)
    except ApiHttpError:
        raise
    except LookupError as exc:
        raise ApiHttpError(404, "not_found", str(exc)) from exc
    except TurnActiveConflictError as exc:
        raise map_control_error(exc) from exc
    except UnknownModelPriceError as exc:
        raise map_control_error(exc) from exc
    except Stop as exc:
        raise conflict_error(
            "budget_exhausted",
            f"Auto Mode cannot resume while guard fires: {exc}",
            detail={"reason": str(exc)},
        ) from exc
    except Exception as exc:
        raise map_control_error(exc) from exc
    sid = str(row["session_id"])
    _spawn_auto_drive(ctx, aid, sid)
    ctx.ws_hub.notify(sid)
    return row_dict(row)


def _do_cancel_auto(ctx: ApiContext, aid: str) -> dict[str, Any]:
    def _on_expired(apid: str) -> None:
        ctx.resolve_approval_waiter(apid, ("expired", None))

    try:
        with ctx.store._lock:
            ctx.auto_mode.cancel(aid, on_expired=_on_expired)
            row = ctx.auto_mode.row(aid)
    except LookupError as exc:
        raise ApiHttpError(404, "not_found", str(exc)) from exc
    task = ctx.tasks.pop(f"auto:{aid}", None)
    if task is not None and not task.done():
        task.cancel()
    ctx.ws_hub.notify(str(row["session_id"]))
    return row_dict(row)


async def start_auto(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    sess = get_session_or_404(ctx.store, sid)
    ensure_session_writable(sess)
    body: AutoStart = await decode_body(request, AutoStart)
    eff_model = ensure_llm_allowed(
        ctx, project_id=str(sess["project_id"]), model=body.model
    )
    max_tokens = _checked_int64(body.caps.max_tokens, "max_tokens")
    max_active_ms = _checked_int64(body.caps.max_active_min * 60_000, "max_active_min")
    max_spend_uusd = _checked_spend_uusd(body.caps.max_spend_usd)
    try:
        with ctx.store._lock:
            aid = ctx.auto_mode.start(
                session_id=sid,
                goal=body.goal,
                done_when=body.done_when,
                max_steps=body.caps.max_steps,
                max_tokens=max_tokens,
                max_active_ms=max_active_ms,
                max_spend_uusd=max_spend_uusd,
                max_unverified=body.caps.max_unverified,
                accept_no_sandbox=body.accept_no_sandbox,
                model=eff_model,
                effort=body.effort,
                thinking=body.thinking,
                speed=body.speed,
            )
            row = ctx.auto_mode.row(aid)
    except TurnActiveConflictError as exc:
        raise map_control_error(exc) from exc
    except UnknownModelPriceError as exc:
        raise map_control_error(exc) from exc
    except Stop as exc:
        raise ApiHttpError(409, str(exc), f"Auto Mode cannot start: {exc}") from exc
    except Exception as exc:
        raise map_control_error(exc) from exc

    _spawn_auto_drive(ctx, aid, sid)
    ctx.ws_hub.notify(sid)
    return json_response(row_dict(row), status_code=202)


async def get_session_auto(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    row = ctx.store.fetchone(
        """SELECT * FROM auto_run
           WHERE session_id = ?
           ORDER BY
             CASE WHEN state IN ('running', 'waiting', 'paused') THEN 0 ELSE 1 END ASC,
             created_at DESC,
             rowid DESC
           LIMIT 1""",
        (sid,),
    )
    return json_response(row_dict(row) if row is not None else None)


async def get_auto(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    try:
        row = ctx.auto_mode.row(aid)
    except LookupError as exc:
        raise ApiHttpError(404, "not_found", str(exc)) from exc
    return json_response(row_dict(row))


async def pause_auto(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    body: AutoPauseBody = await decode_body(request, AutoPauseBody, allow_empty=True)
    return json_response(_do_pause_auto(ctx, aid, interrupt_cell=body.interrupt_cell))


async def resume_auto(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    body: CapsPatch = await decode_body(request, CapsPatch, allow_empty=True)
    return json_response(_do_resume_auto(ctx, aid, body))


async def cancel_auto(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    return json_response(_do_cancel_auto(ctx, aid))


async def set_auto_state(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    body: AutoSet = await decode_body(request, AutoSet)
    if body.to == "paused":
        return json_response(_do_pause_auto(ctx, aid, interrupt_cell=body.interrupt_cell))
    if body.to == "cancelled":
        return json_response(_do_cancel_auto(ctx, aid))
    return json_response(_do_resume_auto(ctx, aid, body.caps))
