"""openscidesk/api/export_util.py - unified load->preflight->redact->render->record export pipeline."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from openscidesk.api.context import ApiContext
from openscidesk.api.http_util import (
    assert_not_sensitive_path,
    assert_resolved_not_sensitive,
    resolve_workspace_path,
    validate_rel_path,
)
from openscidesk.api.security import ApiHttpError, conflict_error
from openscidesk.control.ledger import canonical_json, now_ms

if TYPE_CHECKING:
    from collections.abc import Mapping

    from openscidesk.export import ExportData, PreflightReport


def collect_preflight_inputs(
    data: ExportData, inputs: Mapping[str, bytes] | None = None
) -> tuple[dict[str, str], list[str]]:
    from openscidesk.export import collect_preflight_inputs as _collect

    return _collect(data, inputs=inputs)

MAX_EXPORT_INPUT_FILES = 100
MAX_EXPORT_INPUT_BYTES = 50 * 1024 * 1024


def load_export_inputs(
    ctx: ApiContext,
    data: ExportData,
    *,
    max_files: int = MAX_EXPORT_INPUT_FILES,
    max_total_bytes: int = MAX_EXPORT_INPUT_BYTES,
) -> dict[str, bytes]:
    """Load non-sensitive workspace input files referenced by runs (P2-15)."""
    prow = ctx.store.fetchone(
        "SELECT root_path FROM project WHERE id = ?", (data.project_id,)
    )
    if prow is None:
        return {}
    root_path = str(prow["root_path"])
    inputs: dict[str, bytes] = {}
    total_bytes = 0
    for r in data.runs:
        for inp in r.inputs:
            raw_path = str(inp.get("path", "")).strip()
            if not raw_path or len(inputs) >= max_files:
                continue
            try:
                safe_rel = validate_rel_path(raw_path)
                if safe_rel in inputs:
                    continue
                assert_not_sensitive_path(safe_rel)
                target = resolve_workspace_path(root_path, safe_rel)
                assert_resolved_not_sensitive(root_path, target, safe_rel)
            except ApiHttpError:
                continue
            if not target.is_file():
                continue
            try:
                sz = target.stat().st_size
                if sz < 0 or total_bytes + sz > max_total_bytes:
                    continue
                raw = target.read_bytes()
            except OSError:
                continue
            if total_bytes + len(raw) > max_total_bytes:
                continue
            inputs[safe_rel] = raw
            total_bytes += len(raw)
    return inputs


ExportFormat = Literal["html", "zip", "py", "r", "ipynb", "qmd"]

FORMAT_META: dict[str, tuple[str, str]] = {
    "html": ("text/html; charset=utf-8", "report.html"),
    "zip": ("application/zip", "export.zip"),
    "py": ("text/x-python; charset=utf-8", "run.py"),
    "r": ("text/plain; charset=utf-8", "run.R"),
    "ipynb": ("application/x-ipynb+json", "analysis.ipynb"),
    "qmd": ("text/markdown; charset=utf-8", "analysis.qmd"),
}


@dataclass(frozen=True)
class RenderedExport:
    export_id: str
    fmt: ExportFormat
    file_sha256: str
    raw: bytes
    mime: str
    filename: str
    preflight_sha256: str


def load_scoped_export_data(
    ctx: ApiContext,
    *,
    session_id: str | None = None,
    run_ids: Sequence[str] = (),
    leave_out: Sequence[str] = (),
    through_seq: int | None = None,
) -> ExportData:
    """Load export data enforcing ``through_seq`` on items & runs and scoping artifacts to session."""
    from openscidesk.export import ExportData, RunRec, load_export_data

    with ctx.store._lock:
        data = load_export_data(
            ctx.store.conn,
            session_id=session_id,
            run_ids=run_ids,
            blob_dir=ctx.store.blobs_dir,
            leave_out=leave_out,
            through_seq=through_seq,
            app_version=ctx.app_version,
        )
        if session_id is None:
            return data

        runs = list(data.runs)
        if through_seq is not None:
            allowed_run_rows = ctx.store.conn.execute(
                "SELECT DISTINCT run_id FROM item WHERE session_id = ? AND seq <= ? AND run_id IS NOT NULL",
                (session_id, through_seq),
            ).fetchall()
            allowed_run_ids = {str(r[0]) for r in allowed_run_rows}
            runs = [r for r in runs if r.id in allowed_run_ids]

        session_run_ids = {r.id for r in runs}
        if through_seq is not None:
            art_item_rows = ctx.store.conn.execute(
                """SELECT DISTINCT json_extract(data, '$.artifact_version_id')
                   FROM item WHERE session_id = ? AND seq <= ? AND kind = 'artifact'""",
                (session_id, through_seq),
            ).fetchall()
        else:
            art_item_rows = ctx.store.conn.execute(
                """SELECT DISTINCT json_extract(data, '$.artifact_version_id')
                   FROM item WHERE session_id = ? AND kind = 'artifact'""",
                (session_id,),
            ).fetchall()
        session_av_ids = {str(r[0]) for r in art_item_rows if r[0]}

        scoped_artifacts = tuple(
            art
            for art in data.artifacts
            if (art.run_id is not None and art.run_id in session_run_ids)
            or art.version_id in session_av_ids
        )
        scoped_av_set = {a.version_id for a in scoped_artifacts}
        scoped_runs = tuple(
            RunRec(
                **{
                    **r.__dict__,
                    "artifacts": tuple(
                        a for a in r.artifacts if a.version_id in scoped_av_set
                    ),
                }
            )
            for r in runs
        )
        return ExportData(
            project_id=data.project_id,
            project_name=data.project_name,
            title=data.title,
            runs=scoped_runs,
            artifacts=scoped_artifacts,
            body_markdown=data.body_markdown,
            badge=data.badge,
            badge_note=data.badge_note,
            checked_at=data.checked_at,
            findings=data.findings,
            citations=data.citations,
            app_version=data.app_version,
        )


def enforce_preflight_gate(
    pf: PreflightReport, expected_sha: str | None
) -> None:
    if expected_sha is not None and pf.preflight_sha256 != expected_sha:
        raise conflict_error(
            "preflight_stale",
            "Export content changed since preflight.",
            detail={"expected": pf.preflight_sha256},
        )
    blocks = [h for h in pf.hits if h.action == "block"]
    if blocks:
        raise conflict_error(
            "export_blocked",
            f"Export blocked by {len(blocks)} unresolved sensitive finding(s). Redact them first.",
            detail={
                "preflight_sha256": pf.preflight_sha256,
                "block_count": len(blocks),
                "hits": [
                    {
                        "file": h.file,
                        "offset": h.offset,
                        "rule": h.rule,
                        "action": h.action,
                        "preview": h.preview,
                    }
                    for h in blocks
                ],
            },
        )


def _record_share_export(
    ctx: ApiContext,
    *,
    project_id: str,
    session_id: str | None,
    fmt: ExportFormat,
    through_seq: int | None,
    manifest: list[dict[str, Any]] | None,
    manifest_single_path: str | None = None,
    redaction: dict[str, Any],
    file_bytes: bytes,
) -> tuple[str, str]:
    eid = f"exp_{uuid.uuid4().hex[:12]}"
    stamp = now_ms()
    f_sha = ctx.store.put_blob(file_bytes, created_at=stamp)
    final_manifest = (
        [{"path": manifest_single_path, "sha256": f_sha, "size": len(file_bytes)}]
        if manifest is None and manifest_single_path is not None
        else (manifest or [])
    )
    with ctx.store.tx() as db:
        db.execute(
            """INSERT INTO share_export
               (id, project_id, session_id, format, through_seq, manifest, redaction,
                file_sha256, size, app_version, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                eid,
                project_id,
                session_id,
                fmt,
                through_seq,
                canonical_json(final_manifest).decode("utf-8"),
                canonical_json(redaction).decode("utf-8"),
                f_sha,
                len(file_bytes),
                ctx.app_version,
                stamp,
            ),
        )
    return eid, f_sha


