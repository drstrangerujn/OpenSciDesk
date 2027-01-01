"""HTTP routes for ``/api/v1/osd/skills/*``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openscidesk.domain_packs.registry import request_owner
from openscidesk.osd import egress_sync
from openscidesk.osd.errors import OsdError
from openscidesk.runtime.egress import EgressBlockedError

from .github_import import (
    check_github_updates,
    install_github_skills,
    list_github_bundles,
    preview_github_repo,
)


def _optional_string(body: dict, key: str) -> str | None:
    val = body.get(key)
    if val is None or val == "":
        return None
    if not isinstance(val, str):
        raise ValueError(f"{key} must be a string")
    return val.strip() or None


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    route = (method, (rest or "/").rstrip("/") or "/")
    if route not in {
        ("POST", "/github/preview"),
        ("POST", "/github/install"),
        ("GET", "/github/bundles"),
        ("POST", "/github/check-updates"),
    }:
        return False

    try:
        owner = request_owner(handler, cfg)
        base_data_dir = getattr(cfg, "data_dir", None) if cfg is not None else None
        if owner is None or not base_data_dir:
            raise OsdError(401, "login required")
        data_dir = Path(base_data_dir) / "skills"
        body = handler._body() if method == "POST" else {}
        if route == ("GET", "/github/bundles"):
            payload = {"ok": True, "bundles": list_github_bundles(data_dir)}
        elif route == ("POST", "/github/preview"):
            repo = _optional_string(body, "repo")
            if not repo:
                raise ValueError("repo is required (owner/repo)")
            payload = preview_github_repo(
                repo,
                ref=_optional_string(body, "ref"),
                data_dir=data_dir,
            )
        elif route == ("POST", "/github/install"):
            repo = _optional_string(body, "repo")
            if not repo:
                raise ValueError("repo is required (owner/repo)")
            names = body.get("skill_names")
            if names is not None and (
                not isinstance(names, list)
                or not all(isinstance(item, str) for item in names)
            ):
                raise ValueError("skill_names must be a list of strings")
            overwrite = body.get("overwrite", False)
            if not isinstance(overwrite, bool):
                raise ValueError("overwrite must be a boolean")
            payload = install_github_skills(
                repo,
                ref=_optional_string(body, "ref"),
                skill_names=names,
                data_dir=data_dir,
                overwrite=overwrite,
            )
        else:
            payload = check_github_updates(
                data_dir,
                repo=_optional_string(body, "repo"),
            )
    except OsdError as exc:
        handler._json({"ok": False, "error": exc.message}, exc.code)
        return True
    except (egress_sync.EgressBlocked, EgressBlockedError) as exc:
        handler._json({"ok": False, "error": str(exc)}, 403)
        return True
    except PermissionError:
        handler._json({"ok": False, "error": "unsafe Skill storage"}, 403)
        return True
    except KeyError as exc:
        handler._json(
            {"ok": False, "error": str(exc.args[0] if exc.args else exc)}, 404
        )
        return True
    except ValueError as exc:
        handler._json({"ok": False, "error": str(exc)}, 400)
        return True
    except Exception as exc:  # noqa: BLE001
        handler._json({"ok": False, "error": str(exc)}, 502)
        return True
    handler._json(payload, 200)
    return True
