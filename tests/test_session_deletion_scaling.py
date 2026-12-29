"""Deleting a session must not read the version table once per deleted file."""

from __future__ import annotations

import pytest

from openai4s.store import Store


def _add_version(store, frame, version, path, snapshot):
    db = store._conn
    artifact = f"artifact-{version}"
    db.execute(
        "INSERT INTO artifacts(artifact_id,project_id,root_frame_id,filename,"
        "latest_version_id,created_at,updated_at) VALUES(?,?,?,?,?,1,1)",
        (artifact, "default", frame, f"{version}.csv", version),
    )
    db.execute(
        "INSERT INTO artifact_versions(version_id,artifact_id,frame_id,filename,"
        "path,snapshot_path,checksum,size_bytes,created_at) "
        "VALUES(?,?,?,?,?,?,?,1,1)",
        (version, artifact, frame, f"{version}.csv", path, snapshot, "0" * 64),
    )


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "store.db")


def _version_reads(store, frame):
    seen: list[str] = []
    store._conn.set_trace_callback(seen.append)
    try:
        result = store.delete_frame(frame)
    finally:
        store._conn.set_trace_callback(None)
    assert result["deleted"] is True
    reads = [
        sql
        for sql in seen
        if sql.lstrip().upper().startswith("SELECT") and "FROM artifact_versions" in sql
    ]
    return result, len(reads)


def test_version_table_reads_do_not_grow_with_the_number_of_files(store):
    counts = {}
    for files in (3, 60):
        frame = store.new_frame(project_id="default", status="ready")
        for index in range(files):
            name = f"{files}-{index}"
            _add_version(store, frame, name, f"/ws/{name}", f"/snap/{name}")
        store._conn.commit()
        result, counts[files] = _version_reads(store, frame)
        assert len(result["stale_paths"]) == 2 * files
    assert counts[60] == counts[3]


def test_a_path_another_session_still_names_is_not_stale(store):
    doomed = store.new_frame(project_id="default", status="ready")
    kept = store.new_frame(project_id="default", status="ready")
    _add_version(store, doomed, "d1", "/ws/d/own", "/snap/shared")
    # Named by the survivor in the *other* column.
    _add_version(store, doomed, "d2", "/ws/crossed", None)
    _add_version(store, kept, "k1", "/ws/k/own", "/snap/shared")
    _add_version(store, kept, "k2", "/ws/k/two", "/ws/crossed")
    store._conn.commit()

    result = store.delete_frame(doomed)

    assert result["stale_paths"] == ["/ws/d/own"]
    assert set(result["retained_paths"]) == {
        "/ws/k/own",
        "/snap/shared",
        "/ws/k/two",
        "/ws/crossed",
    }
