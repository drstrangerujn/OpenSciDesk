"""File tools keep working while a background job writes, and still hide secrets."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openai4s.host import files
from openai4s.host.files import WorkspaceFileService


@pytest.fixture()
def service(tmp_path):
    made = WorkspaceFileService(data_dir=tmp_path, frame_id=lambda: "f")
    (made.workspace() / "a.csv").write_text("x,y\n1,2\n")
    return made


def _during_listing(monkeypatch, action, times=1):
    """Run ``action`` while a directory of the workspace is being listed."""

    real, left = os.scandir, [times]

    class Listing:
        def __init__(self, path):
            self._path, self._inner = path, real(path)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *error):
            return self._inner.__exit__(*error)

        def __iter__(self):
            yield from self._inner
            if left[0]:
                left[0] -= 1
                action(Path(self._path), left[0])

    monkeypatch.setattr(files.os, "scandir", Listing)


def test_a_read_survives_a_file_written_meanwhile(service, monkeypatch) -> None:
    _during_listing(
        monkeypatch, lambda path, n: (path / f"out_{n}.tmp").write_text("1"), times=3
    )
    assert "1,2" in str(service.read_file({"path": "a.csv"}))


def test_a_read_survives_a_folder_removed_meanwhile(service, monkeypatch) -> None:
    doomed = service.workspace() / "parts"
    doomed.mkdir()
    real = files._SecretAliasSnapshot._entry_is_dir

    def remove(self, entry, *, follow):
        answer = real(self, entry, follow=follow)
        if entry.name == "parts" and doomed.exists():
            doomed.rmdir()
        return answer

    monkeypatch.setattr(files._SecretAliasSnapshot, "_entry_is_dir", remove)
    assert "1,2" in str(service.read_file({"path": "a.csv"}))
    assert not doomed.exists()


def test_a_secret_alias_created_meanwhile_is_still_found(service, monkeypatch) -> None:
    vault = service.workspace() / "vault"
    vault.mkdir()
    (vault / "notes.txt").write_text("private")

    def link(path, _n):
        if path == service.workspace():
            (path / ".ssh").symlink_to(vault, target_is_directory=True)

    _during_listing(monkeypatch, link)
    with pytest.raises(ValueError):
        service.read_file({"path": "vault/notes.txt"})


def test_a_folder_that_never_settles_is_refused(service, monkeypatch) -> None:
    _during_listing(
        monkeypatch, lambda path, n: (path / f"n{n}").write_text(""), times=10_000
    )
    with pytest.raises(ValueError):
        service.read_file({"path": "a.csv"})


@pytest.mark.parametrize(
    "alias",
    [
        "deep/.ssh/id",
        "deep/.AWS/config",
        "deep/.config/gh/x",
        "deep/.config/gcloud/a/b",
        "deep/prod.env",
        "deep/.env.local",
        "deep/Server.PEM",
        "deep/id_rsa",
    ],
)
def test_a_hard_link_to_a_secret_is_refused(service, alias) -> None:
    root = service.workspace()
    secret = root / alias
    secret.parent.mkdir(parents=True)
    secret.write_text("private")
    os.link(secret, root / "innocent.txt")
    with pytest.raises(ValueError):
        service.read_file({"path": "innocent.txt"})


@pytest.mark.parametrize("name", ["gh/x", "gcloud/x", ".config/x", "env.txt", "a.keys"])
def test_an_ordinary_name_stays_readable(service, name) -> None:
    path = service.workspace() / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("plain")
    assert "plain" in str(service.read_file({"path": name}))
