"""Stopping and restarting the share tunnel must leave exactly one connection."""

from __future__ import annotations

import threading
import time

import pytest

from openai4s.share import protocol as p
from openai4s.share import tunnel as tunnel_module
from openai4s.share.tunnel import TunnelClient
from openai4s.share.ws_client import WSClientError


class _Relay:
    """Stands in for ``WSClient.connect``; a connect can be held half way."""

    def __init__(self):
        self.sockets: list[_Socket] = []
        self.connecting = threading.Semaphore(0)
        self.hold: threading.Event | None = None

    def connect(self, url, **_kwargs):
        hold, self.hold = self.hold, None
        self.connecting.release()
        if hold is not None:
            assert hold.wait(10)
        socket = _Socket()
        self.sockets.append(socket)
        return socket

    def open_sockets(self):
        return [socket for socket in self.sockets if not socket.closed.is_set()]


class _Socket:
    def __init__(self):
        self.closed = threading.Event()
        self.sent: list[dict] = []
        self._welcomed = False

    def send_text(self, payload):
        if self.closed.is_set():
            raise WSClientError("closed")
        self.sent.append(p.decode_control(payload))

    def recv(self, *, max_len):
        if not self._welcomed:
            self._welcomed = True
            return 0x1, p.encode_control({"type": p.WELCOME})
        self.closed.wait()
        return None

    def settimeout(self, _seconds):
        pass

    def close(self):
        self.closed.set()


def _until(condition):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def relay(monkeypatch):
    relay = _Relay()
    monkeypatch.setattr(tunnel_module.WSClient, "connect", relay.connect)
    monkeypatch.setattr(tunnel_module, "_BACKOFF_MIN", 0.01)
    return relay


@pytest.fixture
def client(relay):
    client = TunnelClient("wss://relay.example.org", "t", lambda request: {})
    yield client
    client.close()


def _registered(socket):
    return [m["share_id"] for m in socket.sent if m["type"] == p.SHARE_REGISTER]


def test_a_restart_during_a_slow_connect_leaves_one_connection(relay, client):
    slow = relay.hold = threading.Event()
    client.add_share("first")
    assert relay.connecting.acquire(timeout=5)
    client.remove_share("first")  # the last share: the tunnel closes
    client.add_share("second")
    assert client.wait_connected()
    slow.set()  # the abandoned attempt gets its answer only now

    assert _until(lambda: len(relay.sockets) == 2)
    assert _until(lambda: len(relay.open_sockets()) == 1)
    time.sleep(0.2)  # long enough for an old thread to reconnect
    assert len(relay.sockets) == 2
    assert set(_registered(relay.open_sockets()[0])) == {"second"}
    assert client.status()["connected"] is True


def test_a_share_added_while_registering_is_not_lost(relay, client, monkeypatch):
    real = TunnelClient._register_all

    def register_then_add(self, desired):
        real(self, desired)
        if "late" not in self._desired:
            self.add_share("late")

    monkeypatch.setattr(TunnelClient, "_register_all", register_then_add)
    client.add_share("early")
    assert client.wait_connected()
    assert _until(lambda: "late" in _registered(relay.sockets[0]))


def test_a_share_added_after_the_connection_thread_ended_connects(relay, client):
    client.ensure_connected()
    assert client.wait_connected()
    relay.sockets[0].close()  # no shares yet, so the thread does not retry
    assert _until(lambda: not client._thread.is_alive())
    client.add_share("new")
    assert _until(lambda: len(relay.sockets) == 2)
    assert _until(lambda: "new" in _registered(relay.sockets[1]))


def test_a_share_removed_while_registering_is_withdrawn(relay, client, monkeypatch):
    real = TunnelClient._register_all

    def remove_then_register(self, desired):
        if "early" in self._desired:
            self.remove_share("early")
        real(self, desired)

    monkeypatch.setattr(TunnelClient, "_register_all", remove_then_register)
    client.set_shares({"early": {}, "kept": {}})
    assert client.wait_connected()

    def last_message_about_early():
        about = [m for m in relay.sockets[0].sent if m.get("share_id") == "early"]
        return about[-1]["type"] if about else None

    assert _until(lambda: "kept" in _registered(relay.sockets[0]))
    assert _until(lambda: last_message_about_early() == p.SHARE_UNREGISTER)


def test_closing_releases_a_transfer_that_waits_for_credit(relay, client):
    client.add_share("one")
    assert client.wait_connected()
    waiting = tunnel_module._Req(1)
    client._pending[7] = waiting
    client.close()
    assert waiting.cancelled.is_set()
