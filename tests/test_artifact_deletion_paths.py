"""Which files an artifact deletion hands back, and what deciding that costs."""

from __future__ import annotations

import os

import pytest

from openai4s.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "store.db")


def _add_version(store, artifact, version, path, snapshot):
    store._conn.execute(
        "INSERT OR IGNORE INTO artifacts(artifact_id,project_id,root_frame_id,"
        "filename,created_at,updated_at) VALUES(?,'default','root',?,1,1)",
        (artifact, f"{artifact}.csv"),
    )
    store._conn.execute(
        "INSERT INTO artifact_versions(version_id,artifact_id,frame_id,filename,"
        "path,snapshot_path,checksum,size_bytes,created_at) "
        "VALUES(?,?,'root',?,?,?,?,1,1)",
        (version, artifact, f"{artifact}.csv", path, snapshot, "0" * 64),
    )
    store._conn.commit()


def test_a_file_a_survivor_names_differently_is_kept(store, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "table.csv").write_text("x", "utf-8")
    (real / "own.csv").write_text("x", "utf-8")
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    through_link = str(alias / "table.csv")
    _add_version(store, "gone", "g1", through_link, str(real / "own.csv"))
    _add_version(store, "gone", "g2", "/snap/same-spelling", None)
    _add_version(store, "kept", "k1", str(real / "table.csv"), "/snap/same-spelling")

    assert store.delete_artifact("gone") == [str(real / "own.csv")]


def test_each_surviving_path_is_resolved_at_most_once(store, monkeypatch):
    deleted_versions, survivors = 8, 40
    for index in range(deleted_versions):
        _add_version(store, "gone", f"g{index}", f"/ws/g{index}", f"/snap/g{index}")
    for index in range(survivors):
        _add_version(store, "kept", f"k{index}", f"/ws/k{index}", f"/snap/k{index}")
    resolved: list[str] = []
    real = os.path.realpath

    def counting(path, *args, **kwargs):
        resolved.append(str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", counting)
    stale = store.delete_artifact("gone")

    assert len(stale) == 2 * deleted_versions
    assert len(resolved) <= 2 * (deleted_versions + survivors)
