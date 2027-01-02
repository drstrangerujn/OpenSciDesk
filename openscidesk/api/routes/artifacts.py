"""openscidesk/api/routes/artifacts.py - versioned artifacts and immutable blob reads."""

from __future__ import annotations

import base64
import difflib
import json
import re
import uuid
from pathlib import Path
from typing import Any, Literal

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import (
    ArtifactCreateBody,
    ArtifactPatchBody,
    ArtifactRestoreBody,
)
from openscidesk.api.context import ApiContext
from openscidesk.api.http_util import (
    assert_not_sensitive_path,
    decode_body,
    get_ctx,
    get_project_or_404,
    parse_int_param,
    row_dict,
    validate_rel_path,
)
from openscidesk.api.security import ApiHttpError, json_response
from openscidesk.control.events import ArtifactSaved
from openscidesk.control.ledger import append_item, canonical_json, now_ms

_INLINE_SAFE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/webp", "application/pdf", "text/plain"}
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MIME_RE = re.compile(
    r'^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}'
    r'/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,127}'
    r'(?:;[ \t]*[A-Za-z0-9!#$&^_.+-]+=(?:[A-Za-z0-9!#$&^_.+-]+|"[A-Za-z0-9!#$&^_.+= \t-]*"))*\Z',
    re.ASCII,
)


def _validate_mime(mime: str) -> str:
    if (
        not isinstance(mime, str)
        or not mime.isascii()
        or "\r" in mime
        or "\n" in mime
        or not _MIME_RE.match(mime)
    ):
        raise ApiHttpError(
            422, "validation_error", f"Invalid MIME media type: {mime!r}"
        )
    return mime


def _if_none_match_matches(request: Request, sha: str) -> bool:
    headers = request.headers.getlist("if-none-match")
    if not headers:
        return False
    target = sha.lower()
    for raw in headers:
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped == "*":
            return True
        for part in stripped.split(","):
            tok = part.strip()
            if not tok:
                continue
            if tok == "*":
                return True
            if tok.startswith(("W/", "w/")):
                tok = tok[2:].strip()
            if len(tok) >= 2 and tok[0] == '"' and tok[-1] == '"':
                if tok[1:-1].lower() == target:
                    return True
    return False


