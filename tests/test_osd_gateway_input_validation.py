"""A wrong JSON type is the client's mistake (400), not a server failure (500)."""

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


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/frames/{session}/message", {"input_data": "hello"}),
        ("POST", "/frames/{session}/message", {"request": ["hello"]}),
        ("PATCH", "/frames/{session}", {"name": {"zh": "a"}}),
        ("PATCH", "/frames/{session}", {"task_summary": ["a"]}),
        ("POST", "/frames/{session}/folder", {"folder_id": {"id": 1}}),
        ("POST", "/artifacts/{artifact}/priority", {"priority": None}),
        ("POST", "/artifacts/{artifact}/priority", {"priority": "high"}),
        ("POST", "/artifacts/{artifact}/priority", {"priority": 10**30}),
        ("POST", "/projects", {"name": ["a"]}),
        ("PATCH", "/projects/{project}", {"description": {"zh": "a"}}),
        ("POST", "/projects/{project}/notes", {"content": ["a"]}),
        ("POST", "/projects/{project}/folders", {"name": ["a"]}),
        ("POST", "/frames", {"project_id": "", "model": ["a"]}),
        ("POST", "/permissions", {"scope": ["global"], "frame_id": "f"}),
        ("POST", "/frames/{session}/feedback", {"key": "1", "rating": ["up"]}),
        ("POST", "/frames/{session}/annotations", {"body": ["a"]}),
        ("POST", "/artifacts/{artifact}/edit", {"content": ["a"]}),
        ("POST", "/skills", {"name": ["a"]}),
        ("POST", "/skills/import", {"content": ["a"]}),
        ("PUT", "/skills/none", {"description": ["a"]}),
        ("POST", "/specialists", {"name": ["a"]}),
    ],
)
def test_wrong_types_are_refused_without_a_change(gateway, method, path, body) -> None:
    project, session = gateway.session()
    _, artifact = gateway.call(
        "POST",
        "/uploads",
        {"filename": "a.txt", "content_text": "a", "frame_id": session},
    )
    before = (
        gateway.store.get_frame(session),
        gateway.store.get_artifact(artifact["id"]),
    )

    names = {"project": project, "session": session, "artifact": artifact["id"]}
    path = path.format(**names)
    if "project_id" in body:
        body = {**body, "project_id": project}
    status, answer = gateway.call(method, path, body)

    assert status == 400, answer
    assert before == (
        gateway.store.get_frame(session),
        gateway.store.get_artifact(artifact["id"]),
    )


def test_a_number_is_still_taken_as_text(gateway) -> None:
    _, project = gateway.call("POST", "/projects", {"name": 2024})
    assert project["name"] == "2024"


def test_valid_values_still_work(gateway) -> None:
    project, session = gateway.session()
    _, artifact = gateway.call(
        "POST",
        "/uploads",
        {"filename": "a.txt", "content_text": "a", "frame_id": session},
    )
    _, folder = gateway.call("POST", f"/projects/{project}/folders", {"name": "F"})

    assert gateway.call("PATCH", f"/frames/{session}", {"name": "New"})[0] == 200
    path = f"/artifacts/{artifact['id']}/priority"
    assert gateway.call("POST", path, {"priority": "3"})[0] == 200
    path = f"/frames/{session}/folder"
    assert gateway.call("POST", path, {"folder_id": folder["folder_id"]})[0] == 200

    frame = gateway.store.get_frame(session)
    assert (frame["name"], frame["folder_id"]) == ("New", folder["folder_id"])
    assert gateway.store.get_artifact(artifact["id"])["priority"] == 3
