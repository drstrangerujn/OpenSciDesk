"""A job may not be submitted into a sandbox that is still running another one.

The submit step empties the sandbox's work directory. These tests use the real
manager, helper process and wrapper script; only the provider is a stand-in,
whose "sandbox" is a local directory.
"""

from __future__ import annotations

import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.compute.manager import ComputeError, ComputeManager
from openai4s.store import Store

PROVIDER = '''
import os, pathlib, re, shutil, subprocess, uuid

ROOT = pathlib.Path(__file__).resolve().parent / "sandboxes"


class Run:
    def __init__(self, proc):
        self._proc, self.stdout, self.stderr = proc, proc.stdout, proc.stderr

    def wait(self):
        return self._proc.wait()


class Local:
    secret_env_prefixes = ()
    token_scrub_regex = re.compile("(?!)")

    def __init__(self, repl=False): pass

    def import_and_patch(self): pass
    def apply_auth(self, creds): pass
    def install_unauth_hook(self, on_expired): pass

    def create_sandbox(self, spec, install_id, tags=None):
        sid = "sb-" + uuid.uuid4().hex[:8]
        (ROOT / sid).mkdir(parents=True)
        (ROOT / sid / "owner").write_text(install_id)
        return sid

    def read_owner(self, sid):
        try:
            return (ROOT / sid / "owner").read_text()
        except OSError:
            return None

    def exec(self, sid, argv, *, stdin=None, env=None, timeout=None):
        work = str(ROOT / sid / "work")
        argv = [re.sub(r"/work(?![A-Za-z0-9_])", work, part) for part in argv]
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if stdin is not None:
            for chunk in stdin:
                proc.stdin.write(chunk)
            proc.stdin.close()
        return Run(proc)

    def list_owned(self, install_id): return []

    def terminate(self, sid):
        shutil.rmtree(ROOT / sid, ignore_errors=True)


PROVIDER = Local
'''

pytestmark = pytest.mark.skipif(
    not (shutil.which("setsid") and shutil.which("timeout")),
    reason="the wrapper script needs setsid and timeout",
)


@pytest.fixture
def compute(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_COMPUTE_CONFINEMENT", "off")
    monkeypatch.setenv("OPENAI4S_INSTALL_ID", "install-under-test")
    # The helper accepts a staging directory under /tmp only.
    monkeypatch.setattr(tempfile, "tempdir", "/tmp")
    skill = tmp_path / "skills" / "remote-compute-local"
    skill.mkdir(parents=True)
    (skill / "provider.json").write_text('{"id": "local"}')
    (skill / "provider.py").write_text(PROVIDER)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg = SimpleNamespace(data_dir=tmp_path / "data", skills_dir=tmp_path / "skills")
    store = Store(tmp_path / "jobs.db")
    yield ComputeManager(cfg, store=store, workspace=workspace)
    store.close()


def _submit(compute, command, **extra):
    return compute.submit(
        {"provider": "byoc:local", "command": command, "outputs": ["*.txt"], **extra}
    )["job_id"]


def _result(compute, job_id):
    for _ in range(30):
        result = compute.result({"job_id": job_id})
        if result["status"] != "running":
            return result
        time.sleep(0.1)
    raise AssertionError("the job never finished")


def _text(result):
    return "".join(Path(p).read_text() for p in result["output_files"] if p.endswith(".txt"))


def test_a_running_job_keeps_its_own_work_and_result(compute):
    first = _submit(compute, "sleep 3; echo first > out/answer.txt")

    with pytest.raises(ComputeError) as refused:
        _submit(compute, "echo second > out/answer.txt")

    assert refused.value.error_kind == "sandbox_busy"
    assert refused.value.indeterminate is False
    assert first in str(refused.value)
    result = _result(compute, first)
    assert (result["status"], _text(result)) == ("succeeded", "first\n")


def test_a_refused_submit_leaves_no_job_and_no_used_up_key(compute):
    first = _submit(compute, "sleep 2; echo first > out/answer.txt")
    with pytest.raises(ComputeError):
        _submit(compute, "echo second > out/answer.txt", idempotency_key="second")
    assert compute.status({})["live"] == 1

    _result(compute, first)
    second = _submit(
        compute, "echo second > out/answer.txt", idempotency_key="second"
    )

    assert _text(_result(compute, second)) == "second\n"


def test_jobs_in_sequence_share_the_sandbox(compute):
    sandboxes = set()
    for text in ("one", "two", "three"):
        job = _submit(compute, f"echo {text} > out/answer.txt")
        sandboxes.add(compute._jobs[job]["sandbox_id"])
        assert _text(_result(compute, job)) == text + "\n"
    assert len(sandboxes) == 1


def test_a_submit_that_never_reached_the_sandbox_can_be_corrected(compute):
    with pytest.raises(ComputeError) as failed:
        _submit(compute, "true", inputs=[{"src": "missing.csv"}])
    assert failed.value.error_kind == "invalid_request"

    job = _submit(compute, "echo fixed > out/answer.txt")

    assert _text(_result(compute, job)) == "fixed\n"


def test_after_a_cancel_the_next_job_gets_a_new_sandbox(compute):
    first = _submit(compute, "sleep 60")
    old = compute._jobs[first]["sandbox_id"]
    assert compute.cancel({"job_id": first})["status"] == "cancelled"

    second = _submit(compute, "echo second > out/answer.txt")

    assert compute._jobs[second]["sandbox_id"] != old
    assert _text(_result(compute, second)) == "second\n"
