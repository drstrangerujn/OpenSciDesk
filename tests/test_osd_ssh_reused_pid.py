"""A finished SSH job whose process id now belongs to something else.

The scripts the manager sends are really run, by a stand-in ``ssh`` that hands
them to a local shell.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.compute import registry
from openai4s.compute.manager import ComputeManager
from openai4s.store import Store

pytestmark = pytest.mark.skipif(
    os.name == "nt" or not shutil.which("setsid"), reason="needs a POSIX shell"
)


@pytest.fixture
def compute(tmp_path, monkeypatch):
    remote_home = tmp_path / "remote"
    remote_home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ssh = bin_dir / "ssh"
    ssh.write_text(f'#!/bin/sh\nexport HOME="{remote_home}"\ncd "$HOME"\nexec sh -c "$2"\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(registry, "is_known_alias", lambda *_: True)
    (tmp_path / "skills").mkdir()
    cfg = SimpleNamespace(data_dir=tmp_path / "data", skills_dir=tmp_path / "skills")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = Store(tmp_path / "jobs.db")
    yield ComputeManager(cfg, store=store, workspace=workspace)
    store.close()


@pytest.fixture
def bystander():
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    yield process
    process.kill()
    process.wait()


def _submit(compute, command):
    return compute.submit({"provider": "ssh:cluster", "command": command})["job_id"]


def _finished(compute, tmp_path, command="echo done > answer.txt"):
    job_id = _submit(compute, command)
    marker = tmp_path / "remote" / ".openai4s-jobs" / job_id / ".rc"
    for _ in range(100):
        if marker.exists():
            return job_id
        time.sleep(0.05)
    raise AssertionError("the job never finished")


def _give_pid_to(compute, job_id, process):
    compute._jobs[job_id].update(pid=str(process.pid), pgid=str(process.pid))


def test_a_finished_job_is_not_reported_as_running(compute, tmp_path, bystander):
    job_id = _finished(compute, tmp_path)
    _give_pid_to(compute, job_id, bystander)

    result = compute.result({"job_id": job_id})

    assert result["status"] == "succeeded"
    assert any(Path(p).name == "answer.txt" for p in result["output_files"])


def test_cancelling_a_finished_job_spares_the_other_process(
    compute, tmp_path, bystander
):
    job_id = _finished(compute, tmp_path)
    _give_pid_to(compute, job_id, bystander)

    compute.cancel({"job_id": job_id})

    assert bystander.poll() is None


def test_a_running_job_is_reported_and_can_be_cancelled(compute):
    job_id = _submit(compute, "sleep 60")
    assert compute.result({"job_id": job_id})["status"] == "running"
    pid = int(compute._jobs[job_id]["pid"])

    assert compute.cancel({"job_id": job_id})["status"] == "cancelled"

    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


def test_cancelling_a_finished_job_still_stops_what_it_left_running(compute, tmp_path):
    job_id = _finished(compute, tmp_path, "sleep 60 &")
    pid = int(compute._jobs[job_id]["pid"])
    os.killpg(pid, 0)

    compute.cancel({"job_id": job_id})

    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


def test_a_job_that_vanished_without_an_exit_code_stays_unknown(compute, tmp_path):
    job_id = _finished(compute, tmp_path)
    (tmp_path / "remote" / ".openai4s-jobs" / job_id / ".rc").unlink()
    for _ in range(100):
        result = compute.result({"job_id": job_id})
        if result["status"] != "running":
            break
        time.sleep(0.05)
    assert result["status"] == "unknown"
