"""A ToolUniverse install step that hangs silently must still end."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections import deque

import pytest

from openscidesk.mcp_registry.presets import _run_logged

pytestmark = pytest.mark.skipif(os.name != "posix", reason="uses a POSIX process tree")


def _run(code, *, timeout):
    """Run in a thread, so that a version without a limit fails instead of hanging."""
    outcome: dict = {"lines": deque()}

    def target():
        try:
            outcome["code"] = _run_logged(
                [sys.executable, "-c", code],
                env=os.environ,
                log_lines=outcome["lines"],
                timeout=timeout,
            )
        except BaseException as error:  # noqa: BLE001
            outcome["error"] = error

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(8)
    outcome["returned"] = not worker.is_alive()
    return outcome


def test_a_step_that_prints_nothing_is_stopped():
    outcome = _run("import time; time.sleep(12)", timeout=0.5)
    assert outcome["returned"]
    assert isinstance(outcome["error"], TimeoutError)


def test_the_processes_it_started_are_stopped_too(tmp_path):
    pid_file = tmp_path / "pid"
    child = f"import os,time; open({str(pid_file)!r},'w').write(str(os.getpid())); time.sleep(12)"
    outcome = _run(
        f"import subprocess,sys; subprocess.run([sys.executable,'-c',{child!r}])",
        timeout=1.0,
    )
    assert outcome["returned"]
    assert isinstance(outcome["error"], TimeoutError)
    pid = pid_file.read_text()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True
        ).stdout.strip()
        if not state or state.startswith("Z"):
            return
        time.sleep(0.05)
    pytest.fail(f"child {pid} still runs: {state}")


def test_output_and_exit_code_are_kept():
    outcome = _run("print('one'); print(); print('two'); raise SystemExit(3)", timeout=8)
    assert outcome["code"] == 3
    assert list(outcome["lines"]) == ["one", "two"]
