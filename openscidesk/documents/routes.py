"""OpenSciDesk document inspection, editing, rendering, and deliverable HTTP routes."""

from __future__ import annotations

import hashlib
import math
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openscidesk.api.http_util import assert_resolved_not_sensitive
from openscidesk.api.security import ApiHttpError
from openscidesk.osd import compute_states as team_policy
from openscidesk.osd.errors import GatewayError
from openscidesk.osd.preview_engine import (
    PreviewCache,
    PreviewExecutor,
    PreviewKey,
    Saturated,
    file_identity,
    if_none_match,
)

from .docx_service import edit_docx_paragraphs, inspect_docx, render_docx_preview_html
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
    "/export-deliverable",
}

#: Bounded cache & single-flight executor for rasterized PDF page PNGs.
PDF_PAGE_CACHE = PreviewCache(max_entries=128, max_bytes=48 << 20)
PDF_PAGE_EXECUTOR = PreviewExecutor(PDF_PAGE_CACHE, workers=2, max_pending=16)

_MAX_PDF_RENDER_SOURCE_BYTES = 64 * 1024 * 1024
_MAX_TEX_SOURCE_BYTES = 500_000


class ArtifactOperationError(RuntimeError):
    """Raised when registering or persisting a document artifact fails."""


@dataclass(frozen=True, slots=True)
class PromotionTarget:
    """Minimal artifact promotion target accepted by ``OsdRunner.artifacts``."""

    root_frame_id: str
    project_id: str
    workspace: Path

    @property
    def session_id(self) -> str:
        return self.root_frame_id


def _session(handler, body, store, *, require_control: bool = True):
    session_id = body.get("session_id")
    identity = getattr(handler, "_team_identity", None)
    if session_id is None or (isinstance(session_id, str) and not session_id.strip()):
        raise GatewayError(400, "session_id is required", "session_id_required")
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
    del cfg
    if not session_id:
        raise GatewayError(400, "session_id is required", "session_id_required")
    return (Path(runner.active_workspace_for(session_id)).resolve(),)


def _assert_not_sensitive(root: Path, candidate: Path, raw_rel: str = "") -> None:
    try:
        assert_resolved_not_sensitive(str(root), candidate, raw_rel)
    except ApiHttpError as exc:
        raise GatewayError(exc.status_code, exc.message, exc.code) from None


def _within(raw: str, roots: tuple[Path, ...], *, writable: bool = False) -> Path:
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError("a workspace-relative or absolute file path is required")
    path = Path(raw)
    bases = [path] if path.is_absolute() else [root / path for root in roots]
    candidates = [base.resolve() for base in bases]
    matched: list[tuple[Path, Path]] = []
    for candidate in candidates:
        for root in roots:
            if candidate != root and candidate.is_relative_to(root):
                matched.append((root, candidate))
                break
    if not matched:
        raise ValueError("path is outside the document workspace")
    for root, candidate in matched:
        _assert_not_sensitive(root, candidate, candidate.relative_to(root).as_posix())
    if writable:
        return matched[0][1]
    for _root, candidate in matched:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("document")


def _artifact_belongs_to_session(store, artifact: dict, session_id: str | None) -> bool:
    if not session_id:
        return True
    art_project = artifact.get("project_id")
    if art_project is not None:
        session = store.get_frame(session_id)
        return bool(session and str(session.get("project_id")) == str(art_project))
    return artifact.get("root_frame_id") == session_id


def _artifact_allowed_roots(cfg, roots: tuple[Path, ...]) -> tuple[Path, ...]:
    extra: list[Path] = []
    data_dir = getattr(cfg, "data_dir", None)
    if data_dir is not None:
        extra.append((Path(data_dir) / "osd-cache").resolve())
        extra.append((Path(data_dir) / "artifact-versions").resolve())
    artifacts_dir = getattr(cfg, "artifacts_dir", None)
    if artifacts_dir is not None:
        extra.append(Path(artifacts_dir).resolve())
    return (*roots, *extra)


def _artifact_path_and_meta(
    store, cfg, roots, session_id, artifact_id=None, version_id=None
) -> tuple[Path, dict[str, Any] | None]:
    version: dict[str, Any] | None = None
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
    if artifact is None or not _artifact_belongs_to_session(store, artifact, session_id):
        raise FileNotFoundError("artifact")
    if version is None and artifact.get("latest_version_id"):
        version = store.version_meta(str(artifact["latest_version_id"]))
    raw = (
        str(version["snapshot_path"])
        if version is not None and version.get("snapshot_path")
        else store.resolve_artifact_path(version_id or artifact_id)
    )
    if raw is None:
        raise FileNotFoundError("artifact")
    return _within(raw, _artifact_allowed_roots(cfg, roots)), version


