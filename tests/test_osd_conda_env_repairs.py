"""Isolated environments: shared package caches, and no half-built prefixes."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from openscidesk import conda_isolation

#: Behaves like `micromamba create|install -p PREFIX ...` as far as this module
#: sees: writes conda-meta first, then Python. FAKE_* files change the outcome.
FAKE = """#!/bin/sh
here=$(dirname "$0")
echo "$1 $CONDA_PKGS_DIRS" >> "$here/calls"
prefix=$4
mkdir -p "$prefix/conda-meta" "$prefix/bin"
[ -e "$here/hang" ] && exec sleep 30
[ -e "$here/fail" ] && exit 1
printf '#!/bin/sh\\nexit 0\\n' > "$prefix/bin/python"
chmod +x "$prefix/bin/python"
"""


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / "miniforge3" / "pkgs").mkdir(parents=True)
    tool = tmp_path / "tool"
    tool.mkdir()
    exe = tool / "micromamba"
    exe.write_text(FAKE)
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPENAI4S_MAMBA_EXE", str(exe))
    return tool


def _install(tmp_path: Path, **kwargs):
    return conda_isolation.install_isolated(
        ["scanpy"], name="cells", data_dir=tmp_path / "data", **kwargs
    )


def test_every_package_cache_is_passed_as_its_own_directory(fake, tmp_path):
    assert _install(tmp_path)["ok"]
    caches = (fake / "calls").read_text().split(maxsplit=1)[1].strip().split(",")
    assert caches == [
        str(tmp_path / "data" / "conda" / "pkgs"),
        str(tmp_path / "home" / "miniforge3" / "pkgs"),
    ]


@pytest.mark.parametrize("use_pip", [False, True])
@pytest.mark.parametrize("how", ["hang", "fail"])
def test_an_environment_that_was_not_finished_is_built_again(fake, tmp_path, how, use_pip):
    prefix = tmp_path / "data" / "conda" / "envs" / "cells"
    (fake / how).touch()
    assert not _install(tmp_path, use_pip=use_pip, timeout=1)["ok"]
    assert not prefix.exists()

    (fake / how).unlink()
    result = _install(tmp_path, use_pip=use_pip, timeout=20)
    assert result["ok"] and result["created"], result
    assert os.access(prefix / "bin" / "python", os.X_OK)


def test_a_finished_environment_survives_a_failed_install(fake, tmp_path):
    assert _install(tmp_path)["ok"]
    prefix = tmp_path / "data" / "conda" / "envs" / "cells"
    (fake / "hang").touch()
    assert not _install(tmp_path, timeout=1)["ok"]
    assert (prefix / "bin" / "python").exists()