def execute_export(
    ctx: ApiContext,
    *,
    session_id: str | None = None,
    run_ids: Sequence[str] = (),
    target_format: ExportFormat,
    bundle_formats: tuple[str, ...] | None = None,
    through_seq: int | None = None,
    leave_out: Sequence[str] = (),
    include_inputs: bool = False,
    preflight_sha256: str | None = None,
    keep: Collection[tuple[str, int]] = (),
    license_text: str | None = None,
    data: ExportData | None = None,
) -> RenderedExport:
    """Unified load -> preflight -> redact -> render -> record pipeline."""
    from openscidesk.export import (
        PreflightStaleError,
        build_bundle,
        preflight,
        redact_export_data,
        redaction_summary,
        render_ipynb,
        render_python,
        render_qmd,
        render_r,
        render_report_html,
    )
    from openscidesk.export.bundle import collect_preflight_inputs as _collect_pf
    from openscidesk.export.redact import group_hits_by_file

    if data is None:
        try:
            data = load_scoped_export_data(
                ctx,
                session_id=session_id,
                run_ids=run_ids,
                leave_out=leave_out,
                through_seq=through_seq,
            )
        except ValueError as exc:
            raise ApiHttpError(404, "not_found", str(exc)) from exc

    input_files = load_export_inputs(ctx, data) if include_inputs else None
    decoded_cache: dict[str, tuple[bytes, str, str]] = {}
    texts, binaries = _collect_pf(data, inputs=input_files, _decoded_out=decoded_cache)
    pf = preflight(texts, binary_files=binaries)
    enforce_preflight_gate(pf, preflight_sha256)
    pf_texts = dict(texts)

    manifest_single_path: str | None = None
    manifest: list[dict[str, Any]] | None
    if target_format == "zip":
        try:
            bundle = build_bundle(
                data,
                include_inputs=include_inputs,
                inputs=input_files,
                keep=keep,
                expected_preflight_sha256=preflight_sha256,
                license_text=license_text,
                formats=bundle_formats,
                preflight_report=pf,
                _preflight_texts=pf_texts,
                _decoded_cache=decoded_cache,
            )
        except PreflightStaleError as exc:
            raise conflict_error(
                "preflight_stale", "Export payload changed after preflight."
            ) from exc
        raw = bundle.archive_bytes
        mime, fname = "application/zip", f"{bundle.root_dir}.zip"
        manifest = bundle.manifest
        red_summary = bundle.redaction
        proj_id = data.project_id
    else:
        clean_data, _, _ = redact_export_data(
            data,
            keep=keep,
            _preflight_texts=pf_texts,
            _preflight_hits=group_hits_by_file(pf.hits),
            _decoded_cache=decoded_cache,
        )
        red_summary = redaction_summary(pf, keep=keep)
        mime, fname = FORMAT_META[target_format]
        if target_format == "html":
            rendered = render_report_html(clean_data)
        elif target_format == "r":
            rendered = render_r(clean_data)
        elif target_format == "ipynb":
            rendered = render_ipynb(clean_data)
        elif target_format == "qmd":
            rendered = render_qmd(clean_data)
        else:
            rendered = render_python(clean_data)
        raw = rendered.encode("utf-8")
        manifest = None
        manifest_single_path = fname
        proj_id = clean_data.project_id

    eid, f_sha = _record_share_export(
        ctx,
        project_id=proj_id,
        session_id=session_id,
        fmt=target_format,
        through_seq=through_seq,
        manifest=manifest,
        manifest_single_path=manifest_single_path,
        redaction=red_summary,
        file_bytes=raw,
    )
    return RenderedExport(eid, target_format, f_sha, raw, mime, fname, pf.preflight_sha256)
