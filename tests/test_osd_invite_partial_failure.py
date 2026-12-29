"""An invite whose redemption fails halfway can be used again."""

from __future__ import annotations

import http.client
import json
import sqlite3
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


@pytest.mark.parametrize(
    "owner, step",
    [("governance", "set_member"), ("team", "create_auth_session"), ("team", "audit")],
)
def test_a_failed_redemption_can_be_repeated(gateway, monkeypatch, owner, step):
    store = gateway.store
    _, project = gateway.call("POST", "/projects", {"name": "P"})
    token = store.governance.create_invite(project["project_id"], "admin")
    body = {"token": token, "username": "guest1", "password": "long-enough-pass-1"}
    repository = getattr(store, owner)

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(repository, step, fail)
        status, _ = gateway.call("POST", "/auth/redeem-invite", body)
        assert status >= 500
    assert store.team.get_user_by_username("guest1") is None

    status, answer = gateway.call("POST", "/auth/redeem-invite", body)
    assert status == 201, answer
    members = store.governance.list_members(project["project_id"])
    assert answer["user"]["id"] in {row["user_id"] for row in members}
