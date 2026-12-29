"""An approval waiting in an old session still reaches its owner."""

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


def _asked(gateway, frame, name):
    gateway.store.create_permission_request(
        decision_id=name, tool="bash", root_frame_id=frame, frame_id=frame
    )


def _newer_sessions(gateway, session, count):
    """``count`` more sessions of the owner of ``session``."""
    owner = gateway.store.team.session_owner(session)["user_id"]
    for _ in range(count):
        frame = gateway.store.new_frame(kind="turn")
        gateway.store.team.set_session_owner(frame, owner)


def _waiting(gateway, user=None):
    status, page = gateway.call("GET", "/attention?limit=100", user=user)
    assert status == 200, page
    return {i["frame_id"] for i in page["items"] if i["source_kind"] == "approval"}


def test_an_approval_in_an_old_session_is_listed_for_its_owner(gateway):
    gateway.member("ana")
    gateway.member("ben")
    _, old = gateway.session("ana")
    _, other = gateway.session("ben")
    _asked(gateway, old, "d-old")
    _asked(gateway, other, "d-other")
    _newer_sessions(gateway, old, 201)

    assert _waiting(gateway, "ana") == {old}
    assert _waiting(gateway, "ben") == {other}
    assert _waiting(gateway) == {old, other}

    gateway.store.resolve_permission_request("d-old", state="denied")
    assert _waiting(gateway, "ana") == set()


def test_a_recent_session_is_listed_once(gateway):
    gateway.member("ana")
    _, new = gateway.session("ana")
    _newer_sessions(gateway, new, 199)
    _asked(gateway, new, "d-new")
    _, page = gateway.call("GET", "/attention?limit=100", user="ana")
    assert [i["frame_id"] for i in page["items"]] == [new]
