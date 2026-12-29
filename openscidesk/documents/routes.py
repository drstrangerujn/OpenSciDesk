"""OpenSciDesk document and handoff HTTP routes."""

from __future__ import annotations

import math
import os
import re
import uuid
from pathlib import Path

from openai4s.server import team_policy
from openai4s.server.artifacts import ArtifactOperationError, PromotionTarget
from openai4s.server.errors import GatewayError
from openai4s.server.notebook_export import NotebookExportService
from openai4s.server.preview_engine import (
    PreviewCache,
    PreviewExecutor,
    PreviewKey,
    Saturated,
    file_identity,
    if_none_match,
)
from openai4s.server.urls import artifact_version_url

from .docx_service import edit_docx_paragraphs, inspect_docx, render_docx_preview_html
from .handoff_export import export_rocrate_package
from .pdf_anchor import extract_pdf_pages, search_pdf_quote
from .render_tools import (
    compile_latex_sandboxed,
    pdf_render_available,
    render_pdf_page_png,
    tex_compile_available,
)
from .zotero_docx_core import Refused

_ROUTES = {
    "/docx/inspect",
    "/docx/preview-html",
    "/docx/edit",
    "/pdf/pages",
    "/pdf/find-quote",
    "/latex/compile",
    "/export-rocrate",
    "/export-deliverable",
}

#: Bounded cache & single-flight executor for rasterized PDF page PNGs.
PDF_PAGE_CACHE = PreviewCache(max_entries=128, max_bytes=48 << 20)
PDF_PAGE_EXECUTOR = PreviewExecutor(PDF_PAGE_CACHE, workers=2, max_pending=16)

_MAX_PDF_RENDER_SOURCE_BYTES = 64 * 1024 * 1024
_MAX_TEX_SOURCE_BYTES = 500_000


def _session(handler, body, store, *, require_control: bool = True):
    session_id = body.get("session_id")
    identity = getattr(handler, "_team_identity", None)
    if session_id is None:
        if identity is not None:
            raise GatewayError(400, "session_id is required in team mode")
        return None
    if not isinstance(session_id, str) or not re.fullmatch(
        r"[A-Za-z0-9_-]+", session_id
    ):
        raise ValueError("invalid session_id")
    session = store.get_frame(session_id)
    if (
        session is None
        or session.get("root_frame_id") not in (None, session_id)
        or not team_policy.may_use_session(store, identity, session_id)
        or (
            require_control
            and not team_policy.may_control_session(store, identity, session_id)
        )
    ):
        raise GatewayError(404, "session not found")
    project_id = session.get("project_id") or "default"
    if body.get("project_id") not in (None, project_id):
        raise GatewayError(404, "session not found")
    return session


def _roots(cfg, runner, session_id: str | None) -> tuple[Path, ...]:
    if session_id:
        return (Path(runner.active_workspace_for(session_id)).resolve(),)
    return (
        (Path(cfg.data_dir) / "agent-workspaces").resolve(),
        Path(cfg.artifacts_dir).resolve(),
    )


def _within(raw: str, roots: tuple[Path, ...], *, writable: bool = False) -> Path:
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError("a workspace-relative or absolute file path is required")
    path = Path(raw)
    bases = [path] if path.is_absolute() else [root / path for root in roots]
    candidates = [base.resolve() for base in bases]
    allowed = [
        candidate
        for candidate in candidates
        if any(candidate != root and candidate.is_relative_to(root) for root in roots)
    ]
    if not allowed:
        raise ValueError("path is outside the document workspace")
    if writable:
        return allowed[0]
    for candidate in allowed:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("document")


def _artifact_path(store, cfg, roots, session_id, artifact_id=None, version_id=None):
    if version_id is not None:
        if not isinstance(version_id, str):
            raise ValueError("version_id must be a string")
        version = store.version_meta(version_id)
        if version is None or artifact_id not in (None, version["artifact_id"]):
            raise FileNotFoundError("artifact")
        artifact_id = version["artifact_id"]
    elif not isinstance(artifact_id, str):
        raise ValueError("artifact_id must be a string")
    artifact = store.get_artifact(artifact_id)
    if artifact is None or (session_id and artifact.get("root_frame_id") != session_id):
        raise FileNotFoundError("artifact")
    raw = store.resolve_artifact_path(version_id or artifact_id)
    if raw is None:
        raise FileNotFoundError("artifact")
    versions = (Path(cfg.data_dir) / "artifact-versions").resolve()
    return _within(raw, (*roots, versions))


