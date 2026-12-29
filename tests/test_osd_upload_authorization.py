"""Team mode: an upload may only write where its sender may work."""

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

    def member(self, name):
        login = {"username": name, "password": f"{name}-long-enough-1"}
        status, answer = self.call("POST", "/team/users", {**login, "role": "member"})
        assert status < 300, answer
        _, headers, _ = self.raw("POST", "/auth/login", login)
        self.cookies[name] = headers["Set-Cookie"].split(";")[0]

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
    server = _Gateway(tmp_path, monkeypatch, team=True)
    yield server
    server.close()


def _upload(gateway, user, content, **fields):
    return gateway.call(
        "POST",
        "/uploads",
        {"filename": "data.csv", "content_text": content, **fields},
        user,
    )


@pytest.fixture()
def team(gateway):
    gateway.member("alice")
    gateway.member("bob")
    return gateway


def _live_files(gateway) -> dict[str, str]:
    root = gateway.data_dir / "agent-workspaces"
    return {
        str(path.relative_to(root)): path.read_text(encoding="utf-8")
        for path in root.rglob("data.csv")
    }


def test_an_outsider_cannot_replace_a_project_file(team) -> None:
    project, _ = team.session("alice")
    status, artifact = _upload(team, "alice", "alice", project_id=project)
    assert status == 200
    before = team.store.get_artifact(artifact["id"])

    status, body = _upload(team, "bob", "bob", project_id=project)

    # The same answer as for a project that does not exist.
    assert (status, body["error"]) == (404, "project not found")
    assert team.store.get_artifact(artifact["id"]) == before


def test_a_member_still_uploads_to_their_own_and_to_unclaimed_projects(team) -> None:
    project, _ = team.session("alice")
    assert _upload(team, "alice", "1", project_id=project)[0] == 200
    assert _upload(team, "bob", "1")[0] == 200  # nobody has claimed `default`


@pytest.mark.parametrize("with_session", [True, False])
def test_the_request_cannot_name_another_workspace(team, with_session) -> None:
    _, alice = team.session("alice")
    project, bob = team.session("bob")
    assert _upload(team, "alice", "alice", frame_id=alice)[0] == 200

    own = {"frame_id": bob} if with_session else {"project_id": project}
    _upload(team, "bob", "bob", workspace_frame_id=alice, **own)

    files = _live_files(team)
    assert files.pop(f"{alice}/data.csv") == "alice"
    assert files == ({f"{bob}/data.csv": "bob"} if with_session else {})


def test_the_request_cannot_create_directories_outside_the_workspaces(team) -> None:
    _, bob = team.session("bob")
    _upload(team, "bob", "x", frame_id=bob, workspace_frame_id="../../escaped")
    assert not (team.data_dir.parent / "escaped").exists()
