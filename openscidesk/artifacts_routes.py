"""Artifact reference resolution routes for cached-out version chips."""

from __future__ import annotations

from typing import Any

from openai4s.server.errors import GatewayError


def _guard_meta(handler: Any, store: Any, meta: dict[str, Any]) -> None:
    """Enforce the served-artifact visibility rule through the handler.

    The gateway handler owns the real chokepoint (``_team_guard_served_
    artifact``): it resolves the owning session, honours admin private-read
    audits, and answers 404 for ownership it cannot resolve. The fallback
    below only exists for unit-test doubles without that method; it keeps
    the same rule (unknown ownership is a 404 for non-admins) without
    assuming the stub carries a full team store.
    """

    guard = getattr(handler, "_team_guard_served_artifact", None)
    if callable(guard):
        guard(meta)
        return
    identity = getattr(handler, "_team_identity", None)
    if identity is None or getattr(identity, "is_admin", False):
        return
    team = getattr(getattr(store, "team", None), "session_visible_to", None)
    if not callable(team):
        # No team surface to consult (single-user stub): this route has no
        # private sessions to protect, matching the gateway's team-off rule.
        return
    root = meta.get("root_frame_id") or meta.get("frame_id")
    if not root and meta.get("artifact_id"):
        parent = store.get_artifact(str(meta["artifact_id"]))
        root = parent.get("root_frame_id") if parent else None
    if not root or not team(str(root), identity.__dict__):
        raise GatewayError(404, "artifact not found")


def handle(
    handler: Any,
    method: str,
    rest: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    if method != "GET" or rest != "/resolve":
        return False
    ref = str((query.get("ref") or [""])[0] or "").strip()
    if not ref:
        handler._json({"ok": False, "error": "ref is required"}, 400)
        return True
    try:
        version = store.version_meta(ref)
        if version is not None:
            parent = store.get_artifact(str(version["artifact_id"]))
            if parent is None:
                raise GatewayError(404, "artifact not found")
            _guard_meta(handler, store, parent)
            handler._json(
                {
                    "ok": True,
                    "matched_by": "version",
                    "artifact_id": str(version["artifact_id"]),
                    "version_id": str(version["version_id"]),
                    "filename": version.get("filename") or parent.get("filename") or "",
                },
                200,
            )
            return True

        artifact = store.get_artifact(ref)
        matched_by = "artifact"
        if artifact is None and hasattr(store, "artifact_by_unique_filename"):
            artifact = store.artifact_by_unique_filename(ref, None)
            matched_by = "filename"
        if artifact is None:
            raise GatewayError(404, "artifact not found")
        _guard_meta(handler, store, artifact)
        handler._json(
            {
                "ok": True,
                "matched_by": matched_by,
                "artifact_id": str(artifact["artifact_id"]),
                "version_id": artifact.get("latest_version_id") or artifact.get("version_id"),
                "filename": artifact.get("filename") or "",
            },
            200,
        )
        return True
    except GatewayError as exc:
        handler._json({"ok": False, "error": exc.message}, exc.code)
        return True