def _source(body, store, cfg, roots, suffix):
    if body.get("artifact_id") or body.get("version_id"):
        source = _artifact_path(
            store,
            cfg,
            roots,
            body.get("session_id"),
            body.get("artifact_id"),
            body.get("version_id"),
        )
    else:
        source = _within(body.get("path", body.get("src_path")), roots)
    if source.suffix.lower() != suffix:
        raise ValueError(f"selected document must have a {suffix} extension")
    return source


def _publish(runner, target: PromotionTarget | None, path: Path, sha256=None) -> dict:
    if target is None or not hasattr(runner, "artifacts"):
        return {}
    artifact = runner.artifacts.register_file(
        target,
        path,
        None,
        runner.hub.emitter(target.root_frame_id),
        expected_checksum=sha256,
    )
    if artifact is None:
        raise OSError("could not register document artifact")
    return {
        "artifact_id": artifact["artifact_id"],
        "version_id": artifact["version_id"],
        "download_url": artifact_version_url(artifact["version_id"]),
    }


def _session_artifacts(store, cfg, target, cells, roots) -> list[dict]:
    visible_cells = {cell.get("producing_cell_id") for cell in cells}
    artifacts = []
    for artifact in store.list_artifacts({"root_frame_id": target.root_frame_id}):
        name = artifact["filename"]
        if (artifact.get("priority") or 0) < 0 or name.endswith(".science.zip"):
            continue
        # Cell records follow the active branch projection. A file without a
        # producer belongs in the export if it is present in that workspace.
        for version in store.list_versions(artifact["artifact_id"]):
            producer = version.get("producing_cell_id")
            if producer:
                if producer not in visible_cells:
                    continue
            else:
                try:
                    _within(name, roots)
                except FileNotFoundError:
                    continue
            path = _artifact_path(
                store,
                cfg,
                roots,
                target.root_frame_id,
                artifact["artifact_id"],
                version["version_id"],
            )
            artifacts.append(
                {"name": name, "path": path, "sha256": version.get("checksum")}
            )
            break
    return artifacts


def _export(body, session, target, roots, cfg, store, runner):
    directory = target.workspace if target else roots[-1]
    output = _within(
        body.get(
            "out_zip_path",
            body.get("output_path", str(directory / "session.science.zip")),
        ),
        roots,
        writable=True,
    )
    if not output.name.endswith(".science.zip"):
        raise ValueError("output filename must end in .science.zip")
    project_meta = body.get("project_meta", {})
    session_meta = body.get("session_meta", {})
    artifacts = body.get("artifacts")
    cells = body.get("cells")
    frozen_plan = body.get("frozen_plan")
    if target:
        branch = store.active_session_branch(target.root_frame_id)
        if cells is None:
            cells = NotebookExportService(store)._branch_cells(
                target.root_frame_id, branch
            )
        if "project_meta" not in body:
            project = store.get_project(target.project_id) or {}
            project_meta = {
                key: project[key]
                for key in ("project_id", "name", "description", "created_at")
                if key in project
            }
            project_meta.setdefault("project_id", target.project_id)
        if "session_meta" not in body:
            session_meta = {
                key: session[key]
                for key in ("frame_id", "name", "title", "description", "created_at")
                if key in session
            }
            session_meta["branch_id"] = branch
        if not isinstance(cells, list) or any(
            not isinstance(cell, dict) for cell in cells
        ):
            raise ValueError("cells must be a list of execution records")
        if artifacts is None:
            artifacts = _session_artifacts(store, cfg, target, cells, roots)
        if frozen_plan is None:
            try:
                from openscidesk.review.plan_freeze import (
                    list_analysis_plans,
                    verify_plan_chain,
                )
            except ModuleNotFoundError as error:
                if error.name != "openscidesk.review.plan_freeze":
                    raise
            else:
                plans = list_analysis_plans(
                    store, target.project_id, target.root_frame_id
                )
                if plans and not verify_plan_chain(
                    plans,
                    project_id=target.project_id,
                    session_id=target.root_frame_id,
                ):
                    raise GatewayError(
                        409, "stored analysis plan chain failed verification"
                    )
                frozen_plan = plans[-1] if plans else None
    if "artifacts" in body:
        if not isinstance(artifacts, list) or any(
            not isinstance(item, dict) for item in artifacts
        ):
            raise ValueError("artifacts must be a list of file records")
        artifacts = [
            {**item, "path": _within(item["path"], roots)} if item.get("path") else item
            for item in artifacts
        ]
    include = body.get("include")
    aside_store = None
    if isinstance(include, dict) and include.get("aside") and getattr(cfg, "data_dir", None):
        from openscidesk.aside.store import AsideStore

        aside_store = AsideStore(Path(cfg.data_dir) / "osd_aside.db")
    result = export_rocrate_package(
        project_meta,
        session_meta,
        cells if cells is not None else [],
        artifacts if artifacts is not None else [],
        body.get("review_receipt"),
        frozen_plan,
        output,
        include=include,
        store=store,
        aside_store=aside_store,
    )
    return {
        **result,
        "filename": output.name,
        **_publish(runner, target, output, result["sha256"]),
    }