def _artifact_path(store, cfg, roots, session_id, artifact_id=None, version_id=None):
    path, _ = _artifact_path_and_meta(
        store, cfg, roots, session_id, artifact_id, version_id
    )
    return path


def _source_with_meta(
    body, store, cfg, roots, suffix
) -> tuple[Path, dict[str, Any] | None]:
    version_meta: dict[str, Any] | None = None
    if body.get("artifact_id") or body.get("version_id"):
        source, version_meta = _artifact_path_and_meta(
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
    return source, version_meta


def _source(body, store, cfg, roots, suffix):
    source, _ = _source_with_meta(body, store, cfg, roots, suffix)
    return source


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _branch_cells(store: Any, session_id: str) -> list[dict[str, Any]]:
    """Query v1 ``run`` rows for *session_id* to supply deliverable methods cells."""
    raw_store = getattr(store, "raw_store", None)
    if raw_store is None and hasattr(store, "fetchall"):
        raw_store = store
    if raw_store is None:
        return []
    try:
        rows = raw_store.fetchall(
            """SELECT id, title, lang, code_sha256, status, ledger_no, created_at
               FROM run
               WHERE session_id = ?
               ORDER BY ledger_no ASC""",
            (str(session_id),),
        )
    except Exception:  # noqa: BLE001
        return []
    code_cache: dict[str, str] = {}
    unique_shas = list(
        dict.fromkeys(str(r["code_sha256"]) for r in rows if r["code_sha256"])
    )
    if unique_shas and hasattr(raw_store, "get_blob_from_row"):
        try:
            rows_by_sha: dict[str, Any] = {}
            for i in range(0, len(unique_shas), 500):
                chunk = unique_shas[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                for brow in raw_store.fetchall(
                    f"SELECT sha256, size, inline FROM blob WHERE sha256 IN ({placeholders})",
                    tuple(chunk),
                ):
                    rows_by_sha[str(brow["sha256"])] = brow
            for sha in unique_shas:
                brow = rows_by_sha.get(sha)
                if brow is None:
                    code_cache[sha] = ""
                    continue
                try:
                    raw_bytes = raw_store.get_blob_from_row(sha, brow, verify=False)
                    code_cache[sha] = raw_bytes.decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    code_cache[sha] = ""
        except Exception:  # noqa: BLE001
            code_cache.clear()

    cells: list[dict[str, Any]] = []
    for row in rows:
        code = ""
        code_sha = row["code_sha256"]
        if code_sha:
            sha_str = str(code_sha)
            if sha_str in code_cache:
                code = code_cache[sha_str]
            elif hasattr(raw_store, "get_blob"):
                try:
                    raw_bytes = raw_store.get_blob(sha_str, verify=False)
                    code = raw_bytes.decode("utf-8", errors="replace")
                except Exception:  # noqa: BLE001
                    code = ""
                code_cache[sha_str] = code
        cells.append(
            {
                "producing_cell_id": str(row["id"]),
                "run_id": str(row["id"]),
                "title": str(row["title"] or ""),
                "language": str(row["lang"] or "python"),
                "code": code,
                "status": str(row["status"] or ""),
                "ledger_no": int(row["ledger_no"]),
                "created_at": int(row["created_at"]),
            }
        )
    return cells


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
    sha = artifact.get("sha256") or artifact.get("checksum") or ""
    download_url = (
        f"/v2/blobs/{sha}" if sha else f"/v2/artifacts/{artifact['artifact_id']}"
    )
    return {
        "artifact_id": artifact["artifact_id"],
        "version_id": artifact["version_id"],
        "download_url": download_url,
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
    if artifact is None or not _artifact_belongs_to_session(store, artifact, session_id):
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

    if expected_version_id is not None:
        expected_ver = store.version_meta(expected_version_id)
        if expected_ver is None:
            raise GatewayError(
                409, "expected artifact version not found", "artifact_version_conflict"
            )
        expected_art = store.get_artifact(expected_ver["artifact_id"])
        if expected_art is None or not _artifact_belongs_to_session(
            store, expected_art, session_id
        ):
            raise GatewayError(
                409,
                "expected artifact version does not belong to this project",
                "artifact_version_conflict",
            )
        if artifact is not None:
            if str(expected_ver["artifact_id"]) != str(artifact["artifact_id"]):
                raise GatewayError(
                    409,
                    "expected_version_id belongs to a different artifact",
                    "artifact_version_conflict",
                )
        else:
            # Source was selected via workspace path: ensure expected_version_id
            # refers to that exact file, never another artifact's file.
            expected_name = expected_art.get("filename") or expected_art.get("path")
            if not isinstance(expected_name, str) or not expected_name:
                raise GatewayError(
                    409,
                    "expected_version_id does not match the selected document",
                    "artifact_version_conflict",
                )
            try:
                expected_path = _within(expected_name, roots, writable=True)
            except (ValueError, GatewayError):
                raise GatewayError(
                    409,
                    "expected_version_id belongs to a different artifact",
                    "artifact_version_conflict",
                ) from None
            if expected_path.resolve() != source.resolve():
                raise GatewayError(
                    409,
                    "expected_version_id belongs to a different artifact",
                    "artifact_version_conflict",
                )
            artifact = expected_art
        if artifact.get("latest_version_id") != expected_version_id:
            raise GatewayError(
                409, "artifact version changed", "artifact_version_conflict"
            )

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
                    art_name = Path(artifact["filename"]).name
                    if Path(art_name).suffix.lower() != ".tex":
                        raise ValueError("selected document must have a .tex extension")
                    tex_name = art_name
            pdf_dst = _within(
                Path(tex_name).with_suffix(".pdf").name, roots, writable=True
            )
    else:
        src_file = _source(body, store, cfg, roots, ".tex")
        if src_file.stat().st_size > _MAX_TEX_SOURCE_BYTES:
            raise ValueError("LaTeX source exceeds 500 KB limit")
        tex_source = src_file.read_text(encoding="utf-8", errors="replace")
        tex_name = src_file.name
        if isinstance(raw_path, str) and raw_path.strip():
            candidate = _within(raw_path, roots, writable=True)
            if candidate.suffix.lower() != ".tex":
                raise ValueError("selected document must have a .tex extension")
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
            raise ValueError(
                "scale must be a finite number between 0.5 and 3.0"
            ) from None
        if not math.isfinite(scale) or scale < 0.5 or scale > 3.0:
            raise ValueError("scale must be between 0.5 and 3.0")
        dpi = max(72, min(288, int(round(96 * scale))))

        if not pdf_render_available():
            raise GatewayError(
                503, "pdf page rendering is unavailable", "pdf_render_unavailable"
            )

        session_id = params.get("session_id")
        roots = _roots(cfg, runner, session_id)
        source, version_meta = _source_with_meta(params, store, cfg, roots, ".pdf")
        size = int(source.stat().st_size)
        if size <= 0 or size > _MAX_PDF_RENDER_SOURCE_BYTES:
            raise ValueError("PDF file is empty or exceeds render size limit")

        version_id = params.get("version_id")
        if version_meta and version_meta.get("version_id"):
            # Key by the exact resolved version's SHA-256 (O21 §2.4 Medium #5)
            # so differing bytes can never collide under the same cache key.
            snap = version_meta.get("snapshot_path")
            same_snap = bool(snap and Path(snap).resolve() == source.resolve())
            ver_sha = (
                (version_meta.get("sha256") or version_meta.get("checksum"))
                if same_snap
                else None
            )
            if not ver_sha:
                ver_sha = _file_sha256(source)
            cache_source = f"ver:{version_meta['version_id']}:sha256:{ver_sha}"
            stamp = 0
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
        target = PromotionTarget(
            session_id, session.get("project_id") or "default", roots[0]
        )
        if rest == "/export-deliverable":
            from .deliverable_bundle import export_deliverable_bundle

            workspace_dir = target.workspace
            bundle_name = body.get("bundle_name") or "deliverables"
            if not isinstance(bundle_name, str) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", bundle_name
            ):
                raise ValueError("invalid bundle_name")
            out_dir = workspace_dir / f".{bundle_name}_bundle"
            cells = body.get("cells")
            if cells is None:
                cells = _branch_cells(store, target.root_frame_id)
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
                if bundle_res.get("zip_path")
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
