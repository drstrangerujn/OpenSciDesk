"""OpenSciDesk only ever downloads the ToolUniverse release it was checked with."""

from __future__ import annotations

import os
import re
import shutil
import time

import pytest

from openscidesk.mcp_registry import presets, tooluniverse_launcher

PINNED = re.compile(r"tooluniverse==\d+(?:\.\d+)+")


def test_the_uvx_fallback_names_a_version(tmp_path):
    uvx = tmp_path / "uvx"
    uvx.write_text("#!/bin/sh\n")
    uvx.chmod(0o755)
    argv, kind, _env, _cwd = tooluniverse_launcher.resolve_tooluniverse_command(
        tmp_path / "data", env={"PATH": str(tmp_path), "HOME": str(tmp_path)}
    )
    if kind != "uvx":
        pytest.skip("ToolUniverse is installed on this machine")
    assert PINNED.fullmatch(argv[argv.index("--from") + 1])


@pytest.mark.parametrize("with_uv", [True, False])
def test_the_managed_install_names_a_version(tmp_path, monkeypatch, with_uv):
    commands: list[list[str]] = []
    monkeypatch.setattr(presets, "_run_logged", lambda cmd, **_kw: commands.append(cmd) or 0)
    monkeypatch.setattr(presets, "_verify_installed_runtime", lambda *_args: None)
    monkeypatch.setattr(presets, "_check_platform_support", lambda **_kw: (True, ""))
    which = shutil.which
    monkeypatch.setattr(
        presets.shutil,
        "which",
        lambda name, **kw: ("/bin/uv" if with_uv else None) if name == "uv" else which(name, **kw),
    )
    presets.install_tooluniverse_runtime(tmp_path)
    deadline = time.monotonic() + 10
    while presets.get_install_status(tmp_path)["phase"] == "installing":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert presets.get_install_status(tmp_path)["phase"] == "ready"
    package = [cmd[-1] for cmd in commands if "install" in cmd and "--upgrade" not in cmd]
    assert len(package) == 1 and PINNED.fullmatch(package[0])


def test_the_launcher_tells_people_to_install_the_same_version(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(
        tooluniverse_launcher,
        "resolve_tooluniverse_command",
        lambda _dir: (None, "not_installed", {}, None),
    )
    assert tooluniverse_launcher.main(["--data-dir", os.fspath(tmp_path)]) == 2
    assert PINNED.search(capsys.readouterr().err)
