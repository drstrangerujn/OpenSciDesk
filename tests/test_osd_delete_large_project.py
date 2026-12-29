"""A project or session with very many saved versions can be deleted."""

from __future__ import annotations

import sqlite3

import pytest

from openai4s.store import Store

VERSIONS = 40_000


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "s.db")
    if hasattr(opened._conn, "setlimit"):
        # The limit SQLite has when it is built without options.
        opened._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 32_766)
    yield opened
    opened.close()


def _session(store, tmp_path, name, versions):
    """A session with one file, saved ``versions`` times by as many cells."""
    project = store.create_project(name=name, description="", context="")["project_id"]
    root = store.new_frame(project_id=project, kind="turn")
    store.save_artifact(
        path=str(tmp_path / f"{name}.csv"),
        filename=f"{name}.csv",
        content_type="text/csv",
        size_bytes=1,
        checksum="0" * 64,
        frame_id=root,
        root_frame_id=root,
        project_id=project,
    )
    store.log_cell(
        frame_id=root,
        root_frame_id=root,
        project_id=project,
        code="1",
        result={"stdout": "", "id": f"{name}-cell"},
        cell_index=1,
    )
    db = store._conn

    def copies(table, key):
        row = dict(db.execute(f"SELECT * FROM {table} ORDER BY rowid DESC").fetchone())
        for number in range(1, versions):
            yield tuple({**row, key: f"{name}-{number}"}.values())

    for table, key in (
        ("artifact_versions", "version_id"),
        ("execution_log", "producing_cell_id"),
    ):
        columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
        db.executemany(
            f"INSERT INTO {table} VALUES({','.join('?' * len(columns))})",
            list(copies(table, key)),
        )
    db.executemany(
        "INSERT INTO lineage_edges(edge_id,input_version_id,output_version_id,"
        "created_at) VALUES(?,?,?,0)",
        [
            (f"{name}-edge-{n}", f"{name}-{n}", f"{name}-{n + 1}")
            for n in range(1, versions - 1)
        ],
    )
    db.commit()
    return project, root


def _left(store):
    return {
        table: store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("artifact_versions", "execution_log", "lineage_edges")
    }


@pytest.mark.parametrize("whole_project", [True, False])
def test_everything_is_deleted_and_the_neighbour_stays(store, tmp_path, whole_project):
    _session(store, tmp_path, "kept", 5)
    kept = _left(store)
    project, root = _session(store, tmp_path, "large", VERSIONS)

    deletions = store._frames._deletions
    result = (
        deletions.delete_project(project)
        if whole_project
        else deletions.delete_session(root)
    )

    assert result["deleted"] is True
    assert len(result["version_ids"]) == VERSIONS
    assert result["deleted_rows"]["artifact_versions"] == VERSIONS
    assert result["deleted_rows"]["execution_log"] == VERSIONS
    assert result["deleted_rows"]["lineage_edges"] == VERSIONS - 2
    assert _left(store) == kept
    assert store.get_frame(root) is None


def test_auto_mode_budget_rows_go_with_their_session(store, tmp_path):
    runs = {}
    for name in ("kept", "gone"):
        _, root = _session(store, tmp_path, name, 1)
        store._session_snapshots.ensure_branch(root_frame_id=root)
        run = store._auto_mode.start_run(
            run_id=f"run-{name}",
            root_frame_id=root,
            branch_id=root,
            turn_id="turn",
            execution_id="execution",
            mode="review_only",
            selection={},
            budgets={"max_review_rounds": 3},
            idempotency_key="start",
            owner_instance_id="owner",
        )
        store.ensure_auto_mode_budget_state(run["run_id"])
        store._auto_mode.reserve_budget(
            run_id=run["run_id"],
            admission_id=f"admission-{name}",
            consumer="review",
            action_group_id="group",
        )
        runs[name] = root

    store._frames._deletions.delete_session(runs["gone"])
    for table in ("state", "reservations", "events"):
        rows = store._conn.execute(f"SELECT run_id FROM auto_mode_budget_{table}")
        assert {row["run_id"] for row in rows} == {"run-kept"}, table
