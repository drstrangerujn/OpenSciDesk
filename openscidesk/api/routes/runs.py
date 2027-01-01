"""openscidesk/api/routes/runs.py - cell run and kernel restart HTTP routes."""

from __future__ import annotations

from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import CellRun, KernelRestartBody
from openscidesk.api.cell_exec import _RunCellHost, execute_cell_run
from openscidesk.api.http_util import (
    decode_body,
    ensure_filesystem_root,
    ensure_session_writable,
    get_ctx,
    get_session_or_404,
    row_dict,
)
from openscidesk.api.security import ApiHttpError, json_response
from openscidesk.control.events import Note
from openscidesk.control.ledger import append_item

__all__ = [
    "_RunCellHost",
    "create_session_run",
    "execute_cell_run",
    "get_run",
    "interrupt_kernel_route",
    "list_session_runs",
    "restart_kernel_route",
]


async def list_session_runs(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    rows = ctx.store.fetchall(
        "SELECT * FROM run WHERE session_id = ? ORDER BY ledger_no ASC", (sid,)
    )
    return json_response({"items": [row_dict(r) for r in rows], "next": None})


async def create_session_run(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    sess = get_session_or_404(ctx.store, sid)
    ensure_session_writable(sess)
    body: CellRun = await decode_body(request, CellRun)
    proj = ctx.store.fetchone(
        "SELECT root_path FROM project WHERE id = ?", (sess["project_id"],)
    )
    root_path = str(proj["root_path"]) if proj is not None else "."
    result = await execute_cell_run(
        ctx,
        session_id=sid,
        project_id=str(sess["project_id"]),
        project_root=root_path,
        lang=body.lang,
        code=body.code,
        title=body.title,
    )
    return json_response(result, status_code=201)


async def get_run(request: Request) -> Response:
    ctx = get_ctx(request)
    rid = request.path_params["rid"]
    row = ctx.store.fetchone("SELECT * FROM run WHERE id = ?", (rid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Run {rid!r} not found.")
    rv_rows = ctx.store.fetchall(
        "SELECT * FROM reported_value WHERE run_id = ? ORDER BY id ASC", (rid,)
    )
    out = row_dict(row)
    out["code"] = ctx.store.get_blob(row["code_sha256"]).decode("utf-8", "replace")
    out["output"] = (
        ctx.store.get_blob(row["output_sha256"]).decode("utf-8", "replace")
        if row["output_sha256"]
        else ""
    )
    out["reported_values"] = [row_dict(r) for r in rv_rows]
    return json_response(out)


async def restart_kernel_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    sess = get_session_or_404(ctx.store, sid)
    ensure_session_writable(sess)
    body: KernelRestartBody = await decode_body(
        request, KernelRestartBody, allow_empty=True
    )
    proj = ctx.store.fetchone(
        "SELECT root_path FROM project WHERE id = ?", (sess["project_id"],)
    )
    cwd = (
        str(ensure_filesystem_root(str(proj["root_path"])))
        if proj is not None
        else str(Path.cwd())
    )
    kernel_id = f"k_{sid}_{body.lang}"

    if ctx.kernel is not None:
        restart_fn = getattr(ctx.kernel, "restart", None)
        if callable(restart_fn):
            epoch = int(await restart_fn(kernel_id, lang=body.lang, cwd=cwd))
        else:
            await ctx.kernel.stop(kernel_id)
            epoch = ctx.bump_kernel_epoch(kernel_id)
    else:
        epoch = ctx.bump_kernel_epoch(kernel_id)

    with ctx.store._lock:
        append_item(
            ctx.store.conn,
            sid,
            "system",
            Note(
                code="kernel_restart",
                args={"kernel_id": kernel_id, "lang": body.lang, "kernel_epoch": epoch},
            ),
        )
    ctx.ws_hub.notify(sid)
    return json_response(
        {"kernel_id": kernel_id, "lang": body.lang, "kernel_epoch": epoch, "restarted": True}
    )


async def interrupt_kernel_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    sess = get_session_or_404(ctx.store, sid)
    ensure_session_writable(sess)
    body: KernelRestartBody = await decode_body(
        request, KernelRestartBody, allow_empty=True
    )
    kernel_id = f"k_{sid}_{body.lang}"
    if ctx.kernel is not None:
        await ctx.kernel.interrupt(kernel_id)
    return json_response(
        {"kernel_id": kernel_id, "lang": body.lang, "interrupted": True}
    )
