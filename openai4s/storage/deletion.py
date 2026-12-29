"""Exact lifecycle deletion for one scientific session or whole project.

SQLite foreign keys are intentionally absent from the compatibility schema, so
deletion must name every owned aggregate explicitly.  This repository owns that
single-transaction boundary and returns filesystem candidates to the server;
it never unlinks a path itself.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from typing import Any

from openai4s.storage.snapshots import revert_recovery_setting_key

# SQLite accepts 32,766 variables in one statement unless it was built with a
# higher limit. A project can hold more ids than that.
_MAX_VARIABLES = 30_000


class SessionDeletionRepository:
    """Delete durable session aggregates without crossing ownership scopes."""

    def __init__(self, connection: sqlite3.Connection, lock: Any) -> None:
        self._connection = connection
        self._lock = lock

    def project_session_ids(self, project_id: str) -> list[str]:
        """Return only canonical roots owned by ``project_id``."""

        with self._lock:
            rows = self._connection.execute(
                "SELECT frame_id FROM frames WHERE project_id=? "
                "AND (root_frame_id=frame_id OR root_frame_id IS NULL) "
                "ORDER BY created_at,frame_id",
                (project_id,),
            ).fetchall()
        return [str(row["frame_id"]) for row in rows]

    def delete_session(self, root_frame_id: str) -> dict[str, Any]:
        """Delete exactly one root session and return safe-cleanup candidates."""

        root_frame_id = self._required("root_frame_id", root_frame_id)
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                row = self._connection.execute(
                    "SELECT frame_id,root_frame_id,project_id FROM frames "
                    "WHERE frame_id=?",
                    (root_frame_id,),
                ).fetchone()
                if row is None:
                    self._connection.commit()
                    return self._empty_result(root_frame_id=root_frame_id)
                canonical = str(row["root_frame_id"] or row["frame_id"])
                if canonical != root_frame_id:
                    raise ValueError("session deletion requires a root frame id")
                frame_ids = self._frame_ids_for_roots_locked((root_frame_id,))
                artifact_ids = self._artifact_ids_locked(
                    "root_frame_id=?", (root_frame_id,)
                )
                result = self._delete_aggregate_locked(
                    root_frame_ids=(root_frame_id,),
                    frame_ids=frame_ids,
                    artifact_ids=artifact_ids,
                )
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise
        return {
            **result,
            "deleted": True,
            "project_id": str(row["project_id"]),
        }

    def delete_project(self, project_id: str) -> dict[str, Any]:
        """Delete a project using the same complete session aggregate boundary."""

        project_id = self._required("project_id", project_id)
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                project = self._connection.execute(
                    "SELECT project_id FROM projects WHERE project_id=?",
                    (project_id,),
                ).fetchone()
                root_frame_ids = tuple(self.project_session_ids(project_id))
                frame_ids = tuple(
                    str(row["frame_id"])
                    for row in self._connection.execute(
                        "SELECT frame_id FROM frames WHERE project_id=? "
                        "ORDER BY created_at,frame_id",
                        (project_id,),
                    ).fetchall()
                )
                artifact_ids = self._artifact_ids_locked("project_id=?", (project_id,))
                result = self._delete_aggregate_locked(
                    root_frame_ids=root_frame_ids,
                    frame_ids=frame_ids,
                    artifact_ids=artifact_ids,
                    project_id=project_id,
                )
                self._delete_counted(
                    result["deleted_rows"],
                    "permission_rules",
                    "scope='project' AND scope_id=?",
                    (project_id,),
                )
                self._delete_counted(
                    result["deleted_rows"],
                    "capability_states",
                    "scope='project' AND scope_id=?",
                    (project_id,),
                )
                self._delete_counted(
                    result["deleted_rows"],
                    "capability_events",
                    "scope='project' AND scope_id=?",
                    (project_id,),
                )
                for table in ("folders", "notes", "memories", "project_members", "invites"):
                    self._delete_counted(
                        result["deleted_rows"],
                        table,
                        "project_id=?",
                        (project_id,),
                    )
                self._delete_counted(
                    result["deleted_rows"],
                    "quotas",
                    "scope='project' AND scope_id=?",
                    (project_id,),
                )
                self._delete_counted(
                    result["deleted_rows"],
                    "projects",
                    "project_id=?",
                    (project_id,),
                )
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise
        return {
            **result,
            "deleted": project is not None,
            "project_id": project_id,
        }

    def _delete_aggregate_locked(
        self,
        *,
        root_frame_ids: Iterable[str],
        frame_ids: Iterable[str],
        artifact_ids: Iterable[str],
        project_id: str | None = None,
    ) -> dict[str, Any]:
        roots = self._unique(root_frame_ids)
        frames = self._unique(frame_ids)
        artifacts = self._unique(artifact_ids)
        deleted_rows: dict[str, int] = {}

        # Historical trajectory rows are session-owned content. Include delegated child
        # episodes through parent_episode_id before deleting their frames.
        episode_ids: set[str] = set()
        retired_tables = {
            row[0]
            for row in self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name GLOB 'rl_*'"
            )
        }
        if (roots or frames) and "rl_episodes" in retired_tables:
            rows = self._connection.execute(
                "SELECT episode_id FROM rl_episodes WHERE session_id IN "
                + self._marks(roots + frames),
                roots + frames,
            ).fetchall()
            episode_ids.update(str(row["episode_id"]) for row in rows)
            columns = {
                row[1] for row in self._connection.execute("PRAGMA table_info(rl_episodes)")
            }
            while episode_ids and "parent_episode_id" in columns:
                children = self._connection.execute(
                    "SELECT episode_id FROM rl_episodes WHERE parent_episode_id IN "
                    + self._marks(tuple(sorted(episode_ids))),
                    tuple(sorted(episode_ids)),
                ).fetchall()
                fresh = {str(row["episode_id"]) for row in children} - episode_ids
                if not fresh:
                    break
                episode_ids.update(fresh)
            if episode_ids:
                marks = self._marks(tuple(sorted(episode_ids)))
                params = tuple(sorted(episode_ids))
                # Run requests, results and step receipts are keyed by
                # request_id, not episode_id: reach them through the
                # episode's run receipts, then delete those receipts too.
                request_ids = ()
                if "rl_run_receipts" in retired_tables:
                    request_ids = self._unique(
                        row["request_id"]
                        for row in self._connection.execute(
                            f"SELECT request_id FROM rl_run_receipts WHERE episode_id IN {marks}",
                            params,
                        )
                    )
                if request_ids:
                    request_marks = self._marks(request_ids)
                    for table in (
                        "rl_step_receipts",
                        "rl_run_results",
                        "rl_run_requests",
                    ):
                        if table in retired_tables:
                            self._delete_counted(
                                deleted_rows,
                                table,
                                f"request_id IN {request_marks}",
                                request_ids,
                            )
                for table in (
                    "rl_run_receipts",
                    "rl_phase_bindings",
                    "rl_observations",
                    "rl_decisions",
                    "rl_segments",
                    "rl_execution_events",
                    "rl_reward_annotations",
                    "rl_cost_records",
                    "rl_dataset_snapshots",
                    "rl_episodes",
                ):
                    if table in retired_tables:
                        self._delete_counted(
                            deleted_rows, table, f"episode_id IN {marks}", params
                        )

        version_rows = []
        if artifacts:
            version_rows = self._select_any(
                "SELECT version_id,path,snapshot_path,env_snapshot_id "
                "FROM artifact_versions",
                {"artifact_id": artifacts},
            )
        version_ids = self._unique(row["version_id"] for row in version_rows)
        observation_env_rows = []
        if artifacts:
            observation_env_rows = self._select_any(
                "SELECT env_snapshot_id FROM artifact_capture_observations",
                {"artifact_id": artifacts},
            )
        cell_ids = ()
        if roots or frames:
            cell_ids = self._unique(
                row["producing_cell_id"]
                for row in self._select_any(
                    "SELECT producing_cell_id FROM execution_log",
                    {"root_frame_id": roots, "frame_id": frames},
                )
            )
        env_snapshot_ids = self._unique(
            row["env_snapshot_id"]
            for row in (*version_rows, *observation_env_rows)
            if row["env_snapshot_id"]
        )
        path_candidates = self._unique(
            path
            for row in version_rows
            for path in (row["path"], row["snapshot_path"])
            if path
        )
        tree_ids = ()
        if roots:
            tree_ids = self._unique(
                row["workspace_tree_id"]
                for row in self._connection.execute(
                    "SELECT workspace_tree_id FROM session_checkpoints "
                    f"WHERE root_frame_id IN {self._marks(roots)} "
                    "AND workspace_tree_id IS NOT NULL",
                    roots,
                ).fetchall()
            )
        group_ids = ()
        if roots:
            group_ids = self._unique(
                row["group_id"]
                for row in self._connection.execute(
                    "SELECT group_id FROM action_groups "
                    f"WHERE root_frame_id IN {self._marks(roots)}",
                    roots,
                ).fetchall()
            )

        if roots:
            root_where = f"root_frame_id IN {self._marks(roots)}"
            # Budget rows name only the run, so they go before the runs do.
            for table in (
                "auto_mode_budget_reservations",
                "auto_mode_budget_events",
                "auto_mode_budget_state",
            ):
                self._delete_counted(
                    deleted_rows,
                    table,
                    f"run_id IN (SELECT run_id FROM auto_mode_runs WHERE {root_where})",
                    roots,
                )
            # Remove Auto Mode bindings before deleting action-ledger rows.
            # Sealed repair ledgers reject event/attempt DELETE while their
            # binding exists; aggregate deletion intentionally removes the
            # owner first in this same transaction.
            for table in (
                "review_findings",
                "repair_execution_groups",
                "repair_runs",
                "permission_review_assessments",
                "review_runs",
                "auto_mode_events",
                "auto_mode_runs",
            ):
                self._delete_counted(deleted_rows, table, root_where, roots)
            self._delete_counted(
                deleted_rows,
                "auto_mode_selections",
                "scope_kind='frame' AND scope_id IN " + self._marks(roots),
                roots,
            )
        if group_ids:
            for table in ("action_events", "execution_attempts"):
                self._delete_any(deleted_rows, table, {"group_id": group_ids})
        # A saved DataPro result has the same lifecycle as its owning session,
        # project, or Artifact. Delete entries first because legacy installs
        # may have opened the database with foreign-key enforcement disabled.
        datapro_owners = {
            "root_frame_id": roots,
            "artifact_id": artifacts,
            "project_id": () if project_id is None else (project_id,),
        }
        if any(datapro_owners.values()):
            batch_ids = self._unique(
                row["batch_id"]
                for row in self._select_any(
                    "SELECT batch_id FROM datapro_index_batches", datapro_owners
                )
            )
            if batch_ids:
                for table in ("datapro_index_entries", "datapro_index_batches"):
                    self._delete_any(deleted_rows, table, {"batch_id": batch_ids})
        if roots:
            root_where = f"root_frame_id IN {self._marks(roots)}"
            # Explicit rather than relying on foreign-key cascades: older
            # databases may have been opened with enforcement disabled, and
            # the recovery ledger must never outlive the message it binds.
            delivery_ids = self._unique(
                row["delivery_id"]
                for row in self._connection.execute(
                    "SELECT delivery_id FROM completion_deliveries WHERE " + root_where,
                    roots,
                ).fetchall()
            )
            if delivery_ids:
                self._delete_any(
                    deleted_rows,
                    "completion_delivery_artifacts",
                    {"delivery_id": delivery_ids},
                )
            self._delete_counted(
                deleted_rows,
                "completion_deliveries",
                root_where,
                roots,
            )
            request_tables = {
                str(row[0])
                for row in self._connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('delegation_requests','delegation_attempts')"
                )
            }
            if "delegation_requests" in request_tables:
                request_ids = self._unique(
                    row["request_id"]
                    for row in self._connection.execute(
                        "SELECT request_id FROM delegation_requests WHERE "
                        + root_where,
                        roots,
                    ).fetchall()
                )
                if request_ids and "delegation_attempts" in request_tables:
                    self._delete_any(
                        deleted_rows, "delegation_attempts", {"request_id": request_ids}
                    )
                self._delete_counted(
                    deleted_rows, "delegation_requests", root_where, roots
                )
            for table in (
                "action_groups",
                "kernel_generations",
                "recovery_journal",
                "snapshot_operations",
                "checkpoint_state_snapshots",
                "session_checkpoints",
                "session_branch_selection",
                "session_branches",
                "delegation_steering",
                "delegation_children",
                "delegation_sessions",
                "messages",
                "shares",
            ):
                self._delete_counted(deleted_rows, table, root_where, roots)
            # Storage of the checkpoints counted above, not records of its own.
            self._connection.execute(
                f"DELETE FROM session_recipe_parts WHERE {root_where}", roots
            )

        if version_ids or frames or cell_ids:
            self._delete_any(
                deleted_rows,
                "lineage_edges",
                {
                    "input_version_id": version_ids,
                    "output_version_id": version_ids,
                    "frame_id": frames,
                    "producing_cell_id": cell_ids,
                },
            )
        if artifacts:
            for table in ("artifact_capture_observations", "artifact_versions"):
                self._delete_any(deleted_rows, table, {"artifact_id": artifacts})

        if roots or artifacts:
            self._delete_any(
                deleted_rows,
                "annotations",
                {"root_frame_id": roots, "artifact_id": artifacts},
            )
        if roots or frames:
            # The admission ledger goes with the pins it correlates. It was
            # left behind entirely: `delete_session` removed the frames and the
            # annotations and kept every row naming their root, annotation,
            # request and job ids -- the correlation record outliving
            # everything it correlates.
            #
            # Scoped to the canonical roots *and* every member frame. The
            # routes now refuse to admit against a child frame, so a
            # correctly-written row always names a root; this also sweeps the
            # ones written before that guard existed, which name a child and
            # would otherwise survive a cascade that only ever looked at roots.
            # Never artifact-scoped: an admission belongs to the session that
            # admitted it.
            self._delete_any(
                deleted_rows,
                "annotation_admissions",
                {"root_frame_id": self._unique((*roots, *frames))},
            )
        if artifacts:
            self._delete_any(deleted_rows, "artifacts", {"artifact_id": artifacts})
        if env_snapshot_ids:
            self._delete_any(
                deleted_rows,
                "env_snapshots",
                {"snapshot_id": env_snapshot_ids},
                " AND NOT EXISTS "
                "(SELECT 1 FROM artifact_versions WHERE "
                "artifact_versions.env_snapshot_id=env_snapshots.snapshot_id) "
                "AND NOT EXISTS (SELECT 1 FROM artifact_capture_observations WHERE "
                "artifact_capture_observations.env_snapshot_id="
                "env_snapshots.snapshot_id)",
            )

        if frames or roots:
            self._delete_any(
                deleted_rows,
                "execution_log",
                {"root_frame_id": roots, "frame_id": frames},
            )
        if roots:
            self._delete_counted(
                deleted_rows,
                "background_exec_receipts",
                f"root_frame_id IN {self._marks(roots)}",
                roots,
            )
        if frames:
            for table in (
                "host_call_log",
                "frame_steps",
                "plans",
                "background_exec_receipts",
                "compaction_archives",
            ):
                self._delete_any(deleted_rows, table, {"frame_id": frames})

        if roots or frames:
            self._delete_any(
                deleted_rows,
                "permission_requests",
                {"root_frame_id": roots, "frame_id": frames},
            )
            self._delete_any(
                deleted_rows,
                "permission_rules",
                {"scope_id": self._unique((*roots, *frames))},
                " AND scope='conversation'",
            )
        if roots:
            for table in ("capability_states", "capability_events"):
                self._delete_counted(
                    deleted_rows,
                    table,
                    f"scope='session' AND scope_id IN {self._marks(roots)}",
                    roots,
                )
            self._delete_counted(
                deleted_rows,
                "capability_manifests",
                f"session_id IN {self._marks(roots)}",
                roots,
            )
            # Team-mode ownership rows (M1-6): deleting the session must not
            # leave an orphan claim that a future frame id collision could
            # inherit.
            self._delete_counted(
                deleted_rows,
                "session_owners",
                f"session_id IN {self._marks(roots)}",
                roots,
            )
            for root in roots:
                for key in (
                    f"review:auto:{root}",
                    f"review:model:{root}",
                    f"delegation:{root}",
                    f"session:import-quarantine:{root}",
                    revert_recovery_setting_key(root),
                ):
                    self._delete_counted(deleted_rows, "settings", "key=?", (key,))
        for frame_id in frames:
            escaped_frame_id = (
                frame_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            self._delete_counted(
                deleted_rows,
                "settings",
                "key LIKE ? ESCAPE '\\'",
                (f"fb:{escaped_frame_id}:%",),
            )

        if project_id is not None:
            self._delete_counted(
                deleted_rows,
                "auto_mode_selections",
                "scope_kind='project' AND scope_id=?",
                (project_id,),
            )
            for table in (
                "compaction_archives",
                "permission_requests",
                "plans",
                "execution_log",
            ):
                self._delete_counted(deleted_rows, table, "project_id=?", (project_id,))
            self._delete_counted(
                deleted_rows,
                "capability_manifests",
                "project_id=?",
                (project_id,),
            )
        if frames:
            self._delete_any(deleted_rows, "frames", {"frame_id": frames})

        retained_tree_ids = self._unique(
            row["workspace_tree_id"]
            for row in self._connection.execute(
                "SELECT DISTINCT workspace_tree_id FROM session_checkpoints "
                "WHERE workspace_tree_id IS NOT NULL"
            ).fetchall()
        )
        retained_paths = self._unique(
            path
            for row in self._connection.execute(
                "SELECT path,snapshot_path FROM artifact_versions"
            ).fetchall()
            for path in (row["path"], row["snapshot_path"])
            if path
        )
        # Neither path column is indexed, so asking the table about each
        # candidate would scan every remaining version once per deleted file.
        still_referenced = frozenset(retained_paths)
        stale_paths = tuple(
            path for path in path_candidates if path not in still_referenced
        )
        return {
            "root_frame_ids": list(roots),
            "frame_ids": list(frames),
            "artifact_ids": list(artifacts),
            "version_ids": list(version_ids),
            "stale_paths": list(stale_paths),
            "cas_tree_ids": list(tree_ids),
            "retained_cas_tree_ids": list(retained_tree_ids),
            "retained_paths": list(retained_paths),
            "deleted_rows": deleted_rows,
        }

    def _artifact_ids_locked(
        self, where: str, params: tuple[Any, ...]
    ) -> tuple[str, ...]:
        return self._unique(
            row["artifact_id"]
            for row in self._connection.execute(
                f"SELECT artifact_id FROM artifacts WHERE {where}", params
            ).fetchall()
        )

    def _frame_ids_for_roots_locked(self, roots: tuple[str, ...]) -> tuple[str, ...]:
        if not roots:
            return ()
        return self._unique(
            row["frame_id"]
            for row in self._connection.execute(
                f"SELECT frame_id FROM frames WHERE frame_id IN {self._marks(roots)} "
                f"OR root_frame_id IN {self._marks(roots)}",
                roots + roots,
            ).fetchall()
        )

    def _delete_counted(
        self,
        totals: dict[str, int],
        table: str,
        where: str,
        params: tuple[Any, ...],
    ) -> None:
        cursor = self._connection.execute(f"DELETE FROM {table} WHERE {where}", params)
        totals[table] = totals.get(table, 0) + max(0, int(cursor.rowcount))

    def _delete_any(
        self,
        totals: dict[str, int],
        table: str,
        owners: dict[str, tuple[str, ...]],
        also: str = "",
    ) -> None:
        for where, params in self._any_of(owners):
            self._delete_counted(totals, table, f"({where}){also}", params)

    def _select_any(
        self, select: str, owners: dict[str, tuple[str, ...]]
    ) -> list[sqlite3.Row]:
        """Rows owned by any of ``owners``; a row may come back twice."""
        return [
            row
            for where, params in self._any_of(owners)
            for row in self._connection.execute(f"{select} WHERE {where}", params)
        ]

    @classmethod
    def _any_of(
        cls, owners: dict[str, tuple[str, ...]]
    ) -> list[tuple[str, tuple[str, ...]]]:
        """``column IN (...)`` for any column, in as few statements as fit."""
        batches = [
            (f"{column} IN {cls._marks(batch)}", batch)
            for column, values in owners.items()
            for start in range(0, len(values), _MAX_VARIABLES)
            for batch in (values[start : start + _MAX_VARIABLES],)
        ]
        if sum(len(values) for values in owners.values()) > _MAX_VARIABLES:
            return batches
        clauses, params = zip(*batches)
        return [(" OR ".join(clauses), sum(params, ()))]

    @staticmethod
    def _marks(values: tuple[Any, ...]) -> str:
        if not values:
            raise ValueError("SQL value list must not be empty")
        return "(" + ",".join("?" for _ in values) + ")"

    @staticmethod
    def _unique(values: Iterable[Any]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(str(value) for value in values if value))

    @staticmethod
    def _required(name: str, value: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
        return value.strip()

    @staticmethod
    def _empty_result(*, root_frame_id: str) -> dict[str, Any]:
        return {
            "deleted": False,
            "root_frame_ids": [root_frame_id],
            "frame_ids": [],
            "artifact_ids": [],
            "version_ids": [],
            "stale_paths": [],
            "cas_tree_ids": [],
            "retained_cas_tree_ids": [],
            "retained_paths": [],
            "deleted_rows": {},
        }


__all__ = ["SessionDeletionRepository"]
