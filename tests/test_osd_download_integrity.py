"""Downloads: a client that pauses must never receive a silently wrong file."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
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


WORDS = 3_000_000


def _big_artifact(gateway) -> tuple[str, Path, bytes]:
    _, session = gateway.session()
    _, uploaded = gateway.call(
        "POST",
        "/uploads",
        {"filename": "big.bin", "content_text": "x", "frame_id": session},
    )
    path = Path(gateway.store.resolve_artifact_path(uploaded["id"]))
    # Every 8-byte word is its own index, so a repeated block cannot match.
    data = b"".join(i.to_bytes(8, "big") for i in range(WORDS))
    path.write_bytes(data)
    return uploaded["id"], path, data


def _download(gateway, artifact_id: str, pause: float, expected: int) -> bytes:
    """Request the file, read nothing for `pause` seconds, then read it all."""
    with socket.create_connection(("127.0.0.1", gateway.port)) as client:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        headers = "".join(f"{k}: {v}\r\n" for k, v in gateway.headers.items())
        client.sendall(
            f"GET /api/v1/artifacts/{artifact_id} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{gateway.port}\r\n{headers}\r\n".encode()
        )
        time.sleep(pause)
        client.settimeout(5)
        received = b""
        head = None
        while True:
            chunk = client.recv(1 << 20)  # a timeout here means a hung client
            if not chunk:
                break
            received += chunk
            if head is None and b"\r\n\r\n" in received:
                head, received = received.split(b"\r\n\r\n", 1)
                assert head.startswith(b"HTTP/1.1 200")
            if head is not None and len(received) >= expected:
                break
    return received


@pytest.fixture()
def short_timeout(gateway):
    # 60 s in production; the same code path in one second here.
    gateway.httpd.RequestHandlerClass.timeout = 1
    return gateway


@pytest.mark.parametrize("pause", [0, 1.5])
def test_a_paused_download_still_delivers_the_exact_file(short_timeout, pause) -> None:
    artifact_id, _, data = _big_artifact(short_timeout)
    assert _download(short_timeout, artifact_id, pause, len(data)) == data


def test_an_abandoned_download_ends_short_and_never_with_other_bytes(
    short_timeout,
) -> None:
    artifact_id, _, data = _big_artifact(short_timeout)
    received = _download(short_timeout, artifact_id, 3, len(data))
    # The connection closed early (recv returned b""), so the client knows the
    # body is short. What did arrive is the start of the file and nothing else,
    # in particular no JSON error appended to it.
    assert 0 < len(received) < len(data)
    assert data.startswith(received)


def test_a_file_that_shrinks_midway_closes_the_connection(gateway, monkeypatch) -> None:
    artifact_id, path, data = _big_artifact(gateway)
    real = socket.socket.sendfile

    def shrink_first(self, source, offset=0, count=None):
        path.write_bytes(data[:1000])
        return real(self, source, offset, count)

    monkeypatch.setattr(socket.socket, "sendfile", shrink_first)
    # Left open, the client would wait for the missing bytes until it times out.
    assert _download(gateway, artifact_id, 0, len(data)) == data[:1000]


def test_a_transport_without_sendfile_gets_the_whole_body(gateway, monkeypatch) -> None:
    artifact_id, _, data = _big_artifact(gateway)

    def unsupported(self, source, offset=0, count=None):
        raise ValueError("no sendfile here")

    monkeypatch.setattr(socket.socket, "sendfile", unsupported)
    assert _download(gateway, artifact_id, 0, len(data)) == data