def _edits(value):
    if not isinstance(value, dict):
        raise ValueError("edits must map paragraph indices to strings")
    if any(
        not isinstance(key, str) or not re.fullmatch(r"0|[1-9][0-9]{0,9}", key)
        for key in value
    ):
        raise ValueError("edits must use zero-based paragraph indices")
    return {int(key): text for key, text in value.items()}


def _resolve_artifact_record(store, session_id, artifact_id=None, version_id=None):
    """Look up the matching artifact row when artifact or version IDs are supplied."""
    resolved_artifact_id = artifact_id
    resolved_version_id = version_id
    if resolved_version_id is not None:
        if not isinstance(resolved_version_id, str) or not resolved_version_id:
            raise ValueError("version_id must be a string")
        version = store.version_meta(resolved_version_id)
        if version is None or resolved_artifact_id not in (None, version["artifact_id"]):
            return None, None
        resolved_artifact_id = version["artifact_id"]
    elif resolved_artifact_id is not None and (
        not isinstance(resolved_artifact_id, str) or not resolved_artifact_id
    ):
        raise ValueError("artifact_id must be a string")
    if not resolved_artifact_id:
        return None, None
    artifact = store.get_artifact(resolved_artifact_id)
    if artifact is None or (session_id and artifact.get("root_frame_id") != session_id):
        return None, None
    return artifact, resolved_version_id


def _edit_docx(body, source: Path, roots: tuple[Path, ...], store, runner, target):
    in_place = body.get("in_place", False)
    if type(in_place) is not bool:
        raise ValueError("in_place must be a boolean")
    if "expected_version_id" in body and body.get("expected_version_id") is not None:
        expected_version_id = body.get("expected_version_id")
        if not isinstance(expected_version_id, str) or not expected_version_id.strip():
            raise ValueError("expected_version_id must be a nonempty string")
        expected_version_id = expected_version_id.strip()
    else:
        expected_version_id = None

    session_id = body.get("session_id")
    artifact, _ = _resolve_artifact_record(
        store,
        session_id,
        body.get("artifact_id"),
        body.get("version_id"),
    )
    if artifact is None and expected_version_id is not None and not (
        body.get("artifact_id") or body.get("version_id")
    ):
        artifact, _ = _resolve_artifact_record(
            store, session_id, None, expected_version_id
        )
    if expected_version_id is not None:
        if artifact is not None and artifact.get("latest_version_id") != expected_version_id:
            raise GatewayError(409, "artifact version changed", "artifact_version_conflict")

    if not in_place:
        default = source.with_name(source.stem + ".revised.docx")
        if not any(default.is_relative_to(root) for root in roots):
            default = roots[0] / default.name
        destination = _within(body.get("dst_path", str(default)), roots, writable=True)
        if destination.suffix.lower() != ".docx":
            raise ValueError("destination must have a .docx extension")
        result = edit_docx_paragraphs(
            source,
            destination,
            _edits(body.get("edits", {})),
            body.get("new_style"),
            body.get("allow_heavy_rewrite", True),
        )
        result.update(_publish(runner, target, destination))
        return result

    raw_target = None
    if artifact is not None and artifact.get("filename"):
        raw_target = str(artifact["filename"])
    else:
        raw_target = body.get("path", body.get("src_path"))
    if isinstance(raw_target, str) and raw_target:
        try:
            destination = _within(raw_target, roots, writable=False)
        except FileNotFoundError:
            destination = _within(raw_target, roots, writable=True)
    else:
        destination = _within(source.name, roots, writable=True)
    if destination.suffix.lower() != ".docx":
        raise ValueError("destination must have a .docx extension")
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.tmp.docx"
    try:
        result = edit_docx_paragraphs(
            source,
            tmp_dst,
            _edits(body.get("edits", {})),
            body.get("new_style"),
            body.get("allow_heavy_rewrite", True),
        )
        os.replace(tmp_dst, destination)
    except Exception:
        tmp_dst.unlink(missing_ok=True)
        raise
    result["path"] = str(destination)
    result["output_path"] = str(destination)
    result.update(_publish(runner, target, destination))
    return result


