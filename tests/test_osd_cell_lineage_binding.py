"""What a Cell read is linked to its outputs without rereading the session."""

from __future__ import annotations

import os
import random

import pytest

from openai4s.server.notebook_lineage import bind_cell_lineage
from openai4s.store import Store


@pytest.fixture()
def store(tmp_path):
    opened = Store(tmp_path / "s.db")
    yield opened
    opened.close()


def _artifact(store, artifact_id, filename, *, session="s1", project="default", at=1):
    store._conn.execute(
        "INSERT INTO artifacts(artifact_id,filename,project_id,root_frame_id,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?)",
        (artifact_id, filename, project, session, at, at),
    )


def _version(store, version_id, artifact_id, path, *, snapshot=None, at=1):
    store._conn.execute(
        "INSERT INTO artifact_versions(version_id,artifact_id,filename,path,"
        "snapshot_path,created_at) VALUES(?,?,?,?,?,?)",
        (version_id, artifact_id, "x", str(path), snapshot and str(snapshot), at),
    )


def _edges(store):
    return sorted(
        tuple(row)
        for row in store._conn.execute(
            "SELECT input_version_id,output_version_id,producing_cell_id,frame_id"
            " FROM lineage_edges"
        )
    )


def _bind(store, workspace, reads, outputs):
    return bind_cell_lineage(
        store,
        workspace=workspace,
        artifacts=[{"version_id": value} for value in outputs],
        root_frame_id="s1",
        project_id="default",
        producing_cell_id="cell-1",
        observed_reads=reads,
    )


def test_every_input_is_linked_to_every_output(store, tmp_path) -> None:
    for name in ("a", "b", "fig", "table"):
        _artifact(store, f"art-{name}", f"{name}.csv")
        _version(store, f"v-{name}", f"art-{name}", tmp_path / f"{name}.csv")
    reads = _bind(
        store, tmp_path, ["a.csv", "b.csv", "a.csv", "notes.txt"], ["v-fig", "v-table"]
    )
    assert reads == ["a.csv", "b.csv", "notes.txt"]
    assert _edges(store) == [
        ("v-a", "v-fig", "cell-1", "s1"),
        ("v-a", "v-table", "cell-1", "s1"),
        ("v-b", "v-fig", "cell-1", "s1"),
        ("v-b", "v-table", "cell-1", "s1"),
    ]


def test_an_overwritten_input_links_to_its_previous_version(store, tmp_path) -> None:
    _artifact(store, "art", "counts.csv")
    for number in (1, 2, 3):
        _version(store, f"v{number}", "art", tmp_path / "counts.csv", at=number)
    _bind(store, tmp_path, ["counts.csv"], ["v3"])
    assert _edges(store) == [("v2", "v3", "cell-1", "s1")]


def test_the_cost_does_not_grow_with_the_files_read(store, tmp_path) -> None:
    for number in range(40):
        _artifact(store, f"art{number}", f"d{number}.csv")
        _version(store, f"v{number}", f"art{number}", tmp_path / f"d{number}.csv")
    store._conn.commit()

    def statements(reads):
        seen = []
        store._conn.set_trace_callback(seen.append)
        try:
            _bind(store, tmp_path, reads, ["v38", "v39"])
        finally:
            store._conn.set_trace_callback(None)
        return (
            sum(line.startswith("SELECT") for line in seen),
            sum(line.startswith("COMMIT") for line in seen),
        )

    unknown = [f"cache/{number}.bin" for number in range(30)]
    known = [f"d{number}.csv" for number in range(30)]
    assert statements(known[:1] + unknown[:1]) == statements(known + unknown)
    assert statements(known)[1] == 1


def test_a_failed_write_leaves_no_edges(store) -> None:
    with pytest.raises(Exception):
        store.add_lineage_edges([("in", "out"), (None, "out")])
    store.add_lineage_edges([])
    assert not store._conn.in_transaction
    assert _edges(store) == []


def test_many_paths_answer_as_one_path_does(store, tmp_path) -> None:
    """The single-path lookup is the reference: aliases, snapshots, scopes."""

    rng = random.Random(6)
    folder = tmp_path / "ws"
    folder.mkdir()
    (tmp_path / "alias").symlink_to(folder, target_is_directory=True)
    names = [f"f{number}.csv" for number in range(8)]
    for name in names:
        (folder / name).write_text("x")
    os.symlink(folder / names[0], folder / "link.csv")
    places = [folder / name for name in [*names, "link.csv", "gone.csv"]]
    places += [tmp_path / "alias" / name for name in names]
    snapshots = [tmp_path / "blobs" / f"b{number}" for number in range(6)]
    for number in range(60):
        session = rng.choice(["s1", "s1", "s2", None])
        project = rng.choice(["default", "default", "other"])
        _artifact(store, f"art{number}", "x", session=session, project=project)
        _version(
            store,
            f"v{number}",
            f"art{number}",
            rng.choice(places),
            snapshot=rng.choice([None, None, *snapshots, *places]),
            at=rng.randrange(5),
        )
    asked = [str(path) for path in [*places, *snapshots, tmp_path / "never.csv"]]
    answered = 0
    for session in ("s1", "s2", None):
        for project in ("default", "other"):
            scope = {"root_frame_id": session, "project_id": project}
            one = {path: store.version_for_path(path, **scope) for path in asked}
            expected = {path: value for path, value in one.items() if value}
            assert store.versions_for_paths(asked, **scope) == expected
            answered += len(expected)
    assert answered > 40
    assert store.versions_for_paths([], root_frame_id="s1", project_id="default") == {}
