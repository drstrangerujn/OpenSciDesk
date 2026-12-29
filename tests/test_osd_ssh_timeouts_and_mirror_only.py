"""Connecting and working have separate limits; a mirror is the only channel source."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.compute import mirror_presets, ssh_bootstrap

LOGIN = "one-time-" + "word"


def _recorder(seen: dict):
    def run(cmd, **kwargs):
        seen.update(cmd=list(cmd), timeout=kwargs["timeout"])
        return SimpleNamespace(returncode=255, stdout="", stderr="closed")

    return run


def _deploy(tmp_path: Path, seen: dict, **kwargs):
    return ssh_bootstrap.deploy_ssh_key_with_onetime_password(
        alias="lab", hostname="gpu.example.org", user="r", password=LOGIN,
        ssh_dir=tmp_path / ".ssh", runner=_recorder(seen), **kwargs,
    )


@pytest.fixture
def ssh_key(tmp_path):
    folder = tmp_path / ".ssh"
    folder.mkdir(mode=0o700)
    (folder / "id_ed25519").write_text("not a real key\n")
    (folder / "id_ed25519.pub").write_text("ssh-ed25519 AAAATEST user@host\n")


@pytest.fixture
def ssh_found(monkeypatch):
    monkeypatch.setattr(ssh_bootstrap.shutil, "which", lambda _name: "/usr/bin/ssh")


@pytest.mark.parametrize(
    ("kwargs", "connect", "total"),
    [
        ({}, 20, 35),
        ({"timeout": 5}, 5, 20),
        ({"timeout": 5, "total_timeout": 90}, 5, 90),
        ({"timeout": 30, "total_timeout": 10}, 30, 30),  # never below the connection's
    ],
)
def test_key_deployment_limits(tmp_path, ssh_key, kwargs, connect, total):
    seen: dict = {}
    _deploy(tmp_path, seen, **kwargs)
    assert f"ConnectTimeout={connect}" in seen["cmd"] and seen["timeout"] == total


def test_probe_limits(ssh_found):
    seen: dict = {}
    ssh_bootstrap.probe_remote_research_env("lab", runner=_recorder(seen))
    assert "ConnectTimeout=15" in seen["cmd"] and seen["timeout"] == 45


def test_defaults_answer_before_the_web_client_gives_up():
    """The page waits 60 s; deployment is followed by a login check of up to 20 s."""
    assert sum(ssh_bootstrap._timeouts(20, None, 15)) <= 60
    assert ssh_bootstrap._timeouts(15, None, 30)[1] < 60


@pytest.mark.parametrize("bad", ["soon", object()])
def test_invalid_limits_are_refused(tmp_path, ssh_found, bad):
    with pytest.raises(ValueError, match="positive number of seconds"):
        _deploy(tmp_path, {}, total_timeout=bad)
    with pytest.raises(ValueError, match="positive number of seconds"):
        ssh_bootstrap.probe_remote_research_env("lab", total_timeout=bad)


@pytest.mark.skipif(os.name != "posix", reason="uses a shell script as ssh")
def test_a_server_that_answers_but_works_slowly_is_not_a_timeout(tmp_path, monkeypatch):
    fake = tmp_path / "ssh"
    fake.write_text(f'#!/bin/sh\n"{sys.executable}" -c "import time; time.sleep(1.5)"\necho @@OSD_SECTION@@CPUS\necho 8\n')
    fake.chmod(0o755)
    monkeypatch.setattr(ssh_bootstrap.shutil, "which", lambda _name: str(fake))
    result = ssh_bootstrap.probe_remote_research_env("lab", timeout=1)
    assert result["ok"] is True and result["cpus"] == 8

    started = time.monotonic()
    late = ssh_bootstrap.probe_remote_research_env("lab", timeout=1, total_timeout=1)
    assert late["error_code"] == "timeout" and "after 1s" in late["error"]
    assert time.monotonic() - started < 1.5


@pytest.mark.parametrize("preset", sorted(mirror_presets.RESEARCH_ENV_PRESETS))
@pytest.mark.parametrize("mirror", ["tsinghua", "ustc"])
def test_a_mirror_plan_ignores_defaults_and_condarc(tmp_path, preset, mirror):
    argv = mirror_presets.build_preset_install_plan(
        preset, mirror=mirror, conda_exe="conda", data_dir=tmp_path
    )["steps"][0]["argv"]
    assert argv.count("--override-channels") == 1
    channels = [argv[i + 1] for i, item in enumerate(argv) if item == "-c"]
    assert channels == mirror_presets.MIRROR_PROFILES[mirror]["conda_channels"]


def test_official_plan_still_honours_the_users_condarc(tmp_path):
    argv = mirror_presets.build_preset_install_plan(
        "clinical_stats", mirror="official", conda_exe="conda", data_dir=tmp_path
    )["steps"][0]["argv"]
    assert "--override-channels" not in argv
