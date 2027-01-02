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
from openscidesk.store import BlobIntegrityError, DbRow

_RUN_INLINE_BLOB_BUDGET_BYTES = 16 * 1024 * 1024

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
    raw_include = (request.query_params.get("include") or "").strip()
    include = {
        tok.strip().lower() for tok in raw_include.split(",") if tok.strip()
    } & {"code", "output"}
    if not include or not rows:
        return json_response({"items": [row_dict(r) for r in rows], "next": None})

    want_code = "code" in include
    want_output = "output" in include
    shas_list: list[str] = []
    for r in rows:
        if want_code and r["code_sha256"]:
            shas_list.append(str(r["code_sha256"]))
        if want_output and r["output_sha256"]:
            shas_list.append(str(r["output_sha256"]))
    needed = list(dict.fromkeys(shas_list))
    rows_by_sha: dict[str, DbRow] = {}
    for i in range(0, len(needed), 500):
        chunk = needed[i : i + 500]
        placeholders = ",".join("?" for _ in chunk)
        for brow in ctx.store.fetchall(
            f"SELECT sha256, size, inline FROM blob WHERE sha256 IN ({placeholders})",
            tuple(chunk),
        ):
            rows_by_sha[str(brow["sha256"])] = brow

    decoded_cache: dict[str, str] = {}
    failed_shas: set[str] = set()
    budget_used = 0

    def _inline_text(sha: str) -> str | None:
        nonlocal budget_used
        if sha in decoded_cache:
            return decoded_cache[sha]
        if sha in failed_shas:
            return None
        brow = rows_by_sha.get(sha)
        if brow is None:
            failed_shas.add(sha)
            return None
        blob_size = int(brow["size"])
        if budget_used + blob_size > _RUN_INLINE_BLOB_BUDGET_BYTES:
            return None
        try:
            txt = ctx.store.get_blob_from_row(sha, brow, verify=True).decode(
                "utf-8", "replace"
            )
        except (KeyError, FileNotFoundError, BlobIntegrityError):
            failed_shas.add(sha)
            return None
        budget_used += blob_size
        decoded_cache[sha] = txt
        return txt

    items: list[dict] = []
    for r in rows:
        item = row_dict(r)
        if want_code and r["code_sha256"]:
            code_txt = _inline_text(str(r["code_sha256"]))
            if code_txt is not None:
                item["code"] = code_txt
        if want_output:
            if not r["output_sha256"]:
                item["output"] = ""
            else:
                out_txt = _inline_text(str(r["output_sha256"]))
                if out_txt is not None:
                    item["output"] = out_txt
        items.append(item)
    return json_response({"items": items, "next": None})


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