def _compile_latex(body, session_id: str | None, target, roots, cfg, store, runner):
    if not tex_compile_available():
        raise GatewayError(
            503, "LaTeX compiler is unavailable", "tex_compile_unavailable"
        )
    has_inline = "source" in body and body.get("source") is not None
    raw_path = body.get("path") or body.get("src_path")
    asset_dir: Path | None = None
    tex_source: str
    tex_name = "document.tex"

    if has_inline:
        raw_source = body["source"]
        if not isinstance(raw_source, str):
            raise ValueError("LaTeX source must be a string")
        if len(raw_source.encode("utf-8")) > _MAX_TEX_SOURCE_BYTES:
            raise ValueError("LaTeX source exceeds 500 KB limit")
        tex_source = raw_source
        if isinstance(raw_path, str) and raw_path.strip():
            candidate = _within(raw_path, roots, writable=True)
            if candidate.suffix.lower() != ".tex":
                raise ValueError("selected document must have a .tex extension")
            tex_name = candidate.name
            if candidate.parent.is_dir():
                asset_dir = candidate.parent
            pdf_dst = candidate.with_suffix(".pdf")
        else:
            if body.get("artifact_id") or body.get("version_id"):
                artifact, _ = _resolve_artifact_record(
                    store, session_id, body.get("artifact_id"), body.get("version_id")
                )
                if artifact and artifact.get("filename"):
                    tex_name = Path(artifact["filename"]).name
            pdf_dst = _within(Path(tex_name).with_suffix(".pdf").name, roots, writable=True)
    else:
        src_file = _source(body, store, cfg, roots, ".tex")
        if src_file.stat().st_size > _MAX_TEX_SOURCE_BYTES:
            raise ValueError("LaTeX source exceeds 500 KB limit")
        tex_source = src_file.read_text(encoding="utf-8", errors="replace")
        tex_name = src_file.name
        if isinstance(raw_path, str) and raw_path.strip():
            candidate = _within(raw_path, roots, writable=True)
            asset_dir = candidate.parent if candidate.parent.is_dir() else roots[0]
            pdf_dst = candidate.with_suffix(".pdf")
        else:
            asset_dir = (
                src_file.parent
                if any(src_file.is_relative_to(r) for r in roots)
                else roots[0]
            )
            pdf_dst = _within(src_file.with_suffix(".pdf").name, roots, writable=True)

    ok, pdf_bytes, log_text = compile_latex_sandboxed(tex_source, tex_name, asset_dir)
    if not ok or pdf_bytes is None:
        return {
            "ok": False,
            "log": log_text,
            "error": "LaTeX compilation failed",
        }

    pdf_dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_pdf = pdf_dst.parent / f".{pdf_dst.name}.{uuid.uuid4().hex}.tmp.pdf"
    try:
        tmp_pdf.write_bytes(pdf_bytes)
        os.replace(tmp_pdf, pdf_dst)
    except Exception:
        tmp_pdf.unlink(missing_ok=True)
        raise

    pub = _publish(runner, target, pdf_dst)
    pdf_artifact = {
        "id": pub.get("artifact_id"),
        "artifact_id": pub.get("artifact_id"),
        "version_id": pub.get("version_id"),
        "filename": pdf_dst.name,
    }
    if not pdf_artifact["artifact_id"]:
        pdf_artifact["path"] = str(pdf_dst)
    if target is not None and hasattr(runner, "hub"):
        emitter = runner.hub.emitter(target.root_frame_id)
        if callable(emitter):
            emitter(
                {
                    "type": "latex_compile",
                    "ok": True,
                    "filename": pdf_dst.name,
                    "pdf_artifact": pdf_artifact,
                }
            )
    return {
        "ok": True,
        "log": log_text,
        "pdf_artifact": pdf_artifact,
        **pub,
    }


