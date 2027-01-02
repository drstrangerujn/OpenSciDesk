"""openscidesk/api/routes/exports.py - HTTP handlers delegating to unified export pipeline."""

from __future__ import annotations

import json

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import (
    BundleExportBody,
    ExportCreate,
    ExportSpec,
    HtmlExportBody,
    ReproExportBody,
)
from openscidesk.api.export_util import (
    FORMAT_META,
    ExportFormat,
    collect_preflight_inputs,
    execute_export,
    load_export_inputs,
    load_scoped_export_data,
)
from openscidesk.api.http_util import (
    content_disposition_attachment,
    decode_body,
    get_ctx,
    get_project_or_404,
    get_session_or_404,
    row_dict,
)
from openscidesk.api.security import ApiHttpError, json_response


async def export_repro_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    body: ReproExportBody = await decode_body(
        request, ReproExportBody, allow_empty=True
    )
    probe = None
    if body.format is not None:
        fmt: ExportFormat = body.format
    else:
        from openscidesk.export import export_formats_for

        probe = load_scoped_export_data(
            ctx, session_id=sid, leave_out=body.leave_out, through_seq=body.through_seq
        )
        fmt = export_formats_for(probe.runs)[0] if probe.runs else "py"  # type: ignore[assignment]
    res = execute_export(
        ctx,
        session_id=sid,
        target_format=fmt,
        through_seq=body.through_seq,
        leave_out=body.leave_out,
        preflight_sha256=body.preflight_sha256,
        keep=body.keep,
        data=probe,
    )
    return Response(
        content=res.raw,
        status_code=200,
        media_type=res.mime,
        headers={
            "Content-Disposition": content_disposition_attachment(res.filename),
            "X-Export-Id": res.export_id,
            "X-Export-Sha256": res.file_sha256,
            "X-Preflight-Sha256": res.preflight_sha256,
        },
    )


async def export_html_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    body: HtmlExportBody = await decode_body(
        request, HtmlExportBody, allow_empty=True
    )
    res = execute_export(
        ctx,
        session_id=sid,
        target_format="html",
        through_seq=body.through_seq,
        leave_out=body.leave_out,
        preflight_sha256=body.preflight_sha256,
        keep=body.keep,
    )
    return Response(
        content=res.raw,
        status_code=200,
        media_type=res.mime,
        headers={
            "X-Export-Id": res.export_id,
            "X-Export-Sha256": res.file_sha256,
            "X-Preflight-Sha256": res.preflight_sha256,
        },
    )


async def export_bundle_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sid = request.path_params["sid"]
    get_session_or_404(ctx.store, sid)
    body: BundleExportBody = await decode_body(
        request, BundleExportBody, allow_empty=True
    )
    res = execute_export(
        ctx,
        session_id=sid,
        target_format="zip",
        bundle_formats=tuple(body.formats) if body.formats is not None else None,
        through_seq=body.through_seq,
        leave_out=body.leave_out,
        include_inputs=body.include_inputs,
        preflight_sha256=body.preflight_sha256,
        keep=body.keep,
        license_text=body.license,
    )
    return Response(
        content=res.raw,
        status_code=200,
        media_type=res.mime,
        headers={
            "Content-Disposition": content_disposition_attachment(res.filename),
            "X-Export-Id": res.export_id,
            "X-Export-Sha256": res.file_sha256,
            "X-Preflight-Sha256": res.preflight_sha256,
        },
    )


