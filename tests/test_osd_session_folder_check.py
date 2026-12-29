"""A session can only be filed under a folder of its own project.

The sidebar lists the sessions of a project under that project's folders, so a
session with any other folder id is missing from it."""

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


def test_a_folder_that_does_not_exist_is_refused(gateway):
    project, frame = gateway.session()
    status, answer = gateway.call(
        "POST", f"/frames/{frame}/folder", {"folder_id": "folder-nope"}
    )
    assert (status, answer["error"]) == (404, "folder not found")
    assert gateway.store.get_frame(frame)["folder_id"] is None


def test_a_folder_of_another_project_is_refused(gateway):
    _, frame = gateway.session()
    other, _ = gateway.session()
    _, folder = gateway.call("POST", f"/projects/{other}/folders", {"name": "F"})
    status, _ = gateway.call(
        "POST", f"/frames/{frame}/folder", {"folder_id": folder["folder_id"]}
    )
    assert status == 404
    assert gateway.store.get_frame(frame)["folder_id"] is None


def test_a_session_can_be_filed_and_taken_out_again(gateway):
    project, frame = gateway.session()
    _, folder = gateway.call("POST", f"/projects/{project}/folders", {"name": "F"})
    for folder_id in (folder["folder_id"], None):
        status, answer = gateway.call(
            "POST", f"/frames/{frame}/folder", {"folder_id": folder_id}
        )
        assert status == 200, answer
        assert gateway.store.get_frame(frame)["folder_id"] == folder_id
