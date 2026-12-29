"""Refreshing a remote job registers the job's files, not a running Cell's."""

from __future__ import annotations

import http.client
import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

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


def _versions(gateway, frame):
    return {
        row["filename"]: len(gateway.store.list_versions(row["artifact_id"]))
        for row in gateway.store.list_artifacts({"root_frame_id": frame})
    }


def test_a_running_cell_keeps_its_own_files(gateway, monkeypatch):
    from openai4s.server import gateway as module

    _, frame = gateway.session()
    runner = gateway.httpd.runner
    state = runner._state(frame, "default")
    workspace = Path(runner.active_workspace_for(frame))
    # A Cell started before the refresh and is still writing.
    before_cell = runner.artifacts.snapshot(workspace)

    def harvest(_request):
        (workspace / "partial.csv").write_text("half of the ro")
        out = workspace / "hpc" / "job-1"
        out.mkdir(parents=True)
        (out / "scores.csv").write_text("a,1\n")
        return {"status": "succeeded", "job_id": "job-1"}

    monkeypatch.setattr(
        module,
        "build_dispatcher",
        lambda *a, **k: SimpleNamespace(compute=SimpleNamespace(result=harvest)),
    )
    runner.refresh_compute_task(frame, "job-1")
    assert _versions(gateway, frame) == {"hpc/job-1/scores.csv": 1}

    (workspace / "partial.csv").write_text("half of the rows, then the rest\n")
    runner.artifacts.capture(state, 1, "cell-1", before_cell, lambda _e: None)
    assert _versions(gateway, frame) == {"hpc/job-1/scores.csv": 1, "partial.csv": 1}


def test_a_later_cell_that_rewrites_a_job_file_owns_its_version(gateway, monkeypatch):
    from openai4s.server import gateway as module

    _, frame = gateway.session()
    runner = gateway.httpd.runner
    state = runner._state(frame, "default")
    out = Path(runner.active_workspace_for(frame)) / "hpc" / "job-1"

    def harvest(_request):
        out.mkdir(parents=True)
        (out / "scores.csv").write_text("a,1\n")
        return {"status": "succeeded", "job_id": "job-1"}

    monkeypatch.setattr(
        module,
        "build_dispatcher",
        lambda *a, **k: SimpleNamespace(compute=SimpleNamespace(result=harvest)),
    )
    runner.refresh_compute_task(frame, "job-1")
    before = runner.artifacts.snapshot(state.workspace)
    (out / "scores.csv").write_text("a,1\nb,2\n")
    runner.artifacts.capture(state, 1, "cell-1", before, lambda _e: None)
    assert _versions(gateway, frame) == {"hpc/job-1/scores.csv": 2}
