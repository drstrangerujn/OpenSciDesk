"""The per-Cell workspace sweep sees every result and enters nothing it ignores."""

import os
from pathlib import Path

import pytest

from openai4s.artifact_paths import ignored_artifact_path
from openai4s.server.artifacts import ArtifactManager

SNAPSHOTS = object.__new__(ArtifactManager)


def _reference(workspace):
    """The definition: every entry pathlib finds, then the two exclusions."""
    repo_roots = {git_dir.parent for git_dir in workspace.rglob(".git")}
    found = {}
    for path in workspace.rglob("*"):
        if ignored_artifact_path(path.relative_to(workspace)):
            continue
        if any(root in path.parents for root in repo_roots):
            continue
        fingerprint = SNAPSHOTS._live_fingerprint(path)
        if fingerprint is not None:
            found[str(path)] = fingerprint
    return found


def _write(workspace, *names):
    for name in names:
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "workspace"
    _write(
        root,
        "result.csv",
        "figures/plot.png",
        "figures/deep/er/数据 1.txt",
        "module.pyc/kept.txt",
        "stale.pyc",
        ".hidden.txt",
        ".osd_pylibs/numpy/core.py",
        "env/venv/lib/x.py",
        "web/node_modules/pkg/index.js",
        "lib/site-packages/a.py",
        "pkg.egg-info/PKG-INFO",
        "pkg-1.dist-info/METADATA",
        "code/__pycache__/m.txt",
        "clone/.git/HEAD",
        "clone/src/main.c",
        "worktree/.git",
        "worktree/notes.txt",
        "venvs/kept.txt",
    )
    (root / "outside").symlink_to(tmp_path)
    (root / "linked.csv").symlink_to(root / "result.csv")
    (root / "dangling").mkdir()
    (root / "dangling/.git").symlink_to("nowhere")
    _write(root, "dangling/file.txt")
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "pipe")
    return root


def test_the_sweep_records_what_the_definition_says(workspace):
    snapshot = SNAPSHOTS.snapshot(workspace)

    assert snapshot == _reference(workspace)
    names = {Path(name).relative_to(workspace).as_posix() for name in snapshot}
    # What a dangling `.git` link means depends on the Python version.
    assert names - {"dangling/file.txt"} == {
        "result.csv",
        "figures/plot.png",
        "figures/deep/er/数据 1.txt",
        "module.pyc/kept.txt",
        "venvs/kept.txt",
    }


def test_relative_and_unusable_workspaces(workspace, monkeypatch):
    monkeypatch.chdir(workspace)

    assert SNAPSHOTS.snapshot(Path(".")) == _reference(Path("."))
    assert "result.csv" in SNAPSHOTS.snapshot(Path("."))
    assert SNAPSHOTS.snapshot(workspace / "missing") == {}
    assert SNAPSHOTS.snapshot(workspace / "result.csv") == {}


def test_a_workspace_that_is_itself_a_checkout_records_nothing(workspace):
    _write(workspace, ".git/HEAD")

    assert SNAPSHOTS.snapshot(workspace) == _reference(workspace) == {}


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads everything"
)
def test_unreadable_entries_do_not_stop_the_sweep(workspace):
    locked = workspace / "figures"
    (workspace / "result.csv").chmod(0)
    locked.chmod(0)
    try:
        snapshot = SNAPSHOTS.snapshot(workspace)
        assert snapshot == _reference(workspace)
        assert str(workspace / "result.csv") in snapshot
        assert str(workspace / "module.pyc/kept.txt") in snapshot
    finally:
        locked.chmod(0o755)


def test_ignored_trees_are_not_entered(workspace, monkeypatch):
    entered = []
    scandir = os.scandir

    def record(path):
        entered.append(os.path.relpath(path, workspace))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", record)
    SNAPSHOTS.snapshot(workspace)

    assert set(entered) - {"dangling"} == {
        ".",
        "code",
        "env",
        "figures",
        "figures/deep",
        "figures/deep/er",
        "lib",
        "module.pyc",
        "venvs",
        "web",
    }


def test_a_directory_removed_during_the_sweep_is_skipped(workspace, monkeypatch):
    scandir = os.scandir

    def vanish(path):
        if os.path.basename(os.path.normpath(path)) == "figures":
            raise FileNotFoundError(path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", vanish)

    names = SNAPSHOTS.snapshot(workspace)

    assert str(workspace / "result.csv") in names
    assert not any("figures" in name for name in names)
