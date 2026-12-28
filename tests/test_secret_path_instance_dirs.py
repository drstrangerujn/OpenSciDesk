"""Classifying a workspace file must not resolve the app's state roots.

The instance directories (`backups`, `updates`, ...) are only looked up for a
path that names one of them. These tests pin that nothing else about the
denylist moved, and that an ordinary workspace never pays for the lookup.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openai4s.host import files
from openai4s.host.files import (
    WorkspaceFileService,
    _SecretAliasSnapshot,
    is_credential_path,
    is_secret_path,
)

NAMES = (
    "chatgpt-plan",
    "backups",
    "updates",
    "private-domain-packs",
    "user-skills",
    "imported_skills",
)


@pytest.fixture
def state(tmp_path, monkeypatch):
    home = tmp_path / "Home Dir"
    data = tmp_path / "Data"
    real = tmp_path / "real"
    home.mkdir()
    real.mkdir()
    data.symlink_to(real)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(data))
    return home, data, real


def _full_scan(path: str) -> bool:
    """The rule as it reads without the shortcut."""
    segments = files._path_segments(path)
    return any(
        segments[start : start + len(sequence)] == sequence
        for sequence in files._secret_directory_sequences()
        for start in range(len(segments) - len(sequence) + 1)
    )


def test_the_listed_names_are_every_instance_sequence_ending(state):
    instance = [
        sequence
        for sequence in files._secret_directory_sequences()
        if sequence not in files._SECRET_DIR_SEQUENCES
    ]
    assert {sequence[-1] for sequence in instance} == set(NAMES)
    assert files._INSTANCE_SECRET_DIR_NAMES == set(NAMES)
    assert len(instance) == 3 * 2 * len(NAMES)


@pytest.mark.parametrize("name", NAMES)
def test_instance_directories_stay_secret_under_every_root_spelling(state, name):
    home, data, real = state
    for root in (home / ".openai4s", home / ".openscidesk", data, real):
        for path in (root / name, root / name / "a" / "b.json"):
            assert is_secret_path(str(path)), path
            assert is_credential_path(str(path)), path
            assert is_secret_path(str(path).upper()), path
            assert is_secret_path(str(path).replace("/", "\\")), path
            expected = len((root / name).parts)
            assert _SecretAliasSnapshot._secret_root_length(path.parts[1:]) == expected - 1
        assert not is_secret_path(str(root / "other" / "b.json"))


def test_the_same_names_elsewhere_stay_ordinary(state):
    home, _data, _real = state
    for name in NAMES:
        for path in (name, f"{name}/x.csv", f"src/{name}/x.csv", str(home / name / "x")):
            assert not is_secret_path(path), path
            assert _SecretAliasSnapshot._secret_root_length(Path(path).parts) is None


def test_a_state_root_that_moves_is_seen_at_once(state, monkeypatch):
    _home, data, real = state
    moved = real.parent / "moved"
    moved.mkdir()
    target = str(moved / "backups" / "x")
    assert not is_secret_path(target)
    data.unlink()
    data.symlink_to(moved)
    assert is_secret_path(target)
    assert not is_secret_path(str(real / "backups" / "x"))
    monkeypatch.setenv("OPENAI4S_DATA_DIR", str(real))
    assert is_secret_path(str(real / "backups" / "x"))


def test_shortcut_agrees_with_the_full_scan(state):
    home, data, real = state
    roots = ["", "/", str(home), str(home / ".openai4s"), str(data), str(real)]
    middles = ["", "src", ".config", "backups", "Updates", "a/user-skills"]
    tails = ["x.csv", "gcloud", "gh/hosts.yml", "backups", "IMPORTED_SKILLS/y"]
    seen = {True: 0, False: 0}
    for root in roots:
        for middle in middles:
            for tail in tails:
                path = "/".join(part for part in (root, middle, tail) if part)
                expected = _full_scan(path)
                assert files._has_secret_directory(files._path_segments(path)) == expected, path
                seen[expected] += 1
    assert min(seen.values()) > 20


def test_ordinary_file_tools_never_resolve_the_state_roots(state, tmp_path, monkeypatch):
    root = tmp_path / "work"
    for index in range(30):
        folder = root / f"d{index // 10}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"f{index}.csv").write_text(f"gene {index}\n")
    calls = []
    original = files._secret_directory_sequences
    monkeypatch.setattr(
        files, "_secret_directory_sequences", lambda: calls.append(1) or original()
    )
    service = WorkspaceFileService(
        data_dir=tmp_path, frame_id=lambda: None, workspace=lambda: root
    )
    assert service.glob({"pattern": "**/*.csv"})["total_count"] == 30
    assert service.grep({"pattern": "gene 7$"})["count"] == 1
    assert service.list_dir({"path": "d0"})["total_count"] == 10
    assert "gene 3" in service.read_file({"path": "d0/f3.csv"})["content"]
    assert not service.write_file({"path": "d0/new.txt", "content": "x"}).get("error")
    assert calls == []


def test_credential_directories_and_aliases_stay_blocked_by_the_tools(state, tmp_path):
    root = tmp_path / "work"
    (root / "vault").mkdir(parents=True)
    (root / "vault" / "key").write_text("k")
    (root / "nested").mkdir()
    (root / "nested" / ".ssh").symlink_to(root / "vault")
    (root / ".config" / "gh").mkdir(parents=True)
    (root / ".config" / "gh" / "state").write_text("s")
    (root / "ok.txt").write_text("fine")
    (root / "backups").mkdir()
    (root / "backups" / "mine.txt").write_text("fine")
    service = WorkspaceFileService(
        data_dir=tmp_path, frame_id=lambda: None, workspace=lambda: root
    )
    found = service.glob({"pattern": "**/*"})["matches"]
    assert sorted(found) == [os.path.join("backups", "mine.txt"), "ok.txt"]
    for path in ("vault/key", ".config/gh/state"):
        try:
            assert service.read_file({"path": path}).get("error")
        except ValueError:
            pass
    assert service.read_file({"path": "backups/mine.txt"})["content"]
