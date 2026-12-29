"""Agent SQL can read the environments behind its own session's files."""

from __future__ import annotations

import pytest

from openai4s.store import Store


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "s.db")
    yield opened
    opened.close()


def _file(store, tmp_path, root, name, environment):
    snapshot = store.upsert_env_snapshot(
        {
            "kind": "python",
            "python_version": "3.12",
            "environment_name": environment,
            "packages": [],
        }
    )
    store.save_artifact(
        path=str(tmp_path / name),
        filename=name,
        content_type="text/csv",
        size_bytes=1,
        checksum="0" * 64,
        frame_id=root,
        root_frame_id=root,
        project_id="default",
        env_snapshot_id=snapshot,
    )
    return snapshot


def _read(store, root):
    scope = {"root_frame_id": root, "project_id": "default"}
    sql = "SELECT snapshot_id, environment_name FROM my_env_snapshots"
    return [tuple(row.values()) for row in store.query(sql, scope=scope)]


def test_a_session_sees_the_environments_of_its_own_files_only(store, tmp_path):
    mine, other, empty = (store.new_frame(kind="turn") for _ in range(3))
    first = _file(store, tmp_path, mine, "a.csv", "lab")
    # Two files from one environment are still one environment.
    assert _file(store, tmp_path, mine, "b.csv", "lab") == first
    second = _file(store, tmp_path, other, "c.csv", "other-lab")

    assert _read(store, mine) == [(first, "lab")]
    assert _read(store, other) == [(second, "other-lab")]
    assert _read(store, empty) == []


def test_every_published_view_can_be_read(store):
    from openai4s.store import _SCOPED_VIEWS

    scope = {"root_frame_id": store.new_frame(kind="turn"), "project_id": "default"}
    for view in sorted(_SCOPED_VIEWS):
        store.query(f"SELECT * FROM {view}", scope=scope)


def test_the_base_table_stays_closed(store):
    scope = {"root_frame_id": store.new_frame(kind="turn"), "project_id": "default"}
    with pytest.raises(PermissionError):
        store.query("SELECT * FROM env_snapshots", scope=scope)
