"""HTTP routes for ``/api/v1/osd/packs/*``.

Dispatched by ``openscidesk.router`` with ``rest`` holding everything after
``/osd/packs`` — ``"/list"``, ``"/skills/import-dir"``, ``"/skills/<name>"``,
``""`` for the bare prefix. Responses go through ``handler._json()``.
"""

from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from openscidesk.domain_packs.registry import (
    LOCAL_OWNER,
    DomainPackRegistry,
    owner_data_dir,
    owner_in_session,
    request_owner,
)
from openscidesk.domain_packs.skill_importer import SkillImporter
from openscidesk.osd import compute_states

_KNOWN_METHODS = {
    "/list": {"GET"},
    "/custom": {"POST"},
    "/active": {"PUT"},
    "/skills": {"GET"},
    "/skills/import-dir": {"POST"},
    "/skills/import-zip": {"POST"},
    "/skills/import-github": {"POST"},
}

_CUSTOM_EDIT = re.compile(r"^/custom/([a-z][a-z0-9_]{1,63})$")
_SKILL_PATCH = re.compile(r"^/skills/([^/]+)$")

# Only an operator can authorize reading an arbitrary server-local import path.
_ADMIN_ONLY_METHODS = {
    "/skills/import-dir": {"POST"},
    "/skills/import-zip": {"POST"},
}


class _HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    data_dir = _data_dir(cfg)
    rest = (rest or "/").rstrip("/") or "/"
    try:
        owner = request_owner(handler, cfg)
        if owner is None:
            raise _HttpError(401, "login required")
        registry = DomainPackRegistry(data_dir, owner=owner)
        # Match the runtime Skill loader's single-owner compatibility path.
        skills_dir = (
            data_dir if owner == LOCAL_OWNER else owner_data_dir(data_dir, owner)
        )
        edit = _CUSTOM_EDIT.fullmatch(rest)
        skill_patch = _SKILL_PATCH.fullmatch(rest)
        if edit and method == "PUT":
            pack = registry.update_custom(edit.group(1), _request_body(handler))
            payload, status = {"ok": True, "pack": pack}, 200
        elif rest == "/":
            if method != "GET":
                raise _HttpError(405, f"method {method} is not allowed for /osd/packs")
            payload, status = _overview(), 200
        elif skill_patch and method == "PATCH":
            payload, status = _patch_skill(
                handler, unquote(skill_patch.group(1)), skills_dir
            )
        elif rest in _KNOWN_METHODS:
            if method not in _KNOWN_METHODS[rest]:
                raise _HttpError(405, f"method {method} is not allowed for {rest}")
            if method in _ADMIN_ONLY_METHODS.get(rest, ()):
                _require_admin(handler)
            payload, status = _dispatch(handler, rest, registry, skills_dir, store)
        else:
            raise _HttpError(404, f"unknown domain packs route: {rest}")
    except _HttpError as exc:
        payload, status = {"error": str(exc)}, exc.status
    except KeyError as exc:
        payload, status = {"error": str(exc.args[0] if exc.args else "not found")}, 404
    except (ValueError, FileNotFoundError) as exc:
        payload, status = {"error": str(exc)}, 400
    except (OSError, sqlite3.Error):
        payload, status = {"error": "domain packs storage error"}, 500
    handler._json(payload, status)
    return True


def _require_admin(handler: Any) -> None:
    if not compute_states.may_change_instance_config(handler):
        raise _HttpError(403, "administrator permission required")


def _require_scope(handler: Any, store: Any, body: dict) -> None:
    """Authorize scoped preferences within the requester's own bindings.

    A project preference applies only to this actor's sessions in that
    project. A session preference additionally requires exact ownership.
    """
    identity = getattr(handler, "_team_identity", None)
    if identity is None:
        return
    session_id = body.get("session_id")
    if session_id:
        frame = store.get_frame(session_id)
        if (
            not frame or frame.get("parent_id") is not None
            or (frame.get("root_frame_id") or session_id) != session_id
            or not owner_in_session(store, session_id, identity.user_id)
            or (
                body.get("project_id")
                and frame.get("project_id") != body["project_id"]
            )
        ):
            raise _HttpError(404, "session not found")
        return
    project_id = body.get("project_id")
    if project_id:
        if not compute_states.may_administer_project(store, identity, str(project_id)):
            raise _HttpError(403, "project membership required")
        return
    # The default is local to the authenticated owner.


def _dispatch(
    handler: Any, rest: str, registry: DomainPackRegistry, skills_dir: Path, store: Any
) -> tuple[dict, int]:
    if rest == "/list":
        return {
            "ok": True,
            "packs": registry.list_packs(),
            "active": registry.resolve(),
        }, 200
    if rest == "/custom":
        return {"ok": True, "pack": registry.create_custom(_request_body(handler))}, 200
    if rest == "/active":
        body = _request_body(handler)
        for key in ("project_id", "session_id"):
            if body.get(key) is not None and not isinstance(body[key], str):
                raise ValueError(f"{key} must be a string")
        _require_scope(handler, store, body)
        pack_id = body.get("pack_id")
        if not isinstance(pack_id, str) or not pack_id.strip():
            raise ValueError("pack_id is required")
        binding = registry.bind(
            pack_id.strip(),
            project_id=body.get("project_id"),
            session_id=body.get("session_id"),
        )
        return {"ok": True, "binding": binding}, 200
    if rest == "/skills":
        return {"ok": True, "skills": SkillImporter(skills_dir).list_skills()}, 200
    if rest.startswith("/skills/import-"):
        return _import_skills(handler, rest, skills_dir), 200
    raise _HttpError(404, f"unknown domain packs route: {rest}")


def _import_skills(handler: Any, rest: str, data_dir: Path) -> dict:
    body = _request_body(handler)
    importer = SkillImporter(data_dir)
    name = body.get("name")
    if rest == "/skills/import-dir":
        path = body.get("dir_path")
        if not path:
            raise ValueError("dir_path is required")
        imported = importer.import_directory(path, name=name)
    elif rest == "/skills/import-zip":
        path = body.get("zip_path")
        if not path:
            raise ValueError("zip_path is required")
        imported = importer.import_zip(path, name=name)
    else:
        repo = body.get("repo")
        if not repo:
            raise ValueError("repo is required")
        imported = importer.import_github(repo, ref=body.get("ref"), name=name)
    return {"ok": True, "imported": imported}


def _patch_skill(handler: Any, name: str, data_dir: Path) -> tuple[dict, int]:
    body = _request_body(handler)
    if not isinstance(body.get("enabled"), bool):
        raise ValueError("enabled must be a boolean")
    record = SkillImporter(data_dir).set_enabled(name, body["enabled"])
    return {"ok": True, "skill": record}, 200


def _overview() -> dict:
    routes = sorted(
        f"{allowed_method} /api/v1/osd/packs{rest}"
        for rest, allowed in _KNOWN_METHODS.items()
        for allowed_method in allowed
    )
    routes.append("PUT /api/v1/osd/packs/custom/{pack_id}")
    return {"ok": True, "product": "openscidesk-domain-packs", "routes": routes}


def _default_data_dir() -> Path:
    raw = (os.environ.get("OPENSCIDESK_DATA_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".openscidesk"


def _data_dir(cfg: Any) -> Path:
    data_dir = getattr(cfg, "data_dir", None)
    if data_dir:
        return Path(data_dir).expanduser()
    return _default_data_dir()


def _request_body(handler: Any) -> dict:
    reader = getattr(handler, "_body", None)
    payload = reader() if callable(reader) else None
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    return payload
