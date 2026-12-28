"""Regression tests for outbound HTTP, LLM/MCP resilience, connector caching, gateway limits, SSH mux, and SQLite pragmas."""

from __future__ import annotations

import gzip
import json
import os
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from openai4s import http_deadline
from openai4s.llm.models import status_is_retryable
from openai4s.llm.transport import _url_error
from openai4s.mcp_http import MCPHTTPConnection
from openai4s.mcp_protocol import MCPError
from openai4s.server import gateway as gateway_mod
from openai4s.store import Store
from openscidesk.compute import ssh_setup
from openscidesk.connectors import (
    ConnectorError,
    ConnectorHTTPError,
    HTTPResponse,
    default_transport,
    request,
)
from openscidesk.connectors.cache import ConnectorResultCache
from openscidesk.connectors.web_pool import WebSearchPool

pytestmark = pytest.mark.stubbed_backend


def test_default_ssl_context_cached_and_keyed_by_env(monkeypatch):
    created: list[object] = []

    def _fake_ctx():
        obj = object()
        created.append(obj)
        return obj

    monkeypatch.setattr(http_deadline.ssl, "create_default_context", _fake_ctx)
    monkeypatch.setattr(http_deadline, "_SSL_CONTEXT_CACHE", {})
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    c1 = http_deadline._default_ssl_context()
    c2 = http_deadline._default_ssl_context()
    assert c1 is c2
    assert len(created) == 1

    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/custom-ca.pem")
    c3 = http_deadline._default_ssl_context()
    assert c3 is not c1
    assert len(created) == 2


def test_create_connection_slices_dual_stack_and_sets_nodelay(monkeypatch):
    addrs = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
    ]
    monkeypatch.setattr(http_deadline.socket, "getaddrinfo", lambda *_a: addrs)

    attempts: list[dict] = []

    class _FakeSock:
        def __init__(self, family, socktype, proto):
            self.family = family
            self.timeouts: list[float] = []
            self.sockopts: list[tuple[int, int, int]] = []
            self.closed = False

        def settimeout(self, value):
            self.timeouts.append(value)

        def setsockopt(self, level, optname, value):
            self.sockopts.append((level, optname, value))

        def connect(self, sockaddr):
            attempts.append({"addr": sockaddr, "timeouts": list(self.timeouts)})
            if sockaddr[0] == "::1":
                raise TimeoutError("ipv6 stalled")

        def shutdown(self, _how):
            pass

        def close(self):
            self.closed = True

    monkeypatch.setattr(http_deadline.socket, "socket", _FakeSock)
    with http_deadline.HTTPExchangeDeadline(30.0) as exchange:
        sock = exchange.create_connection(("example.test", 443))

    assert len(attempts) == 2
    assert attempts[0]["addr"][0] == "::1"
    assert attempts[0]["timeouts"][0] <= 8.0
    assert attempts[1]["addr"][0] == "127.0.0.1"
    assert attempts[1]["timeouts"][0] > 8.0
    assert (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1) in sock.sockopts


def test_llm_status_529_and_presend_connect_reasons():
    assert status_is_retryable(529) is True

    for reason in (
        ConnectionResetError("reset"),
        BrokenPipeError("pipe"),
    ):
        pre = _url_error(
            urllib.error.URLError(reason),
            provider="claude",
            operation="post_json",
            sent=False,
        )
        post = _url_error(
            urllib.error.URLError(reason),
            provider="claude",
            operation="post_json",
            sent=True,
        )
        assert pre.retryable is True
        assert post.retryable is False

    # HTTPS proxy tunnel closed mid-TLS handshake stays non-retryable per contract.
    tls_eof = _url_error(
        urllib.error.URLError(ssl.SSLEOFError("eof")),
        provider="claude",
        operation="post_json",
        sent=False,
    )
    assert tls_eof.retryable is False


def _make_http_conn(deadline: float | None = None) -> MCPHTTPConnection:
    conn = object.__new__(MCPHTTPConnection)
    conn._id = 0
    conn._lock = threading.RLock()
    conn._session = "sess-1"
    conn._version = "2025-06-18"
    conn._initialized = True
    conn._closed = False
    conn._failure = None
    conn._timeout = 10.0
    conn._deadline = deadline
    conn._url = "https://mcp.example/endpoint"
    conn._static_headers = {}
    conn._headers_provider = None
    conn._reflection_secrets = []
    return conn


