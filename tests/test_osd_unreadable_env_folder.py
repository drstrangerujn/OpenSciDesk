"""One environment folder this account may not open does not hide the others.

A shared Conda install usually holds a few private environments. Any of them
made environment discovery raise, so no session could start a kernel.
"""

from __future__ import annotations

import os
import sys

import pytest

from openai4s.kernel import environments

pytestmark = pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="needs enforced permissions"
)


def _env(root, name):
    folder = root / name / "bin"
    folder.mkdir(parents=True)
    (folder / "python").symlink_to(sys.executable)
    return root / name


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    first, second = tmp_path / "shared", tmp_path / "mine"
    _env(first, "genomics")
    _env(second, "stats")
    monkeypatch.setattr(environments, "_env_roots", lambda: [first, second])
    monkeypatch.setattr(environments, "_generation_environments", list)
    environments.invalidate_cache()
    yield first, second
    for folder in (first, *first.iterdir()) if os.access(first, os.R_OK) else (first,):
        folder.chmod(0o755)
    environments.invalidate_cache()


def _names():
    return {env.name for env in environments.discover_environments(force=True)}


def test_a_private_environment_is_skipped(roots):
    private = _env(roots[0], "private")
    private.chmod(0)
    assert _names() == {"base", "genomics", "stats"}
    assert environments.get_environment("stats") is not None


def test_an_unreadable_root_is_skipped(roots):
    roots[0].chmod(0)
    assert _names() == {"base", "stats"}


def test_a_missing_root_and_a_plain_file_are_skipped(roots, tmp_path, monkeypatch):
    (roots[1] / "notes.txt").write_text("x")
    monkeypatch.setattr(
        environments, "_env_roots", lambda: [tmp_path / "absent", *roots]
    )
    assert _names() == {"base", "genomics", "stats"}
