"""The hot overlay's install subprocess gets an allowlisted environment.

Both entrypoints used to build their child env differently: `install_isolated`
from the project allowlist, `install_hot_overlay` from a full `os.environ`
copy. A daemon-owned provider key therefore crossed into a workspace-local
pip/R process. These tests assert the child sees the allowlist only, and that
an R install which leaves no library is not reported as a success.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from openscidesk import conda_isolation


def _capture_env(monkeypatch, tmp_path):
    """Replace `subprocess.run` with a recorder that writes a package tree."""
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs.get("env")
        # Emulate a successful install leaving one library dir.
        if "pip" not in cmd:
            target = None
            for index, part in enumerate(cmd):
                if part.startswith("install.packages"):
                    target = cmd
            staging = next(
                (Path(p) for p in str(cmd).split("'") if ".staging." in p), None
            )
            if staging is not None:
                lib = staging / "demo"
                lib.mkdir(parents=True, exist_ok=True)
                (lib / "DESCRIPTION").write_text("Package: demo\n", encoding="utf-8")

        class _Proc:
            returncode = 0
            stdout = "ok"
            stderr = ""

        return _Proc()

    monkeypatch.setattr(conda_isolation.subprocess, "run", fake_run)
    return seen


def test_hot_overlay_python_child_env_excludes_daemon_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_TEST_SECRET_TOKEN", "sk-should-not-leak")
    monkeypatch.setenv("TOTALLY_UNRELATED_VAR", "nope")
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = _capture_env(monkeypatch, tmp_path)

    result = conda_isolation.install_hot_overlay(
        tmp_path / "ws",
        ["demo-pkg"],
        language="python",
        python_exe=sys.executable,
        data_dir=tmp_path / "data",
        timeout=30,
    )

    assert result["ok"] is True, result
    env = seen["env"]
    assert "OPENAI4S_TEST_SECRET_TOKEN" not in env
    assert "TOTALLY_UNRELATED_VAR" not in env
    # The allowlist's own keys still reach the child.
    assert env.get("HOME") == str(tmp_path)
    assert env.get("MAMBA_ROOT_PREFIX")


def test_hot_overlay_r_install_verifies_library_written(tmp_path, monkeypatch):
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs.get("env")

        class _Proc:
            returncode = 0
            stdout = "installing"
            stderr = ""

        return _Proc()

    monkeypatch.setattr(conda_isolation.subprocess, "run", fake_run)
    result = conda_isolation.install_hot_overlay(
        tmp_path / "ws",
        ["demopkg"],
        language="r",
        r_exe="/bin/echo",
        data_dir=tmp_path / "data",
        timeout=30,
    )
    assert result["ok"] is False
    assert result["installed"] == []
    assert "no package library was written" in result["failed"][0]["error"]


def test_hot_overlay_r_partial_install_is_reported(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        staging = Path(str(cmd[2]).split("lib=")[1].split(",")[0].strip("'"))
        lib = staging / "demopkg"
        lib.mkdir(parents=True, exist_ok=True)
        (lib / "DESCRIPTION").write_text("Package: demopkg\n", encoding="utf-8")

        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr(conda_isolation.subprocess, "run", fake_run)
    result = conda_isolation.install_hot_overlay(
        tmp_path / "ws",
        ["demopkg", "missingpkg"],
        language="r",
        r_exe="/bin/echo",
        data_dir=tmp_path / "data",
        timeout=30,
    )
    assert result["ok"] is False
    assert result["installed"] == ["demopkg"]
    assert [row["name"] for row in result["failed"]] == ["missingpkg"]
    assert (tmp_path / "ws" / ".osd_rlibs" / "demopkg" / "DESCRIPTION").is_file()
