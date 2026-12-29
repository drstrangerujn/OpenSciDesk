"""Files a cell wrote before it crashed or timed out are kept as artifacts.

The next cell starts from a snapshot that already holds them, so a cell that
ran out of memory after saving nine of ten result files left no trace of the
nine in the session."""

from __future__ import annotations

import http.client
import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest


class _Gateway:
    """A real daemon on a loopback port, with its own empty data directory."""

    def __init__(self, tmp_path, monkeypatch, team=False):
        for key, value in {
            "OPENAI4S_DATA_DIR": str(tmp_path / "data"),
            "OPENAI4S_HOST": "127.0.0.1",
            "OPENAI4S_PORT": "0",
            "OPENAI4S_DEMO_SEED": "0",
            "OPENAI4S_ALLOW_NETWORK": "0",
            "OPENAI4S_SECRET_BACKEND": "file",
        }.items():
            monkeypatch.setenv(key, value)
        if team:
            monkeypatch.setenv("OPENAI4S_TEAM_MODE", "1")
        else:
            monkeypatch.delenv("OPENAI4S_TEAM_MODE", raising=False)
        from openai4s import config
        from openai4s.server import gateway, local_auth
        from openai4s.store import get_store

        monkeypatch.setattr(config, "_CONFIG", None)  # a per-process cache
        cfg = replace(config.get_config(), port=0, host="127.0.0.1")
        self.data_dir = Path(cfg.data_dir)
        self.httpd = gateway.build_app_server(cfg)
        self.port = self.httpd.server_port
        self.store = get_store(cfg.db_path)
        self.headers = {local_auth.TOKEN_HEADER: local_auth.load_or_mint(cfg.data_dir)}
        self.cookies: dict[str, str] = {}
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def raw(self, method, path, body=None, user=None):
        headers = {"Cookie": self.cookies[user]} if user else dict(self.headers)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            data = None if body is None else json.dumps(body).encode()
            conn.request(method, "/api/v1" + path, data, headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def call(self, method, path, body=None, user=None):
        status, _, payload = self.raw(method, path, body, user)
        return status, json.loads(payload)

    def session(self, user=None):
        """A project of its own with one session in it."""
        _, project = self.call("POST", "/projects", {"name": "P"}, user)
        _, frame = self.call(
            "POST", "/frames", {"project_id": project["project_id"]}, user
        )
        return project["project_id"], frame["id"]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    server = _Gateway(tmp_path, monkeypatch)
    yield server
    server.close()


@pytest.fixture()
def notebook(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI4S_NOTEBOOK_REPL", "1")
    monkeypatch.setenv("OPENAI4S_STAGE1_TRUSTED_DELIVERY", "0")
    server = _Gateway(tmp_path, monkeypatch)
    yield server
    server.close()


def _run(server, frame, code):
    status, answer = server.call(
        "POST", f"/frames/{frame}/kernel/execute", {"code": code, "wait": True}
    )
    assert status == 200, answer
    return answer


def _artifacts(server, frame):
    return {
        row["filename"]: row
        for row in server.store.list_artifacts({"root_frame_id": frame})
    }


CRASH = "open('done.csv', 'w').write('a\\n1\\n')\nimport os\nos._exit(3)\n"


def test_files_of_a_crashed_cell_are_kept(notebook):
    _, frame = notebook.session()
    _run(notebook, frame, CRASH)

    kept = _artifacts(notebook, frame)
    assert set(kept) == {"done.csv"}
    cell = notebook.store.list_cells(frame)[-1]
    assert cell["error"]
    version = notebook.store.version_meta(kept["done.csv"]["latest_version_id"])
    assert version["producing_cell_id"] == cell["producing_cell_id"]

    _run(notebook, frame, "open('later.csv', 'w').write('b\\n2\\n')")
    assert set(_artifacts(notebook, frame)) == {"done.csv", "later.csv"}


def test_a_cell_killed_by_the_time_limit_keeps_its_files(notebook, monkeypatch):
    from openai4s.server import gateway

    # The cell ignores the polite interrupt, so the kernel has to be killed.
    policy = gateway.WatchdogPolicy(timeout_s=2, poll_s=0.2, interrupt_grace_s=1)
    monkeypatch.setattr(
        gateway.WatchdogPolicy, "from_environment", classmethod(lambda c, **_: policy)
    )
    _, frame = notebook.session()
    _run(
        notebook,
        frame,
        "import signal, time\n"
        "open('part.csv', 'w').write('a\\n1\\n')\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "time.sleep(60)\n",
    )
    assert set(_artifacts(notebook, frame)) == {"part.csv"}


def test_a_cell_that_may_still_be_running_is_not_captured():
    from openai4s.execution.watchdog import KernelNotResetTimeout
    from openai4s.server.cell_run import CellExecutionService

    calls = []
    service = object.__new__(CellExecutionService)
    service.ports = type("Ports", (), {"capture": lambda *a: calls.append(a)})()
    capture = service._capture_after_failure(
        *[None] * 6, KernelNotResetTimeout("still running"), "title", "kernel"
    )
    assert capture.artifacts == [] and calls == []