def persist_project_artifact(
    ctx: ApiContext,
    *,
    project_id: str,
    rel_path: str,
    raw: bytes,
    kind: Literal["figure", "table", "document", "code", "data", "other"] = "other",
    title: str = "",
    mime: str = "application/octet-stream",
    run_id: str | None = None,
    session_id: str | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Store a versioned project artifact + blob and optionally emit ArtifactSaved."""
    safe_path = validate_rel_path(rel_path)
    assert_not_sensitive_path(safe_path)
    safe_mime = _validate_mime(mime)
    if session_id is not None:
        pre_sess = ctx.store.fetchone(
            "SELECT project_id FROM session WHERE id = ?", (session_id,)
        )
        if pre_sess is None or str(pre_sess["project_id"]) != project_id:
            raise ApiHttpError(
                422,
                "validation_error",
                f"Session {session_id!r} does not belong to project {project_id!r}.",
            )
    stamp = now_ms()
    digest = ctx.store.put_blob(raw, created_at=stamp)
    meta_json = canonical_json(meta or {}).decode("utf-8")
    with ctx.store.tx() as db:
        sess = None
        if session_id is not None:
            sess = db.execute(
                "SELECT project_id, readonly FROM session WHERE id = ?", (session_id,)
            ).fetchone()
            if sess is None or str(sess["project_id"]) != project_id:
                raise ApiHttpError(
                    422,
                    "validation_error",
                    f"Session {session_id!r} does not belong to project {project_id!r}.",
                )
        existing = db.execute(
            "SELECT id FROM artifact WHERE project_id = ? AND path = ?",
            (project_id, safe_path),
        ).fetchone()
        if existing is None:
            aid = f"ar_{uuid.uuid4().hex[:12]}"
            db.execute(
                """INSERT INTO artifact (id, project_id, path, kind, title, pinned, created_at)
                   VALUES (?, ?, ?, ?, ?, 0, ?)""",
                (aid, project_id, safe_path, kind, title or Path(safe_path).name, stamp),
            )
            next_ver = 1
        else:
            aid = str(existing["id"])
            db.execute(
                "UPDATE artifact SET deleted_at = NULL, title = COALESCE(NULLIF(?, ''), title) WHERE id = ?",
                (title, aid),
            )
            next_ver = (
                int(
                    db.execute(
                        "SELECT COALESCE(MAX(version_no), 0) FROM artifact_version WHERE artifact_id = ?",
                        (aid,),
                    ).fetchone()[0]
                )
                + 1
            )
        avid = f"av_{uuid.uuid4().hex[:12]}"
        db.execute(
            """INSERT INTO artifact_version
               (id, artifact_id, version_no, sha256, mime, run_id, meta, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (avid, aid, next_ver, digest, safe_mime, run_id, meta_json, stamp),
        )
        if session_id is not None and sess is not None and int(sess["readonly"]) == 0:
            append_item(
                db,
                session_id,
                "assistant",
                ArtifactSaved(
                    artifact_version_id=avid,
                    path=safe_path,
                    sha256=digest,
                    version_no=next_ver,
                ),
                run_id=run_id,
                blob_sha256=digest,
                ts=stamp,
            )
        art_row = db.execute("SELECT * FROM artifact WHERE id = ?", (aid,)).fetchone()
        ver_row = db.execute(
            "SELECT * FROM artifact_version WHERE id = ?", (avid,)
        ).fetchone()

    if session_id is not None:
        ctx.ws_hub.notify(session_id)
    out = row_dict(art_row)
    out["version"] = row_dict(ver_row)
    return out


async def list_project_artifacts(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    raw_limit = (request.query_params.get("limit") or "").strip()
    raw_cursor = (request.query_params.get("cursor") or "").strip()
    has_client_filter = any(
        (request.query_params.get(k) or "").strip()
        for k in ("q", "content_type", "origin")
    )
    base_sql = (
        """SELECT a.*,
                  av.id AS latest_version_id,
                  av.version_no AS latest_version_no,
                  av.sha256 AS latest_sha256,
                  av.mime AS latest_mime,
                  av.run_id AS latest_run_id
           FROM artifact a
           LEFT JOIN artifact_version av ON av.artifact_id = a.id
             AND av.version_no = (
               SELECT MAX(version_no) FROM artifact_version WHERE artifact_id = a.id
             )
           WHERE a.project_id = ? AND a.deleted_at IS NULL
           ORDER BY a.path ASC, a.id ASC"""
    )
    if raw_limit and not has_client_filter:
        limit = parse_int_param(raw_limit, default=50, lo=1, hi=100, name="limit")
        offset = 0
        if raw_cursor:
            if not raw_cursor.isascii() or not raw_cursor.isdigit():
                raise ApiHttpError(400, "invalid_cursor", "Invalid pagination cursor.")
            offset = int(raw_cursor)
        rows = ctx.store.fetchall(
            base_sql + " LIMIT ? OFFSET ?",
            (pid, limit + 1, offset),
        )
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = str(offset + len(page)) if has_more else None
        return json_response(
            {
                "items": [row_dict(r) for r in page],
                "next": next_cursor,
                "has_more": has_more,
            }
        )
    rows = ctx.store.fetchall(base_sql, (pid,))
    return json_response({"items": [row_dict(r) for r in rows], "next": None})


async def create_project_artifact(request: Request) -> Response:
    ctx = get_ctx(request)
    pid = request.path_params["pid"]
    get_project_or_404(ctx.store, pid)
    body: ArtifactCreateBody = await decode_body(request, ArtifactCreateBody)
    _validate_mime(body.mime)
    if body.content_b64 is not None:
        try:
            raw = base64.b64decode(body.content_b64.encode("ascii"), validate=True)
        except Exception as exc:
            raise ApiHttpError(
                422, "validation_error", "Invalid base64 in content_b64."
            ) from exc
    elif body.content_text is not None:
        raw = body.content_text.encode("utf-8")
    else:
        raise ApiHttpError(
            422, "validation_error", "Provide content_b64 or content_text."
        )

    out = persist_project_artifact(
        ctx,
        project_id=pid,
        rel_path=body.path,
        raw=raw,
        kind=body.kind,
        title=body.title,
        mime=body.mime,
        run_id=body.run_id,
        session_id=body.session_id,
        meta=body.meta,
    )
    return json_response(out, status_code=201)


async def get_artifact(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    row = ctx.store.fetchone("SELECT * FROM artifact WHERE id = ?", (aid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Artifact {aid!r} not found.")
    versions = ctx.store.fetchall(
        "SELECT * FROM artifact_version WHERE artifact_id = ? ORDER BY version_no ASC",
        (aid,),
    )
    out = row_dict(row)
    out["versions"] = [row_dict(v) for v in versions]
    return json_response(out)


async def patch_artifact(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    row = ctx.store.fetchone("SELECT * FROM artifact WHERE id = ?", (aid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Artifact {aid!r} not found.")
    body: ArtifactPatchBody = await decode_body(request, ArtifactPatchBody)
    title = row["title"] if body.title is None else body.title
    pinned = row["pinned"] if body.pinned is None else (1 if body.pinned else 0)
    deleted_at = row["deleted_at"]
    if body.trash is True:
        deleted_at = deleted_at or now_ms()
    elif body.restore is True:
        deleted_at = None
    with ctx.store.tx() as db:
        db.execute(
            "UPDATE artifact SET title = ?, pinned = ?, deleted_at = ? WHERE id = ?",
            (title, pinned, deleted_at, aid),
        )
        updated = db.execute("SELECT * FROM artifact WHERE id = ?", (aid,)).fetchone()
    return json_response(row_dict(updated))


async def list_artifact_versions(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    row = ctx.store.fetchone("SELECT id FROM artifact WHERE id = ?", (aid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Artifact {aid!r} not found.")
    versions = ctx.store.fetchall(
        "SELECT * FROM artifact_version WHERE artifact_id = ? ORDER BY version_no ASC",
        (aid,),
    )
    return json_response({"items": [row_dict(v) for v in versions], "next": None})


async def restore_artifact_version(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    body: ArtifactRestoreBody = await decode_body(request, ArtifactRestoreBody)
    src = ctx.store.fetchone(
        "SELECT * FROM artifact_version WHERE artifact_id = ? AND version_no = ?",
        (aid, body.version_no),
    )
    if src is None:
        raise ApiHttpError(404, "not_found", f"Version {body.version_no} of {aid!r} not found.")
    stamp = now_ms()
    with ctx.store.tx() as db:
        max_ver = int(
            db.execute(
                "SELECT COALESCE(MAX(version_no), 0) FROM artifact_version WHERE artifact_id = ?",
                (aid,),
            ).fetchone()[0]
        )
        avid = f"av_{uuid.uuid4().hex[:12]}"
        db.execute(
            """INSERT INTO artifact_version
               (id, artifact_id, version_no, sha256, mime, run_id, meta, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (avid, aid, max_ver + 1, src["sha256"], src["mime"], src["run_id"], src["meta"], stamp),
        )
        new_row = db.execute("SELECT * FROM artifact_version WHERE id = ?", (avid,)).fetchone()
    return json_response(row_dict(new_row), status_code=201)


_MAX_DIFF_BYTES = 2 * 1024 * 1024


def _resolve_artifact_and_version(
    ctx: ApiContext, aid: str, version_id: str | None = None
) -> tuple[Any, Any]:
    art = ctx.store.fetchone("SELECT * FROM artifact WHERE id = ?", (aid,))
    if art is None:
        raise ApiHttpError(404, "not_found", f"Artifact {aid!r} not found.")
    if version_id:
        av = ctx.store.fetchone(
            "SELECT * FROM artifact_version WHERE artifact_id = ? AND id = ?",
            (aid, version_id),
        )
    else:
        av = ctx.store.fetchone(
            "SELECT * FROM artifact_version WHERE artifact_id = ? ORDER BY version_no DESC LIMIT 1",
            (aid,),
        )
    if av is None:
        raise ApiHttpError(
            404, "not_found", f"Version {version_id or 'latest'!r} of {aid!r} not found."
        )
    return art, av


def _parse_json_safe(raw: Any, fallback: Any) -> Any:
    if not raw:
        return fallback
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except (ValueError, TypeError):
        return fallback


def _extract_input_paths(run_row: Any) -> list[str]:
    items = _parse_json_safe(run_row["inputs"], [])
    out: list[str] = []
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, str) and entry:
                out.append(entry)
            elif isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"]:
                out.append(entry["path"])
    return out


async def get_artifact_lineage(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    version_id = (
        request.query_params.get("version_id")
        or request.query_params.get("version")
        or None
    )
    art, av = _resolve_artifact_and_version(ctx, aid, version_id)
    run_row = (
        ctx.store.fetchone("SELECT * FROM run WHERE id = ?", (av["run_id"],))
        if av["run_id"]
        else None
    )
    input_paths = _extract_input_paths(run_row) if run_row is not None else []
    interactions: list[dict[str, Any]] = []
    captures: list[dict[str, Any]] = []
    producer: dict[str, Any] | None = None
    if run_row is not None:
        source_text = ""
        if run_row["code_sha256"]:
            try:
                source_text = ctx.store.get_blob(str(run_row["code_sha256"]), verify=True).decode(
                    "utf-8", errors="replace"
                )
            except (KeyError, FileNotFoundError):
                source_text = ""
        status_str = str(run_row["status"] or "")
        producer = {
            "kind": "cell",
            "source": source_text,
            "language": str(run_row["lang"] or ""),
            "status": status_str,
            "exit_status": status_str,
            "kernel_id": str(run_row["kernel_id"]) if run_row["kernel_id"] else None,
            "frame_id": str(run_row["session_id"]) if run_row["session_id"] else None,
            "producing_cell_id": str(run_row["id"]),
            "cell_recorded": True,
            "version_id": str(av["id"]),
            "files_written": [str(art["path"])],
            "inputs": input_paths,
        }
        interactions.append(producer)
        captures.append(
            {
                "capture_kind": "artifact_version",
                "version_id": str(av["id"]),
                "producing_cell_id": str(run_row["id"]),
                "cell_recorded": True,
            }
        )
    return json_response(
        {
            "artifact_id": str(art["id"]),
            "version_id": str(av["id"]),
            "filename": str(art["path"]),
            "interactions": interactions,
            "dependency_mappings": {"inputs": input_paths},
            "producer": producer,
            "capture_observations": captures,
        }
    )


async def get_artifact_environment(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    version_id = (
        request.query_params.get("version_id")
        or request.query_params.get("version")
        or None
    )
    art, av = _resolve_artifact_and_version(ctx, aid, version_id)
    run_row = (
        ctx.store.fetchone("SELECT * FROM run WHERE id = ?", (av["run_id"],))
        if av["run_id"]
        else None
    )
    if run_row is None or not run_row["env_sha256"]:
        raise ApiHttpError(
            404,
            "environment_snapshot_unavailable",
            "No captured environment snapshot for this artifact.",
        )
    try:
        env_bytes = ctx.store.get_blob(str(run_row["env_sha256"]), verify=True)
        env_raw = _parse_json_safe(env_bytes.decode("utf-8", errors="replace"), None)
    except (KeyError, FileNotFoundError):
        env_raw = None
    if not isinstance(env_raw, dict):
        raise ApiHttpError(
            404,
            "environment_snapshot_unavailable",
            "No captured environment snapshot for this artifact.",
        )
    raw_pkgs = env_raw.get("packages")
    pkgs: list[dict[str, Any]] = []
    if isinstance(raw_pkgs, list):
        for item in raw_pkgs:
            if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]:
                ver = item.get("version")
                pkgs.append({"name": item["name"], "version": str(ver) if ver is not None else None})
            elif isinstance(item, (list, tuple)) and len(item) >= 1 and isinstance(item[0], str) and item[0]:
                ver = item[1] if len(item) >= 2 else None
                pkgs.append({"name": item[0], "version": str(ver) if ver is not None else None})
            elif isinstance(item, str) and item.strip():
                if "==" in item:
                    n, _, v = item.partition("==")
                    pkgs.append({"name": n.strip(), "version": v.strip() or None})
                else:
                    pkgs.append({"name": item.strip(), "version": None})
    elif isinstance(raw_pkgs, dict):
        for k, v in raw_pkgs.items():
            if k:
                pkgs.append({"name": str(k), "version": str(v) if v is not None else None})
    if not pkgs and not env_raw.get("python_version") and not env_raw.get("platform"):
        raise ApiHttpError(
            404,
            "environment_snapshot_unavailable",
            "No captured environment snapshot for this artifact.",
        )
    out: dict[str, Any] = {
        "source": "captured",
        "artifact_id": str(art["id"]),
        "version_id": str(av["id"]),
        "kind": str(env_raw.get("lang") or run_row["lang"] or ""),
        "packages": pkgs,
        "package_count": len(pkgs),
    }
    for field in ("python_version", "platform", "environment_name", "interpreter", "implementation"):
        if isinstance(env_raw.get(field), str) and env_raw[field]:
            out[field] = env_raw[field]
    return json_response(out)


async def get_artifact_diff(request: Request) -> Response:
    ctx = get_ctx(request)
    aid = request.path_params["aid"]
    from_vid = (request.query_params.get("from") or "").strip()
    to_vid = (request.query_params.get("to") or "").strip()
    if not from_vid or not to_vid:
        raise ApiHttpError(
            422, "validation_error", "Query parameters 'from' and 'to' are required."
        )
    _, v_from = _resolve_artifact_and_version(ctx, aid, from_vid)
    _, v_to = _resolve_artifact_and_version(ctx, aid, to_vid)
    try:
        raw_from = ctx.store.get_blob(str(v_from["sha256"]), verify=True)
        raw_to = ctx.store.get_blob(str(v_to["sha256"]), verify=True)
    except (KeyError, FileNotFoundError) as exc:
        raise ApiHttpError(404, "not_found", "Artifact version blob not found.") from exc
    if len(raw_from) > _MAX_DIFF_BYTES or len(raw_to) > _MAX_DIFF_BYTES:
        raise ApiHttpError(
            413, "payload_too_large", "Artifact version exceeds 2 MiB diff limit."
        )
    from_lines = raw_from.decode("utf-8", errors="replace").splitlines(keepends=True)
    to_lines = raw_to.decode("utf-8", errors="replace").splitlines(keepends=True)
    diff_text = "".join(
        difflib.unified_diff(
            from_lines,
            to_lines,
            fromfile=f"v{v_from['version_no']}",
            tofile=f"v{v_to['version_no']}",
        )
    )
    return json_response(
        {"from": from_vid, "to": to_vid, "changed": bool(diff_text), "diff": diff_text}
    )


async def get_blob_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sha = request.path_params["sha"].lower()
    if not _SHA256_RE.match(sha):
        raise ApiHttpError(
            422, "validation_error", "Blob digest must be 64 lowercase hex chars."
        )
    if _if_none_match_matches(request, sha):
        row = ctx.store.fetchone(
            "SELECT inline IS NULL AS on_disk FROM blob WHERE sha256 = ?", (sha,)
        )
        if row is None or (row["on_disk"] and not ctx.store.blob_path(sha).is_file()):
            raise ApiHttpError(404, "not_found", f"Blob {sha} not found.")
        return Response(
            content=b"",
            status_code=304,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-cache",
                "ETag": f'"{sha}"',
            },
        )
    blob_row = ctx.store.fetchone(
        "SELECT size, inline FROM blob WHERE sha256 = ?", (sha,)
    )
    if blob_row is None:
        raise ApiHttpError(404, "not_found", f"Blob {sha} not found.")
    try:
        data = ctx.store.get_blob_from_row(sha, blob_row, verify=True)
    except (KeyError, FileNotFoundError) as exc:
        raise ApiHttpError(404, "not_found", f"Blob {sha} not found.") from exc
    av = ctx.store.fetchone(
        "SELECT mime FROM artifact_version WHERE sha256 = ? ORDER BY created_at DESC LIMIT 1",
        (sha,),
    )
    mime = str(av["mime"]) if av is not None else "application/octet-stream"
    disp = "inline" if mime in _INLINE_SAFE_MIMES else "attachment"
    return Response(
        content=data,
        status_code=200,
        media_type=mime,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache",
            "Content-Disposition": disp,
            "ETag": f'"{sha}"',
        },
    )