def _handle_pdf_page_image(handler, query, cfg, store, runner) -> bool:
    send = getattr(handler, "_send", None)
    send = send if callable(send) else None
    params = {
        k: v[0] if isinstance(v, list) and v else v for k, v in (query or {}).items()
    }
    request_etag = None
    headers = getattr(handler, "headers", None)
    if headers is not None:
        get_header = getattr(headers, "get", None)
        if callable(get_header):
            request_etag = get_header("If-None-Match")

    etag = ""
    cache_control = "private, no-cache"
    try:
        _session(handler, params, store, require_control=False)
        raw_page = params.get("page")
        try:
            page = int(str(raw_page))
        except (TypeError, ValueError):
            raise ValueError("page must be an integer between 1 and 10000") from None
        if page < 1 or page > 10000:
            raise ValueError("page must be between 1 and 10000")

        raw_scale = params.get("scale", "1.5")
        try:
            scale = float(str(raw_scale))
        except (TypeError, ValueError):
            raise ValueError("scale must be a finite number between 0.5 and 3.0") from None
        if not math.isfinite(scale) or scale < 0.5 or scale > 3.0:
            raise ValueError("scale must be between 0.5 and 3.0")
        dpi = max(72, min(288, int(round(96 * scale))))

        if not pdf_render_available():
            raise GatewayError(
                503, "pdf page rendering is unavailable", "pdf_render_unavailable"
            )

        session_id = params.get("session_id")
        roots = _roots(cfg, runner, session_id)
        source = _source(params, store, cfg, roots, ".pdf")
        size = int(source.stat().st_size)
        if size <= 0 or size > _MAX_PDF_RENDER_SOURCE_BYTES:
            raise ValueError("PDF file is empty or exceeds render size limit")

        version_id = params.get("version_id")
        artifact_id = params.get("artifact_id")
        version_meta = None
        if artifact_id or version_id:
            art, ver_id = _resolve_artifact_record(
                store, session_id, artifact_id, version_id
            )
            eff_ver_id = ver_id or (art.get("latest_version_id") if art else None)
            if eff_ver_id:
                version_meta = store.version_meta(eff_ver_id)
        if version_meta and version_meta.get("version_id"):
            cache_source = f"ver:{version_meta['version_id']}"
            stamp = 0
            size = int(version_meta.get("size_bytes") or size)
            cache_control = (
                "private, max-age=31536000, immutable"
                if version_id
                else "private, no-cache"
            )
        else:
            with source.open("rb") as opened:
                cache_source, stamp, size = file_identity(
                    f"path:{os.path.realpath(source)}", opened
                )
            cache_control = "private, no-cache"

        key = PreviewKey(
            "/pdf/page-image",
            cache_source,
            stamp,
            size,
            (("dpi", dpi), ("page", page)),
        )
        etag = key.etag()
        if send is not None and if_none_match(request_etag, etag):
            send(
                304,
                b"",
                "image/png",
                extra={"ETag": etag, "Cache-Control": cache_control},
            )
            return True

        def build():
            return render_pdf_page_png(source.read_bytes(), page, dpi), "image/png"

        result = PDF_PAGE_EXECUTOR.get_or_build(key, build, timeout=12.0)
    except Saturated:
        if send is not None:
            send(
                503,
                b'{"error": "pdf render queue is busy; retry shortly"}',
                "application/json; charset=utf-8",
                extra={"Retry-After": "2", "ETag": etag},
            )
        else:
            handler._json({"error": "pdf render queue is busy; retry shortly"}, 503)
    except TimeoutError:
        if send is not None:
            send(
                504,
                b'{"error": "pdf page render timed out"}',
                "application/json; charset=utf-8",
                extra={"ETag": etag},
            )
        else:
            handler._json({"error": "pdf page render timed out"}, 504)
    except GatewayError as exc:
        handler._json({"error": exc.message, "code": exc.error_code}, exc.code)
    except ValueError as exc:
        handler._json({"error": str(exc)}, 400)
    except FileNotFoundError:
        handler._json({"error": "document or pdf page not found"}, 404)
    except OSError:
        handler._json({"error": "pdf page could not be rendered"}, 500)
    else:
        if send is not None:
            send(
                200,
                result.body,
                result.content_type,
                extra={"ETag": result.etag, "Cache-Control": cache_control},
            )
        else:
            handler._bytes = {
                "status": 200,
                "body": result.body,
                "content_type": result.content_type,
                "etag": result.etag,
                "cache_control": cache_control,
            }
    return True


