"""A revert works when a name was a file then and is a folder now, or back."""

from __future__ import annotations

import shutil

import pytest

from openai4s.storage.snapshots import WorkspaceCAS


@pytest.fixture
def cas(tmp_path):
    return WorkspaceCAS(tmp_path / "cas")


def _capture(cas, workspace, files):
    shutil.rmtree(workspace, ignore_errors=True)
    for name, data in files.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return cas.capture(workspace)["tree_id"]


def _files(workspace):
    return {
        str(path.relative_to(workspace)): path.read_bytes()
        for path in workspace.rglob("*")
        if path.is_file()
    }


FILE = {"a.txt": b"1", "output": b"one file", "z.txt": b"1"}
FOLDER = {"a.txt": b"2", "output/deep/r.csv": b"2", "output/s.csv": b"2"}


@pytest.mark.parametrize("then, now", [(FILE, FOLDER), (FOLDER, FILE)])
def test_a_name_changes_between_file_and_folder(cas, tmp_path, then, now):
    workspace = tmp_path / "ws"
    target = _capture(cas, workspace, then)
    current = _capture(cas, workspace, now)
    assert cas.restore(target, workspace, baseline_tree_id=current)["applied"]
    assert _files(workspace) == then


def test_a_folder_with_other_files_is_not_removed(cas, tmp_path):
    workspace = tmp_path / "ws"
    target = _capture(cas, workspace, FILE)
    current = _capture(cas, workspace, FOLDER)
    # Snapshots leave secrets out, so nothing else has a copy of this one.
    (workspace / "output" / "server.pem").write_bytes(b"key")
    with pytest.raises(OSError):
        cas.restore(target, workspace, baseline_tree_id=current)
    assert (workspace / "output" / "server.pem").read_bytes() == b"key"


def test_folders_the_revert_empties_stay(cas, tmp_path):
    workspace = tmp_path / "ws"
    target = _capture(cas, workspace, {"a.txt": b"1"})
    current = _capture(cas, workspace, {"a.txt": b"1", "out/r.csv": b"1"})
    cas.restore(target, workspace, baseline_tree_id=current)
    # An earlier cell may have made it, and later cells write into it.
    assert (workspace / "out").is_dir()
    assert _files(workspace) == {"a.txt": b"1"}
