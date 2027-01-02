"""Artifact reference resolution routes for cached-out version chips."""

from __future__ import annotations

from typing import Any

from openscidesk.osd.errors import OsdError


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
                raise OsdError(404, "artifact not found")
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
            raise OsdError(404, "artifact not found")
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
    except OsdError as exc:
        handler._json({"ok": False, "error": exc.message}, exc.code)
        return True