def handle(handler, method, rest, query, cfg, store, runner) -> bool:
    if method == "GET" and rest == "/pdf/page-image":
        return _handle_pdf_page_image(handler, query, cfg, store, runner)
    if method != "POST" or rest not in _ROUTES:
        return False
    try:
        body = handler._body()
        session = _session(handler, body, store)
        session_id = body.get("session_id")
        roots = _roots(cfg, runner, session_id)
        target = (
            PromotionTarget(
                session_id, session.get("project_id") or "default", roots[0]
            )
            if session
            else None
        )
        if rest == "/export-rocrate":
            result = _export(body, session, target, roots, cfg, store, runner)
        elif rest == "/export-deliverable":
            from .deliverable_bundle import export_deliverable_bundle

            workspace_dir = target.workspace if target else roots[0]
            bundle_name = body.get("bundle_name") or "deliverables"
            if not isinstance(bundle_name, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", bundle_name
            ):
                raise ValueError("invalid bundle_name")
            out_dir = workspace_dir / f".{bundle_name}_bundle"
            cells = body.get("cells")
            if cells is None and target is not None:
                branch = store.active_session_branch(target.root_frame_id)
                cells = NotebookExportService(store)._branch_cells(
                    target.root_frame_id, branch
                )
            make_zip = body.get("make_zip", True)
            if not isinstance(make_zip, bool):
                raise ValueError("make_zip must be a boolean")
            sections = {
                key: body.get(key, True)
                for key in ("include_figures", "include_tables", "include_methods")
            }
            for key, value in sections.items():
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be a boolean")
            bundle_res = export_deliverable_bundle(
                workspace_dir,
                out_dir,
                title=str(body.get("title") or "Research Deliverables"),
                files=body.get("files"),
                cells=cells,
                table_csv_paths=body.get("table_csv_paths"),
                make_zip=make_zip,
                word_tables=True,
                **sections,
            )
            published = (
                _publish(runner, target, Path(bundle_res["zip_path"]))
                if target is not None and bundle_res.get("zip_path")
                else {}
            )
            result = {**bundle_res, **published}
        elif rest == "/latex/compile":
            result = _compile_latex(
                body, session_id, target, roots, cfg, store, runner
            )
        else:
            source = _source(
                body, store, cfg, roots, ".pdf" if rest.startswith("/pdf/") else ".docx"
            )
            if rest == "/pdf/pages":
                result = {"pages": extract_pdf_pages(source)}
            elif rest == "/pdf/find-quote":
                result = search_pdf_quote(source, body.get("quote"))
            elif rest == "/docx/inspect":
                result = inspect_docx(source)
            elif rest == "/docx/preview-html":
                result = {"html": render_docx_preview_html(source)}
            else:
                result = _edit_docx(body, source, roots, store, runner, target)
    except GatewayError as exc:
        handler._json({"error": exc.message, "code": exc.error_code}, exc.code)
    except ValueError as exc:
        handler._json({"error": str(exc)}, 400)
    except Refused as exc:
        handler._json({"error": str(exc), "code": "docx_refused"}, 422)
    except FileNotFoundError:
        handler._json({"error": "document or artifact not found"}, 404)
    except (OSError, ArtifactOperationError):
        handler._json({"error": "document data could not be read or written"}, 500)
    else:
        handler._json({"ok": True, **result}, 200)
    return True
