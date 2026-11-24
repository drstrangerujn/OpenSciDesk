"""Session-scoped specialist selection and listing HTTP routes."""

from __future__ import annotations

import json
from typing import Any

from openai4s.server import team_policy
from openai4s.server.errors import GatewayError
from openai4s.specialists import builtin_catalog, builtin_specialist


def _scope(handler: Any, store: Any, session_id: str, *, control: bool) -> dict:
    if not session_id:
        raise ValueError("session_id is required")
    frame = store.get_frame(session_id)
    identity = getattr(handler, "_team_identity", None)
    if (
        frame is None
        or (frame.get("root_frame_id") or session_id) != session_id
        or frame.get("parent_id") is not None
        or not team_policy.may_use_session(store, identity, session_id)
    ):
        raise GatewayError(404, "session not found")
    if control and not team_policy.may_control_session(store, identity, session_id):
        raise GatewayError(403, "only the session owner or an administrator may switch specialists")
    return frame


def _available(store: Any, project_id: str | None, session_id: str) -> list[dict[str, Any]]:
    custom_rows = []
    if hasattr(store, "list_agents"):
        custom_rows = list(
            store.list_agents(
                project_id=project_id,
                session_id=session_id,
                include_disabled=False,
            )
            or ()
        )
    custom = [
        {
            "name": str(row.get("name") or ""),
            "description": str(row.get("description") or ""),
            "source": "custom",
            "enabled": True,
        }
        for row in custom_rows
        if row.get("name")
    ]
    builtins = []
    profiles_svc = getattr(store, "specialist_profiles", None)
    scoped_svc = (
        profiles_svc(project_id=project_id, session_id=session_id)
        if callable(profiles_svc)
        else None
    )
    for row in builtin_catalog():
        name = str(row.get("name") or "")
        if scoped_svc is not None:
            try:
                if not scoped_svc.enabled(name):
                    continue
            except Exception:  # noqa: BLE001
                pass
        builtins.append(
            {
                "name": name,
                "description": str(row.get("description") or ""),
                "source": "builtin",
                "enabled": True,
            }
        )
    return [*custom, *builtins]


def _resolve_active(store: Any, project_id: str | None, session_id: str) -> dict[str, Any] | None:
    raw = store.get_setting(f"osd.session_specialist.{session_id}")
    if not raw:
        return None
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or not parsed.get("name"):
        return None
    requested = str(parsed["name"]).strip()
    reason = str(parsed.get("reason") or "").strip()
    if hasattr(store, "get_agent"):
        custom = store.get_agent(
            requested, project_id=project_id, session_id=session_id, include_disabled=True
        )
        if custom is not None:
            if custom.get("enabled", True) is False:
                return None
            return {
                "name": str(custom.get("name") or requested),
                "description": str(custom.get("description") or ""),
                "reason": reason,
                "source": "custom",
            }
    prof = builtin_specialist(requested)
    if prof is not None:
        return {
            "name": prof.name,
            "description": prof.description,
            "reason": reason,
            "source": "builtin",
        }
    return None


def _payload(store: Any, project_id: str | None, session_id: str) -> dict[str, Any]:
    return {
        "ok": True,
        "session_id": session_id,
        "active": _resolve_active(store, project_id, session_id),
        "available": _available(store, project_id, session_id),
    }


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    if rest != "/session" or method not in {"GET", "PUT"}:
        return False
    try:
        if method == "GET":
            session_id = str((query.get("session_id") or [""])[0] or "").strip()
            frame = _scope(handler, store, session_id, control=False)
            project_id = str(frame.get("project_id") or "default")
            handler._json(_payload(store, project_id, session_id), 200)
            return True

        body = handler._body()
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        session_id = str(body.get("session_id") or "").strip()
        frame = _scope(handler, store, session_id, control=True)
        project_id = str(frame.get("project_id") or "default")
        requested = str(body.get("name") or "").strip()
        reason = str(body.get("reason") or "selected from composer").strip()
        setting_key = f"osd.session_specialist.{session_id}"
        if not requested or requested.lower() in {"default", "none", "general", "clear"}:
            store.set_setting(setting_key, "")
            handler._json(_payload(store, project_id, session_id), 200)
            return True

        custom = (
            store.get_agent(
                requested, project_id=project_id, session_id=session_id, include_disabled=False
            )
            if hasattr(store, "get_agent")
            else None
        )
        if custom is not None:
            canonical = str(custom["name"])
        else:
            prof = builtin_specialist(requested)
            if prof is None:
                raise GatewayError(404, f"unknown specialist {requested!r}")
            canonical = prof.name

        store.set_setting(
            setting_key,
            json.dumps({"name": canonical, "reason": reason}, ensure_ascii=False),
        )
        handler._json(_payload(store, project_id, session_id), 200)
        return True
    except GatewayError as exc:
        handler._json({"ok": False, "error": exc.message}, exc.code)
        return True
    except (TypeError, ValueError) as exc:
        handler._json({"ok": False, "error": str(exc)}, 400)
        return True