def test_mcp_http_retries_idempotent_and_guards_mutating(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("openai4s.mcp_http.time.sleep", lambda s: sleeps.append(s))

    def _http_err(code: int, headers=None):
        return urllib.error.HTTPError(
            "https://mcp.example/endpoint", code, "err", headers or {}, None
        )

    class _FakeResp:
        def __init__(self, payload: dict):
            self.status = 200
            self.headers = {"Content-Type": "application/json"}
            self._body = json.dumps(payload).encode("utf-8")
            self.length = len(self._body)
            self._sent = False

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read1(self, _n):
            if self._sent:
                return b""
            self._sent = True
            self.length = 0
            return self._body

        def isclosed(self):
            return self._sent

        def settimeout(self, _value):
            pass

    def _permit_http(opener):
        monkeypatch.setattr("openai4s.mcp_http.webtools.network_allowed", lambda: True)
        monkeypatch.setattr("openai4s.mcp_http.egress.check_url", lambda _u: None)
        monkeypatch.setattr("openai4s.mcp_http.webtools.guard_url", lambda _u: None)
        monkeypatch.setattr(
            "openai4s.mcp_http.HTTPExchangeDeadline.build_opener",
            lambda _self, *_h: opener,
        )

    # 1) tools/list retries 502 -> 503 -> 200
    seq = iter([_http_err(502), _http_err(503, {"Retry-After": "0.4"}), None])

    class _OpenerList:
        def open(self, req, timeout=None):
            item = next(seq)
            if item is not None:
                raise item
            mid = json.loads(req.data)["id"]
            return _FakeResp({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "ok"}]}})

    _permit_http(_OpenerList())
    conn = _make_http_conn()
    assert conn.list_tools() == [{"name": "ok"}]
    assert sleeps == [0.3, 0.4]

    # 2) tools/call retries 429 -> 503 -> 200
    sleeps.clear()
    seq_call = iter([_http_err(429), _http_err(503), None])

    class _OpenerCallOk:
        def open(self, req, timeout=None):
            item = next(seq_call)
            if item is not None:
                raise item
            mid = json.loads(req.data)["id"]
            return _FakeResp({"jsonrpc": "2.0", "id": mid, "result": {"content": []}})

    _permit_http(_OpenerCallOk())
    conn = _make_http_conn()
    assert conn.call_tool("run", {})["is_error"] is False
    assert sleeps == [0.3, 1.0]

    # 3) tools/call does NOT retry 502
    sleeps.clear()
    calls_502 = 0

    class _OpenerCall502:
        def open(self, _req, timeout=None):
            nonlocal calls_502
            calls_502 += 1
            raise _http_err(502)

    _permit_http(_OpenerCall502())
    conn = _make_http_conn()
    with pytest.raises(MCPError, match="502"):
        conn.call_tool("run", {})
    assert calls_502 == 1
    assert sleeps == []

    # 4) Never sleeps past deadline
    sleeps.clear()
    calls_dl = 0

    class _OpenerDeadline:
        def open(self, _req, timeout=None):
            nonlocal calls_dl
            calls_dl += 1
            raise _http_err(503, {"Retry-After": "2.0"})

    _permit_http(_OpenerDeadline())
    conn = _make_http_conn(deadline=time.monotonic() + 0.5)
    with pytest.raises(MCPError, match="503"):
        conn.list_tools()
    assert calls_dl == 1
    assert sleeps == []


def test_connectors_gzip_and_retry_semantics(monkeypatch):
    seen_headers: list[dict[str, str]] = []
    payload = gzip.compress(json.dumps({"ok": True}).encode("utf-8"))

    class _FakeResp:
        code = 200
        headers = {"Content-Encoding": "gzip"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _n):
            return payload

    class _FakeOpener:
        def open(self, req, timeout=None):
            seen_headers.append(dict(req.header_items()))
            return _FakeResp()

    monkeypatch.setattr("openai4s.webtools.network_allowed", lambda: True)
    monkeypatch.setattr("openai4s.egress.check_url", lambda _u: None)
    monkeypatch.setattr("openai4s.webtools.guard_url", lambda _u: None)
    monkeypatch.setattr("openscidesk.connectors._get_default_opener", lambda: _FakeOpener())

    resp = default_transport("https://api.example.org/items")
    assert resp.json() == {"ok": True}
    assert {k.lower(): v for k, v in seen_headers[0].items()}["accept-encoding"] == "gzip"

    sleeps: list[float] = []
    monkeypatch.setattr("openscidesk.connectors.time.sleep", lambda s: sleeps.append(s))

    # GET retries 502, 504, and transient OSError
    attempts = 0

    def _flaky_get(_url, **_kw):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return HTTPResponse(502, "bad gw")
        if attempts == 2:
            raise ConnectionResetError("reset")
        return HTTPResponse(200, '{"done": true}')

    assert request("https://api.example.org/get", transport=_flaky_get, retries=2).json() == {
        "done": True
    }
    assert attempts == 3
    assert len(sleeps) == 2

    # POST does NOT retry OSError
    post_attempts = 0

    def _flaky_post(_url, **_kw):
        nonlocal post_attempts
        post_attempts += 1
        raise ConnectionResetError("reset")

    with pytest.raises(ConnectorError, match="upstream request failed"):
        request(
            "https://api.example.org/post",
            method="POST",
            transport=_flaky_post,
            retries=2,
        )
    assert post_attempts == 1

    # 404 never retries
    miss_attempts = 0

    def _miss(_url, **_kw):
        nonlocal miss_attempts
        miss_attempts += 1
        return HTTPResponse(404, "missing")

    with pytest.raises(ConnectorHTTPError) as exc:
        request("https://api.example.org/miss", transport=_miss, retries=2)
    assert exc.value.status == 404
    assert miss_attempts == 1


