"""openscidesk/api/routes/files.py - workspace file listing, sandboxed download, and locked CAS writes."""

from __future__ import annotations

import contextlib
import fnmatch
import mimetypes
import os
import stat
import uuid
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.http_util import (
    assert_not_sensitive_path,
    assert_resolved_not_sensitive,
    content_disposition_attachment,
    ensure_filesystem_root,
    get_ctx,
    get_project_or_404,
    is_sensitive_name,
    is_sensitive_rel_path,
    resolve_workspace_path,
    validate_rel_path,
)
from openscidesk.api.security import (
    ApiHttpError,
    check_optional_if_match,
    json_response,
    require_if_match,
)
from openscidesk.control.ledger import sha256_bytes


async def list_project_files(request: Request) -> Response:
    ctx = get_ctx(request)
    proj = get_project_or_404(ctx.store, request.path_params["pid"])
    sub = request.query_params.get("path") or ""
    glob_pat = request.query_params.get("glob") or "*"
    root = ensure_filesystem_root(proj["root_path"])
    if sub:
        safe_sub = validate_rel_path(sub)
        assert_not_sensitive_path(safe_sub)
        base = resolve_workspace_path(proj["root_path"], safe_sub)
        assert_resolved_not_sensitive(proj["root_path"], base, safe_sub)
    else:
        base = root
    items: list[dict[str, Any]] = []
    if base.is_dir():
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            if is_sensitive_name(entry.name):
                continue
            if not fnmatch.fnmatch(entry.name, glob_pat):
                continue
            rel = entry.relative_to(root).as_posix()
            if is_sensitive_rel_path(rel):
                continue
            try:
                resolved = entry.resolve()
                resolved_rel = resolved.relative_to(root)
                if any(is_sensitive_name(p) for p in resolved_rel.parts):
                    continue
            except (OSError, ValueError):
                pass
            try:
                st = entry.stat()
                items.append(
                    {
                        "path": rel,
                        "size": st.st_size,
                        "is_dir": stat.S_ISDIR(st.st_mode),
                        "mtime_ns": st.st_mtime_ns,
                        "broken_symlink": False,
                    }
                )
            except OSError:
                try:
                    lst = entry.lstat()
                    mtime_ns = lst.st_mtime_ns
                except OSError:
                    mtime_ns = 0
                items.append(
                    {
                        "path": rel,
                        "size": 0,
                        "is_dir": False,
                        "mtime_ns": mtime_ns,
                        "broken_symlink": True,
                    }
                )
    return json_response({"items": items, "next": None})


async def get_project_file(request: Request) -> Response:
    ctx = get_ctx(request)
    proj = get_project_or_404(ctx.store, request.path_params["pid"])
    ensure_filesystem_root(proj["root_path"])
    rel = request.query_params.get("path") or ""
    safe_rel = validate_rel_path(rel)
    assert_not_sensitive_path(safe_rel)
    target = resolve_workspace_path(proj["root_path"], safe_rel)
    assert_resolved_not_sensitive(proj["root_path"], target, safe_rel)
    if not target.is_file():
        raise ApiHttpError(404, "not_found", f"File {rel!r} not found.")
    data = target.read_bytes()
    digest = sha256_bytes(data)
    mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return Response(
        content=data,
        status_code=200,
        media_type=mime,
        headers={
            "ETag": f'"{digest}"',
            "X-File-Sha256": digest,
            "Content-Disposition": content_disposition_attachment(target.name),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


async def put_project_file(request: Request) -> Response:
    ctx = get_ctx(request)
    proj = get_project_or_404(ctx.store, request.path_params["pid"])
    ensure_filesystem_root(proj["root_path"])
    rel = request.query_params.get("path") or ""
    safe_rel = validate_rel_path(rel)
    assert_not_sensitive_path(safe_rel)
    target = resolve_workspace_path(proj["root_path"], safe_rel)
    assert_resolved_not_sensitive(proj["root_path"], target, safe_rel)

    # Read full body BEFORE locking & checking If-Match so concurrent PUTs cannot interleave.
    data = await request.body()

    async with ctx.file_lock(str(target)):
        orig_mode: int | None = None
        if target.exists():
            if not target.is_file():
                raise ApiHttpError(400, "invalid_path", "Target path is a directory.")
            orig_mode = target.stat().st_mode & 0o7777
            current_sha = sha256_bytes(target.read_bytes())
            require_if_match(request.headers, current_sha)
        else:
            check_optional_if_match(request.headers, None)

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp.write_bytes(data)
            if orig_mode is not None:
                os.chmod(tmp, orig_mode)
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise

    new_sha = sha256_bytes(data)
    return json_response(
        {"path": safe_rel, "size": len(data), "sha256": new_sha},
        status_code=200,
        headers={"ETag": f'"{new_sha}"', "X-File-Sha256": new_sha},
    )


async def delete_project_file(request: Request) -> Response:
    ctx = get_ctx(request)
    proj = get_project_or_404(ctx.store, request.path_params["pid"])
    ensure_filesystem_root(proj["root_path"])
    rel = request.query_params.get("path") or ""
    safe_rel = validate_rel_path(rel)
    assert_not_sensitive_path(safe_rel)
    target = resolve_workspace_path(proj["root_path"], safe_rel)
    assert_resolved_not_sensitive(proj["root_path"], target, safe_rel)
    async with ctx.file_lock(str(target)):
        if not target.is_file():
            raise ApiHttpError(404, "not_found", f"File {rel!r} not found.")
        current_sha = sha256_bytes(target.read_bytes())
        require_if_match(request.headers, current_sha)
        target.unlink()
    return json_response({"deleted": True, "path": safe_rel})
