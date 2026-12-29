"""One warm sandbox: one submit at a time, replaced once it is gone.

Two submits at the same moment both saw no sandbox and made one each, and an
expired sandbox was offered to every later job. These tests use the real
manager, helper process and wrapper script; only the provider is a stand-in,
whose "sandbox" is a local directory.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s.compute.manager import ComputeError, ComputeManager
from openai4s.store import Store

PROVIDER = """
import os, pathlib, re, shutil, subprocess, time, uuid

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
        if spec.get("hang"):
            tool = subprocess.Popen(["sleep", "30"])
            (ROOT.parent / "tool.pid").write_text(str(tool.pid))
        time.sleep(spec.get("slow", 0))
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
"""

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
    return "".join(
        Path(p).read_text() for p in result["output_files"] if p.endswith(".txt")
    )


def _made(tmp_path):
    folder = tmp_path / "skills" / "remote-compute-local" / "sandboxes"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def test_two_submits_at_once_do_not_share_or_double_the_sandbox(compute, tmp_path):
    outcome = {}

    def submit(name):
        try:
            outcome[name] = _submit(
                compute,
                f"echo {name} > out/answer.txt",
                provider_params={"local": {"slow": 1.0}},
            )
        except ComputeError as error:
            outcome[name] = error

    threads = [threading.Thread(target=submit, args=(n,)) for n in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    refused = [o for o in outcome.values() if isinstance(o, ComputeError)]
    assert [(e.error_kind, e.indeterminate) for e in refused] == [
        ("sandbox_busy", False)
    ]
    assert len(_made(tmp_path)) == 1
    name, job = next((n, o) for n, o in outcome.items() if isinstance(o, str))
    assert _text(_result(compute, job)) == f"{name}\n"
    # The slot is free again.
    assert _text(_result(compute, _submit(compute, "echo x > out/a.txt"))) == "x\n"


def test_an_expired_sandbox_is_replaced(compute, tmp_path):
    params = {"local": {"timeout": 3600}}
    first = _submit(compute, "echo a > out/a.txt", provider_params=params)
    _result(compute, first)
    compute._sandbox_deadlines["local"] = time.time() - 1
    second = _submit(compute, "echo b > out/b.txt", provider_params=params)
    assert _text(_result(compute, second)) == "b\n"
    assert len(_made(tmp_path)) == 2


def test_a_sandbox_removed_at_the_provider_fails_one_submit_only(compute, tmp_path):
    _result(compute, _submit(compute, "echo a > out/a.txt"))
    root = tmp_path / "skills" / "remote-compute-local" / "sandboxes"
    shutil.rmtree(root / _made(tmp_path)[0])
    with pytest.raises(ComputeError):
        _submit(compute, "echo b > out/b.txt")
    third = _submit(compute, "echo c > out/c.txt")
    assert _text(_result(compute, third)) == "c\n"


def test_a_helper_past_its_deadline_takes_its_tools_with_it(compute, tmp_path):
    compute._HELPER_TIMEOUT_S = 3
    with pytest.raises(ComputeError) as error:
        _submit(compute, "true", provider_params={"local": {"slow": 30, "hang": True}})
    assert error.value.indeterminate is True
    pid = int((tmp_path / "skills" / "remote-compute-local" / "tool.pid").read_text())
    for _ in range(50):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except OSError:
            if os.path.isdir("/proc/self"):
                return
            pytest.skip("needs /proc")
        if state == "Z":
            return
        time.sleep(0.1)
    raise AssertionError("the provider's command-line tool is still running")
