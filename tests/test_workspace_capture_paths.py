"""A workspace capture builds no path objects for files that need none, and keeps
the manifest it always made."""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

import pytest

from openai4s.storage import snapshots
from openai4s.storage.snapshots import WorkspaceCAS

NAMES = (
    "a", "b.txt", ".env", ".env.local", ".ENV", "env", ".environment", "x.key",
    "X.KEY", ".key", "..key", "a..pem", "k.\u212aey", "x.pem.txt", "y.pfx", "z.P12",
    "credentials", "Credentials.JSON", "credentials.txt", "service-account.json",
    "service_account.json", "service.txt", "é", "e\u0301", "中文.csv", "sp ace",
    "nl\nx", "dot.", "...", "x.key.", "İ.key", "🧬.pem", "a:b", "~",
)  # fmt: skip


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    return root


@pytest.fixture
def cas(tmp_path):
    return WorkspaceCAS(tmp_path / "cas")


def test_the_quick_name_check_never_hides_a_secret():
    for name in NAMES:
        for relative in (name, f"dir/{name}", f"x.key/{name}"):
            if snapshots._is_secret(relative):
                assert snapshots._may_be_secret(name), name


@pytest.mark.parametrize(
    "value",
    [
        "a", "a/b", "a//b", "a/", "/a", "./a", "a/./b", "a/../b", "..", ".", "...",
        "a\\b", "a\\..\\b", "\\a", " ", "a/ /b", "é/中", "a/.b", "~/x", "a:b",
    ],
)  # fmt: skip
def test_safe_relative_returns_what_the_path_class_does(value):
    path = PurePosixPath(value.replace("\\", "/"))
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        with pytest.raises(ValueError):
            snapshots._safe_relative(value)
    else:
        assert snapshots._safe_relative(value) == path.as_posix()


def test_manifest_lists_the_same_files_and_reasons(workspace, cas, tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "f").write_text("not mine")
    for folder in ("", "deep/er", ".osd_pylibs/pkg"):
        (workspace / folder).mkdir(parents=True, exist_ok=True)
        for name in NAMES:
            (workspace / folder / name).write_text(folder + name)
    for name in (".git", "node_modules", "skip", "deep/skipped"):
        (workspace / name).mkdir()
        (workspace / name / "f").write_text("x")
    (workspace / "link").symlink_to(tmp_path / "outside")
    (workspace / "file-link").symlink_to(tmp_path / "outside" / "f")
    (workspace / "big").write_bytes(b"x" * 5000)
    cas.max_file_bytes = 4000

    tree = cas.capture(workspace, exclude=["skip", "deep/skipped", "deep/er/a"])

    skipped = {(item["path"], item["reason"]) for item in tree["skipped"]}
    entries = {item["path"]: item for item in tree["entries"]}
    for path in workspace.rglob("*"):
        relative = path.relative_to(workspace).as_posix()
        top = relative.split("/")[0]
        if path.is_symlink() and path.is_dir():
            assert (relative, "excluded") in skipped
        elif path.is_symlink():
            assert (relative, "not_regular_file") in skipped
        elif top in {".git", "node_modules", "skip"} or "skipped" in relative:
            assert relative not in entries
            assert not path.is_dir() or (relative, "excluded") in skipped
        elif path.is_dir():
            assert relative not in entries
        elif relative == "big":
            assert (relative, "too_large") in skipped
        elif relative == "deep/er/a" or snapshots._is_secret(relative):
            assert (relative, "secret_or_excluded") in skipped
            assert relative not in entries
        else:
            assert cas.get_blob(entries.pop(relative)["blob"]) == path.read_bytes()
    assert not entries
    assert cas.get_tree(tree["tree_id"]) == tree


def test_a_file_that_cannot_be_read_is_reported_with_its_path(
    workspace, cas, monkeypatch
):
    (workspace / "gone").write_text("x")
    (workspace / "locked").write_text("x")
    lstat, read = os.lstat, snapshots._read_regular_no_follow

    def missing(path, *args, **kwargs):
        if str(path).endswith("gone"):
            raise FileNotFoundError(2, "No such file", str(path))
        return lstat(path, *args, **kwargs)

    def refused(path, expected):
        assert isinstance(path, Path)
        if path.name == "locked":
            raise PermissionError(13, "Permission denied", str(path))
        return read(path, expected)

    monkeypatch.setattr(snapshots.os, "lstat", missing)
    monkeypatch.setattr(snapshots, "_read_regular_no_follow", refused)

    tree = cas.capture(workspace)

    assert tree["entries"] == []
    assert [item["reason"] for item in tree["skipped"]] == [
        f"stat: [Errno 2] No such file: '{workspace}/gone'",
        f"read: [Errno 13] Permission denied: '{workspace}/locked'",
    ]


def test_a_blob_that_was_removed_is_stored_again(workspace, cas):
    (workspace / "a").write_text("content")
    [entry] = cas.capture(workspace)["entries"]
    cas._blob_path(entry["blob"]).unlink()

    cas.capture(workspace)

    assert cas.get_blob(entry["blob"]) == b"content"


def test_a_tree_given_from_outside_must_have_its_blobs(cas):
    entry = {"path": "a", "blob": "0" * 64, "size": 1, "mode": 0o600}
    with pytest.raises(ValueError, match="does not exist"):
        cas.put_tree([entry])
    for blob in ("0" * 63, "g" * 64, "A" * 64, "0" * 64 + "\n"):
        with pytest.raises(ValueError, match="invalid blob id"):
            cas.put_tree([{**entry, "blob": blob}])
