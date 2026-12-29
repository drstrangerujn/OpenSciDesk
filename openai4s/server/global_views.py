"""Project-level Timeline and lineage views across scientific sessions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from openai4s.server.action_timeline import ActionTimelineService


class GlobalViewStore(Protocol):
    def browse_frames(self, **filters: Any) -> list[dict]: ...

    def list_artifacts(self, filters: dict | None = None) -> list[dict]: ...

    def list_versions(self, artifact_id: str) -> list[dict]: ...

    def lineage_edges_for(self, version_id: str, direction: str) -> list[str]: ...


class GlobalResearchViewService:
    """Compose bounded project-wide read models without exposing raw payloads."""

    def __init__(
        self,
        store: GlobalViewStore,
        timeline: ActionTimelineService,
    ) -> None:
        self.store = store
        self.timeline = timeline

    def timeline_view(
        self,
        project_id: str,
        *,
        limit: int = 500,
        visible_to_user_id: str | None = None,
    ) -> dict[str, Any]:
        project_id = self._project(project_id)
        limit = self._limit(limit, maximum=2000)
        frames = self.store.browse_frames(
            project_id=project_id,
            roots_only=True,
            limit=500,
            # Team mode (INV-13): a project-wide read crosses sessions, so the
            # ownership filter has to sit inside this loop's source query —
            # a handler-level frame guard cannot see what this view fans out
            # to.
            visible_to_user_id=visible_to_user_id,
        )
        sessions: dict[str, dict[str, Any]] = {}
        for frame in frames:
            root_frame_id = str(frame.get("frame_id") or "")
            if root_frame_id:
                sessions[root_frame_id] = {
                    "root_frame_id": root_frame_id,
                    "name": self._text(
                        frame.get("name") or frame.get("task_summary"), 160
                    ),
                }
        shown, total_count = self._newest_groups(sessions, limit)
        groups = [
            {**group, "session": sessions[root_frame_id]}
            for root_frame_id, group in shown
        ]
        return {
            "project_id": project_id,
            "groups": groups,
            "count": len(groups),
            "total_count": total_count,
            "truncated": total_count > len(groups),
            "session_count": len(frames),
        }

    def _newest_groups(
        self, sessions: Mapping[str, Any], limit: int
    ) -> tuple[list[tuple[str, dict[str, Any]]], int]:
        """The newest ``limit`` groups, oldest first, and how many there were.

        A project holds far more groups than one view shows. Which ones are
        shown depends only on their keys, so every other group is left unread.
        """

        ranked: list[tuple[tuple[int, str, int], str, Any]] = []
        keyed = True
        for root_frame_id in sessions:
            keys = self.timeline.recent_keys(root_frame_id, limit=500)
            if keys is None:
                keyed = False
                break
            ranked.extend(
                (
                    (int(created_at or 0), root_frame_id, int(ordinal or 0)),
                    root_frame_id,
                    ordinal,
                )
                for ordinal, created_at in keys
            )
        if not keyed:
            ranked = [
                (
                    (
                        int(group.get("created_at") or 0),
                        str(group.get("root_frame_id") or ""),
                        int(group.get("ordinal") or 0),
                    ),
                    root_frame_id,
                    group,
                )
                for root_frame_id in sessions
                for group in self.timeline.get(root_frame_id, limit=500)["groups"]
            ]
        ranked.sort(key=lambda item: item[0])
        total_count = len(ranked)
        ranked = ranked[-limit:]
        if not keyed:
            return [(root, group) for _key, root, group in ranked], total_count
        wanted: dict[str, list[int]] = {}
        for _key, root_frame_id, ordinal in ranked:
            wanted.setdefault(root_frame_id, []).append(ordinal)
        found = {
            (root_frame_id, group["ordinal"]): group
            for root_frame_id, ordinals in wanted.items()
            for group in self.timeline.groups_at(root_frame_id, ordinals)
        }
        # A session deleted meanwhile has keys but no groups any more.
        return [
            (root_frame_id, found[root_frame_id, ordinal])
            for _key, root_frame_id, ordinal in ranked
            if (root_frame_id, ordinal) in found
        ], total_count

    def lineage_view(
        self,
        project_id: str,
        *,
        limit: int = 2000,
        visible_to_user_id: str | None = None,
    ) -> dict[str, Any]:
        project_id = self._project(project_id)
        limit = self._limit(limit, maximum=5000)
        artifacts = self.store.list_artifacts({"project_id": project_id})
        if visible_to_user_id is not None:
            # An artifact is as visible as the session that produced it; an
            # artifact with no session (or a session with no ownership row)
            # is admin-only, matching browse_frames' fail-closed rule.
            team = getattr(self.store, "team", None)
            # The caller's real row, not a synthetic "member". Fabricating the
            # role made this predicate answer a question about a different
            # user than the one asking: `session_visible_to` short-circuits
            # False for a *global* guest before it consults project_members,
            # and a hardcoded "member" can never reach that branch. It is
            # latent only because the guest gate happens to refuse this route
            # earlier — an authorization input that is correct by luck of a
            # check somewhere else is one narrowing away from being wrong.
            user = None
            if team is not None:
                try:
                    user = team.get_user(str(visible_to_user_id))
                except Exception:  # noqa: BLE001 — undecidable is refused
                    user = None
            # An id we cannot resolve sees nothing, and falls through to the
            # ordinary return so the payload keeps its shape rather than
            # gaining a second one only this branch produces.
            artifacts = (
                []
                if user is None
                else [
                    a
                    for a in artifacts
                    if a.get("root_frame_id")
                    and team.session_visible_to(str(a["root_frame_id"]), user)
                ]
            )
        nodes: list[dict[str, Any]] = []
        versions: dict[str, dict[str, Any]] = {}
        for artifact in artifacts:
            artifact_id = str(artifact.get("artifact_id") or "")
            if not artifact_id:
                continue
            for version in self.store.list_versions(artifact_id):
                version_id = str(version.get("version_id") or "")
                if not version_id or len(nodes) >= limit:
                    continue
                node = {
                    "id": version_id,
                    "kind": "artifact_version",
                    "artifact_id": artifact_id,
                    "version_id": version_id,
                    "filename": self._text(
                        version.get("filename") or artifact.get("filename"), 240
                    ),
                    "root_frame_id": artifact.get("root_frame_id"),
                    "producing_cell_id": version.get("producing_cell_id"),
                    "created_at": version.get("created_at"),
                    "latest": bool(version.get("is_latest")),
                }
                nodes.append(node)
                versions[version_id] = node
        edges: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str]] = set()
        for version_id, node in versions.items():
            for output_id in self.store.lineage_edges_for(version_id, "down"):
                output_id = str(output_id or "")
                if output_id not in versions:
                    continue
                key = (version_id, output_id, "artifact_lineage")
                if key in seen:
                    continue
                seen.add(key)
                edges.append({"from": version_id, "to": output_id, "kind": key[2]})
            cell_id = str(node.get("producing_cell_id") or "")
            if cell_id:
                key = (f"cell:{cell_id}", version_id, "produced")
                if key not in seen:
                    seen.add(key)
                    edges.append({"from": key[0], "to": version_id, "kind": key[2]})
        cell_ids = sorted(
            {
                str(node["producing_cell_id"])
                for node in nodes
                if node.get("producing_cell_id")
            }
        )
        nodes = [
            *(
                {"id": f"cell:{cell_id}", "kind": "cell", "cell_id": cell_id}
                for cell_id in cell_ids
            ),
            *nodes,
        ]
        return {
            "project_id": project_id,
            "nodes": nodes,
            "edges": edges[: limit * 2],
            "artifact_count": len(artifacts),
            "version_count": len(versions),
            "truncated": len(versions) >= limit or len(edges) > limit * 2,
        }

    @staticmethod
    def _project(project_id: str) -> str:
        value = str(project_id or "").strip()
        if not value:
            raise ValueError("project_id is required")
        return value

    @staticmethod
    def _limit(value: int, *, maximum: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError("limit must be a positive integer")
        return min(value, maximum)

    @staticmethod
    def _text(value: Any, limit: int) -> str | None:
        if value in (None, ""):
            return None
        text = str(value)
        return text if len(text) <= limit else text[: limit - 1] + "…"


__all__ = ["GlobalResearchViewService", "GlobalViewStore"]
