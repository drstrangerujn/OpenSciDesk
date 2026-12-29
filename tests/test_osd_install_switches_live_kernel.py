"""Installing a package in a session with a running kernel moves that kernel to
the environment the package went into.

A session that already had a kernel was restarted in its old environment, and
the answer still said ``restarted: true``."""

from __future__ import annotations

import http.client
import json
import sys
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
    monkeypatch.setenv("OPENAI4S_NOTEBOOK_REPL", "1")
    monkeypatch.setenv("OPENAI4S_STAGE1_TRUSTED_DELIVERY", "0")
    server = _Gateway(tmp_path, monkeypatch)
    yield server
    server.close()


@pytest.fixture()
def installer(gateway, monkeypatch):
    """Stands in for conda: a new environment folder with a real interpreter."""
    from openai4s.kernel import environments
    from openscidesk import conda_isolation

    monkeypatch.setenv("OPENAI4S_ENV_ROOTS", str(gateway.data_dir / "conda" / "envs"))
    environments.invalidate_cache()

    def install(packages, **_):
        root = gateway.data_dir / "conda" / "envs" / "task-new"
        (root / "conda-meta").mkdir(parents=True, exist_ok=True)
        (root / "bin").mkdir(exist_ok=True)
        python = root / "bin" / "python"
        if not python.exists():
            python.symlink_to(sys.executable)
        environments.invalidate_cache()
        return {
            "ok": True,
            "isolated": True,
            "name": "task-new",
            "env_root": str(root),
            "installed": list(packages),
            "failed": [],
        }

    monkeypatch.setattr(conda_isolation, "install_isolated", install)
    yield
    environments.invalidate_cache()


def _current(gateway, frame):
    status, answer = gateway.call("GET", f"/frames/{frame}/environments")
    assert status == 200, answer
    return answer["current"]


def test_a_running_kernel_moves_to_the_new_environment(gateway, installer):
    _, frame = gateway.session()
    status, started = gateway.call("POST", f"/frames/{frame}/kernel/start", {})
    assert status == 200, started
    before = _current(gateway, frame)

    status, answer = gateway.call(
        "POST", f"/frames/{frame}/kernel/install", {"packages": ["lifelines"]}
    )

    assert status == 200 and answer["ok"] and answer["restarted"], answer
    assert before != "task-new"
    assert _current(gateway, frame) == "task-new"
    assert gateway.store.get_frame(frame)["runtime_env"] == "task-new"


def test_a_session_without_a_kernel_starts_in_the_new_environment(gateway, installer):
    _, frame = gateway.session()
    status, answer = gateway.call(
        "POST", f"/frames/{frame}/kernel/install", {"packages": ["lifelines"]}
    )
    assert status == 200 and answer["ok"], answer
    assert _current(gateway, frame) == "task-new"


def test_a_failed_install_leaves_the_environment_alone(gateway, monkeypatch):
    from openscidesk import conda_isolation

    monkeypatch.setattr(
        conda_isolation,
        "install_isolated",
        lambda packages, **_: {"ok": False, "isolated": True, "name": "task-new"},
    )
    _, frame = gateway.session()
    gateway.call("POST", f"/frames/{frame}/kernel/start", {})
    before = _current(gateway, frame)
    gateway.call("POST", f"/frames/{frame}/kernel/install", {"packages": ["lifelines"]})
    assert _current(gateway, frame) == before
