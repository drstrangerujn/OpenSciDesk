"""openscidesk/api/routes/artifacts.py - versioned artifacts and immutable blob reads."""

from __future__ import annotations

import base64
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
    decode_body,
    get_ctx,
    get_project_or_404,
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
    rows = ctx.store.fetchall(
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
           ORDER BY a.path ASC""",
        (pid,),
    )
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


async def get_blob_route(request: Request) -> Response:
    ctx = get_ctx(request)
    sha = request.path_params["sha"].lower()
    if not _SHA256_RE.match(sha):
        raise ApiHttpError(
            422, "validation_error", "Blob digest must be 64 lowercase hex chars."
        )
    try:
        data = ctx.store.get_blob(sha, verify=True)
    except (KeyError, FileNotFoundError) as exc:
        raise ApiHttpError(404, "not_found", f"Blob {sha} not found.") from exc
    if _if_none_match_matches(request, sha):
        return Response(
            content=b"",
            status_code=304,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-cache",
                "ETag": f'"{sha}"',
            },
        )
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
