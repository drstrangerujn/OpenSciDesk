"""A cancel request must recognise this session's job even when the compute
manager, which loads only running jobs, does not hold it."""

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


def _finished_job(gateway, frame):
    gateway.store.create_compute_job(
        job_id="job-1",
        provider="ssh:lab",
        status="running",
        owner_key=str(gateway.data_dir / "agent-workspaces" / frame),
    )
    gateway.store.update_compute_job("job-1", status="succeeded")


def _cancel(gateway, frame, job="job-1"):
    path = f"/frames/{frame}/compute/tasks/{job}/cancel"
    return gateway.call("POST", path, {"confirm": True})


def test_a_finished_job_is_reported_as_finished(gateway):
    _, frame = gateway.session()
    _finished_job(gateway, frame)
    status, answer = _cancel(gateway, frame)
    assert (status, answer.get("outcome")) == (409, "already_terminal"), answer
    assert answer["task"]["status"] == "succeeded"


def test_other_jobs_stay_unknown(gateway):
    _, frame = gateway.session()
    _, other = gateway.session()
    _finished_job(gateway, frame)
    assert _cancel(gateway, other)[0] == 404
    assert _cancel(gateway, frame, "job-nope")[0] == 404