def test_web_pool_timeout_slicing_leaves_budget_for_fallback():
    seen: list[tuple[str, float]] = []

    def _transport(url, *, timeout=0.0, **_kw):
        seen.append((url, float(timeout)))
        if "tavily" in url:
            raise ConnectorError("timed out")
        return HTTPResponse(
            200,
            json.dumps({"results": [{"title": "Hit", "url": "https://ok.example"}]}),
        )

    pool = WebSearchPool(
        {
            "providers": [
                {"name": "tavily", "keys": ["k1", "k2"], "priority": 1},
                {"name": "exa", "keys": ["e1"], "priority": 2},
            ],
            "keyless_fallback": True,
        },
        transport=_transport,
    )
    hits = pool.search("single cell", limit=3, timeout=30.0)
    assert hits and hits[0]["source"] == "exa"
    tavily_timeouts = [t for url, t in seen if "tavily" in url]
    assert tavily_timeouts and all(t < 30.0 for t in tavily_timeouts)
    exa_timeouts = [t for url, t in seen if "exa" in url]
    assert exa_timeouts and exa_timeouts[0] <= 15.0


def test_connector_cache_reuses_persistent_connection_and_closes(tmp_path):
    cache = ConnectorResultCache(tmp_path / "cache.db")
    conn_before = cache._conn
    assert conn_before is not None
    cache.set("alpha", {"v": 1}, ttl_s=60)
    assert cache.get("alpha") == {"v": 1}
    assert cache._conn is conn_before

    errors: list[Exception] = []

    def _worker(idx: int):
        try:
            for j in range(10):
                cache.set(f"t{idx}-{j}", {"idx": idx, "j": j}, ttl_s=60)
                assert cache.get(f"t{idx}-{j}") == {"idx": idx, "j": j}
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert errors == []
    assert cache._conn is conn_before

    cache.close()
    assert cache._conn is None
    assert cache._db_ready is False


def test_gateway_connection_cap_returns_503_and_keepalive_is_safe():
    server = object.__new__(gateway_mod._GatewayHTTPServer)
    server._conn_semaphore = threading.BoundedSemaphore(1)
    assert server._conn_semaphore.acquire(blocking=False) is True

    sent: list[bytes] = []
    closed: list[object] = []

    class _FakeReq:
        def sendall(self, data: bytes):
            sent.append(data)

    server.shutdown_request = lambda req: closed.append(req)
    req = _FakeReq()
    server.process_request(req, ("127.0.0.1", 12345))
    assert sent and b"503 Service Unavailable" in sent[0]
    assert b"Retry-After: 2" in sent[0]
    assert closed == [req]
    server._conn_semaphore.release()

    # Keepalive helper works on real sockets and tolerates dummy objects
    a, b = socket.socketpair()
    try:
        gateway_mod._enable_tcp_keepalive(a)
    finally:
        a.close()
        b.close()
    gateway_mod._enable_tcp_keepalive(SimpleNamespace())


def test_ssh_setup_emits_keepalive_and_posix_mux(tmp_path):
    ssh_dir = tmp_path / ".ssh"
    ssh_setup.upsert_ssh_host(
        alias="hpc-mux",
        hostname="203.0.113.55",
        user="alice",
        ssh_dir=ssh_dir,
    )
    text = (ssh_dir / "config").read_text("utf-8")
    assert "ConnectTimeout 15" in text
    assert "ServerAliveInterval 30" in text
    assert "ServerAliveCountMax 3" in text
    assert "TCPKeepAlive yes" in text
    if os.name == "posix":
        assert "ControlMaster auto" in text
        assert "ControlPath ~/.ssh/cm-osd-%C" in text
        assert "ControlPersist 60s" in text


def test_store_sets_busy_timeout_unconditionally_in_delete_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI4S_SQLITE_WAL", raising=False)
    store = Store(tmp_path / "data" / "openai4s.db")
    try:
        with store._lock:
            jmode = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
            busy = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert jmode == "delete"
        assert busy == 5000
    finally:
        store.close()
