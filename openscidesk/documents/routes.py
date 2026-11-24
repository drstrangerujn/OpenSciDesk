"""OpenSciDesk document and handoff HTTP routes."""

from __future__ import annotations

import re
from pathlib import Path

from openai4s.server import team_policy
from openai4s.server.artifacts import ArtifactOperationError, PromotionTarget
from openai4s.server.errors import GatewayError
from openai4s.server.notebook_export import NotebookExportService
from openai4s.server.urls import artifact_version_url

from .docx_service import edit_docx_paragraphs, inspect_docx, render_docx_preview_html
from .handoff_export import export_rocrate_package
from .pdf_anchor import extract_pdf_pages, search_pdf_quote
from .zotero_docx_core import Refused

_ROUTES = {
    "/docx/inspect",
    "/docx/preview-html",
    "/docx/edit",
    "/pdf/pages",
    "/pdf/find-quote",
    "/export-rocrate",
}


def _session(handler, body, store):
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
        or not team_policy.may_control_session(store, identity, session_id)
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


def handle(handler, method, rest, query, cfg, store, runner) -> bool:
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
                default = source.with_name(source.stem + ".revised.docx")
                if not any(default.is_relative_to(root) for root in roots):
                    default = roots[0] / default.name
                destination = _within(
                    body.get("dst_path", str(default)), roots, writable=True
                )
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
