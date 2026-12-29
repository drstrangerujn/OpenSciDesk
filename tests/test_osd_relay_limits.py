"""The public share relay must not let visitors use it up."""

from __future__ import annotations

import http.client
import os
import socket
import threading
import time

import pytest

from openai4s.share import relay as relay_module
from openai4s.share.relay import RelayConfig, RelayServer
from openai4s.share.tunnel import TunnelClient

TOKEN = "-".join(["made", "up", "relay", "value"])
SHARE = "abcdefghijklmnopqrstuvwxyz"


@pytest.fixture()
def start(monkeypatch):
    opened: list = []

    def run(**settings) -> RelayServer:
        settings.setdefault("tokens", {"dev": TOKEN})
        server = RelayServer(
            ("127.0.0.1", 0), RelayConfig(base_domain="localtest.me", **settings)
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        opened.append(server)
        return server

    yield run
    for server in opened:
        server.shutdown()
        server.server_close()


def _get(server: RelayServer) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        conn.request("GET", "/", headers={"Host": f"{SHARE}.localtest.me"})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def test_half_a_request_does_not_hold_a_connection_forever(start, monkeypatch) -> None:
    monkeypatch.setattr(relay_module, "_VISITOR_TIMEOUT", 0.3, raising=False)
    server = start()
    with socket.create_connection(("127.0.0.1", server.server_port), 5) as visitor:
        visitor.sendall(b"GET / HTTP/1.1\r\nHost: ")
        assert visitor.recv(1) == b""  # closed by the relay, not by our timeout


def test_the_connection_limit_per_address_is_applied(start, monkeypatch) -> None:
    server = start(max_conns_per_ip=2, rate_burst=1000)
    release = threading.Event()

    def slow_page(_request) -> dict:
        assert release.wait(10)
        return {"status": 200, "headers": {"Content-Length": "2"}, "body": b"ok"}

    tunnel = TunnelClient(
        f"ws://127.0.0.1:{server.server_port}/tunnel",
        TOKEN,
        slow_page,
        allow_insecure=True,
    )
    tunnel.set_shares({SHARE: {}})
    try:
        deadline = time.monotonic() + 5
        while server.registry.get(SHARE) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        answers: list[tuple[int, bytes]] = []
        visitors = [
            threading.Thread(target=lambda: answers.append(_get(server)))
            for _ in range(5)
        ]
        for visitor in visitors:
            visitor.start()
        while len(answers) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        refused = list(answers)
        release.set()
        for visitor in visitors:
            visitor.join(10)
        assert refused == [(429, b"too many connections\n")] * 3
        assert sorted(answers)[:2] == [(200, b"ok")] * 2
        assert _get(server) == (200, b"ok")  # the places are free again
    finally:
        release.set()
        tunnel.close()


def test_the_sweep_forgets_old_addresses(start) -> None:
    server = start()
    limiter = server.RequestHandlerClass.rate_limiter
    now = time.time()
    for index in range(100):
        limiter.allow(f"2001:db8::{index:x}", now - 3600)
    limiter.allow("192.0.2.1", now)
    server._sweep_once()
    assert set(limiter._buckets) == {"192.0.2.1"}


def test_an_unreadable_token_file_is_read_again(start, tmp_path) -> None:
    tokens = tmp_path / "tokens"
    tokens.write_text(f"dev {TOKEN}\n")
    server = start(tokens=None, tokens_file=tokens)
    assert server.config.principal_for(TOKEN)

    tokens.write_bytes(b"\xff\xfe broken")
    os.utime(tokens, (1, 1))
    server._sweep_once()  # reports it, and the thread that calls it goes on
    tokens.write_text("someone else-entirely\n")
    os.utime(tokens, (1, 1))
    server._sweep_once()
    assert server.config.principal_for(TOKEN) is None