async def export_preflight_route(request: Request) -> Response:
    ctx = get_ctx(request)
    spec: ExportSpec = await decode_body(request, ExportSpec)
    if not spec.session_id and not spec.run_ids:
        raise ApiHttpError(422, "validation_error", "Provide session_id or run_ids.")
    try:
        data = load_scoped_export_data(
            ctx,
            session_id=spec.session_id,
            run_ids=spec.run_ids,
            leave_out=spec.leave_out,
            through_seq=spec.through_seq,
        )
    except ValueError as exc:
        raise ApiHttpError(404, "not_found", str(exc)) from exc
    input_files = load_export_inputs(ctx, data) if spec.include_inputs else None
    from openscidesk.export import preflight

    texts, binaries = collect_preflight_inputs(data, inputs=input_files)
    pf = preflight(texts, binary_files=binaries)
    open_findings = [
        {"id": f.id, "rule": f.rule, "severity": f.severity, "problem": f.problem}
        for f in data.findings
        if f.status == "open"
    ]
    return json_response(
        {
            "preflight_sha256": pf.preflight_sha256,
            "hits": [
                {
                    "file": h.file,
                    "offset": h.offset,
                    "length": h.length,
                    "rule": h.rule,
                    "action": h.action,
                    "preview": h.preview,
                    "value_sha256": h.value_sha256,
                }
                for h in pf.hits
            ],
            "counts": pf.counts,
            "not_scanned": list(pf.not_scanned),
            "open_findings": open_findings,
        }
    )


async def create_export_route(request: Request) -> Response:
    ctx = get_ctx(request)
    body: ExportCreate = await decode_body(request, ExportCreate)
    spec = body.spec
    if not spec.session_id and not spec.run_ids:
        raise ApiHttpError(422, "validation_error", "Provide session_id or run_ids.")
    primary: ExportFormat = (
        "zip" if (len(spec.formats) > 1 or spec.formats[0] == "zip") else spec.formats[0]
    )
    bundle_fmts = (
        tuple(f for f in spec.formats if f in ("py", "r", "ipynb", "qmd")) or None
    )
    res = execute_export(
        ctx,
        session_id=spec.session_id,
        run_ids=spec.run_ids,
        target_format=primary,
        bundle_formats=bundle_fmts if primary == "zip" else None,
        through_seq=spec.through_seq,
        leave_out=spec.leave_out,
        include_inputs=spec.include_inputs,
        preflight_sha256=body.preflight_sha256,
        keep=body.keep,
        license_text=body.license,
    )
    return json_response(
        {
            "id": res.export_id,
            "format": res.fmt,
            "file_sha256": res.file_sha256,
            "size": len(res.raw),
        },
        status_code=201,
    )


async def get_export_file_route(request: Request) -> Response:
    ctx = get_ctx(request)
    eid = request.path_params["eid"]
    row = ctx.store.fetchone(
        "SELECT format, file_sha256, manifest FROM share_export WHERE id = ?", (eid,)
    )
    if row is None:
        raise ApiHttpError(404, "not_found", f"Export file {eid!r} not found.")
    try:
        raw = ctx.store.get_blob(str(row["file_sha256"]), verify=True)
    except (KeyError, FileNotFoundError) as exc:
        raise ApiHttpError(
            404, "not_found", f"Export blob for {eid!r} not found."
        ) from exc
    fmt = str(row["format"])
    mime, default_fname = FORMAT_META.get(
        fmt, ("application/octet-stream", f"{eid}.bin")
    )
    manifest = json.loads(row["manifest"]) if row["manifest"] else []
    fname = default_fname
    if fmt == "zip" and manifest and isinstance(manifest[0], dict) and manifest[0].get("ref"):
        fname = str(manifest[0]["ref"]).split("/", 1)[0] + ".zip"
    elif len(manifest) == 1 and isinstance(manifest[0], dict) and manifest[0].get("path"):
        fname = str(manifest[0]["path"])
    return Response(
        content=raw,
        status_code=200,
        media_type=mime,
        headers={
            "Content-Disposition": content_disposition_attachment(fname),
            "X-Content-Type-Options": "nosniff",
        },
    )


async def list_project_exports(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    rows = ctx.store.fetchall(
        "SELECT * FROM share_export WHERE project_id = ? ORDER BY created_at DESC",
        (pid,),
    )
    items = []
    for r in rows:
        d = row_dict(r)
        d["manifest"] = json.loads(r["manifest"])
        d["redaction"] = json.loads(r["redaction"])
        items.append(d)
    return json_response({"items": items, "next": None})
