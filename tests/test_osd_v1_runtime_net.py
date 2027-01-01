"""Offline unit tests for OpenSciDesk v1.0 runtime net modules (Wave 3A)."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import stat
import sys
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from openscidesk.runtime.credentials import CredentialStoreError, FileCredentialStore
from openscidesk.runtime.egress import (
    EgressBlockedError,
    EgressClient,
    EgressRedirectError,
    EgressTooLargeError,
)
from openscidesk.runtime.mcp import (
    McpClient,
    McpError,
    McpProtocolError,
    McpTimeoutError,
)
from openscidesk.runtime.ports import McpServer

PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_2 = "93.184.216.35"


async def _public_resolver(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _make_mock_egress(
    handler: Any,
    *,
    resolver: Any = _public_resolver,
    **kwargs: Any,
) -> EgressClient:
    transport = httpx.MockTransport(handler)
    return EgressClient(transport=transport, resolver=resolver, **kwargs)


# ---------------------------------------------------------------------------
# EgressClient: SSRF, DNS-rebinding, redirects, policy, streaming, cancel
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file.txt",
        "gopher://127.0.0.1:70/",
        "javascript:alert(1)",
        "http://127.0.0.1/secret",
        "http://127.1/secret",
        "http://0x7f000001/secret",
        "http://2130706433/secret",
        "http://0.0.0.0/",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.170.2/v2/credentials",
        "http://100.100.100.200/latest/meta-data/",
        "http://224.0.0.1/",
        "http://240.0.0.1/",
        "http://[::1]/",
        "http://[::]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[fc00::1]/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://[fe80::1]/",
        "http://[ff02::1]/",
        "http://localhost/admin",
        "http://sub.localhost/admin",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://metadata.goog/",
    ],
)
def test_egress_blocks_ssrf_and_bad_schemes(url: str) -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="should-not-happen")

    async def run() -> None:
        async with _make_mock_egress(handler) as client:
            with pytest.raises(EgressBlockedError):
                await client.fetch("GET", url, purpose="ssrf-test")

    asyncio.run(run())
    assert not called


def test_egress_blocks_dns_rebinding_on_redirect_and_initial() -> None:
    calls: dict[str, int] = {}

    async def rebinding_resolver(host: str, port: int) -> list[str]:
        calls[host] = calls.get(host, 0) + 1
        if host == "evil-initial.example":
            return ["169.254.169.254"]
        if host == "rebind.example":
            return [PUBLIC_IP] if calls[host] == 1 else ["10.20.30.40"]
        return [PUBLIC_IP]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "rebind.example":
            return httpx.Response(
                302, headers={"Location": "https://rebind.example/step2"}
            )
        return httpx.Response(200, text="ok")

    async def run() -> None:
        async with _make_mock_egress(handler, resolver=rebinding_resolver) as client:
            with pytest.raises(EgressBlockedError):
                await client.fetch(
                    "GET", "https://evil-initial.example/x", purpose="rebind"
                )
            with pytest.raises(EgressBlockedError):
                await client.fetch("GET", "https://rebind.example/step1", purpose="rebind")

    asyncio.run(run())


def test_egress_blocks_redirect_to_private_ip_and_enforces_max_redirects() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/to-meta":
            return httpx.Response(
                302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}
            )
        if path == "/to-file":
            return httpx.Response(302, headers={"Location": "file:///etc/passwd"})
        if path.startswith("/loop/"):
            n = int(path.rsplit("/", 1)[-1])
            return httpx.Response(302, headers={"Location": f"/loop/{n + 1}"})
        return httpx.Response(200, text="ok")

    async def run() -> None:
        async with _make_mock_egress(handler, max_redirects=2) as client:
            with pytest.raises(EgressBlockedError):
                await client.fetch("GET", "https://example.org/to-meta", purpose="redir")
            with pytest.raises(EgressBlockedError):
                await client.fetch("GET", "https://example.org/to-file", purpose="redir")
            with pytest.raises(EgressRedirectError):
                await client.fetch("GET", "https://example.org/loop/0", purpose="redir")

    asyncio.run(run())


def test_egress_redirect_strips_sensitive_headers_and_rewrites_post_303() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "origin-a.example":
            return httpx.Response(
                303, headers={"Location": "https://origin-b.example/done"}
            )
        return httpx.Response(200, text="final")

    async def run() -> None:
        async with _make_mock_egress(handler) as client:
            reply = await client.fetch(
                "POST",
                "https://origin-a.example/start",
                purpose="redir",
                headers={
                    "Authorization": "Bearer placeholder-auth",
                    "Cookie": "sid=abc",
                    "Content-Type": "application/json",
                },
                body=b'{"a":1}',
            )
            assert reply.status == 200
            assert reply.body == b"final"
            assert reply.url == "https://origin-b.example/done"

    asyncio.run(run())
    assert len(seen) == 2
    assert seen[1].method == "GET"
    assert "authorization" not in seen[1].headers
    assert "cookie" not in seen[1].headers
    assert "content-type" not in seen[1].headers


def test_egress_pin_resolved_ip_sets_host_and_sni() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, text="pinned")

    async def run() -> None:
        async with _make_mock_egress(handler, pin_resolved_ip=True) as client:
            reply = await client.fetch(
                "GET", "https://api.example.org/v1/data", purpose="pin"
            )
            assert reply.body == b"pinned"
            assert reply.url == "https://api.example.org/v1/data"

    asyncio.run(run())
    req = captured[0]
    assert req.url.host == PUBLIC_IP
    assert req.headers["host"] == "api.example.org"
    assert req.extensions["sni_hostname"] == "api.example.org"


def test_egress_allowed_domain_boundaries_and_proxy_url() -> None:
    client = EgressClient(
        allowed_domains=["ncbi.nlm.nih.gov"],
        project_policies={"proj-a": ["uniprot.org"]},
        allowed_methods=["GET", "POST"],
        proxy_base_url="http://127.0.0.1:9000/egress/",
    )
    assert client.allowed("default", "ncbi.nlm.nih.gov", "GET")
    assert client.allowed("default", "eutils.ncbi.nlm.nih.gov", "post")
    assert not client.allowed("default", "evilncbi.nlm.nih.gov", "GET")
    assert not client.allowed("default", "uniprot.org", "GET")
    assert not client.allowed("default", "ncbi.nlm.nih.gov", "DELETE")
    assert not client.allowed("default", "127.0.0.1", "GET")
    assert client.allowed("proj-a", "rest.uniprot.org", "GET")
    assert not client.allowed("proj-a", "ncbi.nlm.nih.gov", "GET")
    assert client.proxy_url("sbx 1/2") == "http://127.0.0.1:9000/egress/sbx%201%2F2"


def test_egress_max_bytes_enforcement() -> None:
    class _ChunkedStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                yield chunk

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cl-big":
            return httpx.Response(
                200, headers={"Content-Length": "100"}, content=b"x" * 10
            )
        if request.url.path == "/stream-big":
            return httpx.Response(
                200, stream=_ChunkedStream([b"a" * 6, b"b" * 6])
            )
        return httpx.Response(200, stream=_ChunkedStream([b"12345", b"67890"]))

    async def run() -> None:
        async with _make_mock_egress(handler) as client:
            with pytest.raises(EgressTooLargeError):
                await client.fetch(
                    "GET", "https://example.org/cl-big", purpose="cap", max_bytes=50
                )
            with pytest.raises(EgressTooLargeError):
                await client.fetch(
                    "GET", "https://example.org/stream-big", purpose="cap", max_bytes=10
                )
            with pytest.raises(EgressTooLargeError):
                async for _ in client.stream_bytes(
                    "GET", "https://example.org/stream-big", purpose="cap", max_bytes=10
                ):
                    pass
            ok = await client.fetch(
                "GET", "https://example.org/exact", purpose="cap", max_bytes=10
            )
            assert ok.body == b"1234567890"

    asyncio.run(run())


def test_egress_stream_lines_sse_and_fast_cancel() -> None:
    closed = asyncio.Event()

    class _SseStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            # Split multi-byte UTF-8 and CRLF across chunks.
            em = "α".encode("utf-8")
            yield b"data: " + em[:1]
            yield em[1:] + b"\r"
            yield b"\n\ndata: two\n"

    class _HangingStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"data: first\n"
            await asyncio.sleep(30)

        async def aclose(self) -> None:
            closed.set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sse":
            return httpx.Response(200, stream=_SseStream())
        return httpx.Response(200, stream=_HangingStream())

    async def run() -> None:
        async with _make_mock_egress(handler) as client:
            lines = [
                line
                async for line in client.stream_lines(
                    "GET", "https://example.org/sse", purpose="sse"
                )
            ]
            assert lines == ["data: α", "", "data: two"]

            got: list[str] = []

            async def consume() -> None:
                async for line in client.stream_lines(
                    "GET", "https://example.org/hang", purpose="cancel"
                ):
                    got.append(line)

            task = asyncio.create_task(consume())
            for _ in range(50):
                if got:
                    break
                await asyncio.sleep(0.002)
            assert got == ["data: first"]
            t0 = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            elapsed = time.monotonic() - t0
            assert elapsed < 0.1, f"stream cancel took {elapsed:.3f}s"
            assert closed.is_set()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# FileCredentialStore: 0600, atomic, validation, redaction, concurrency
# ---------------------------------------------------------------------------
def test_credential_store_crud_mode_and_atomic(tmp_path: Path) -> None:
    cred_dir = tmp_path / "secure"
    cred_file = cred_dir / "creds.json"
    store = FileCredentialStore(cred_file)
    secret = "top-secret-value-xyz-987654321"

    assert store.names() == []
    assert store.get("API_TOKEN") is None

    store.put("API_TOKEN", secret)
    store.put("service.key", "another-opaque-value-456")
    assert store.names() == ["API_TOKEN", "service.key"]
    assert store.get("API_TOKEN") == secret

    assert stat.S_IMODE(cred_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(cred_file.stat().st_mode) == 0o600
    leftovers = list(cred_dir.glob("*.tmp"))
    assert leftovers == []

    # Secret never appears in repr/str.
    assert secret not in repr(store)
    assert secret not in str(store)

    store.delete("API_TOKEN")
    assert store.get("API_TOKEN") is None
    store.delete("API_TOKEN")  # idempotent
    assert store.names() == ["service.key"]


@pytest.mark.parametrize(
    "bad_name",
    ["", " ", "bad name", "../etc", ".hidden", "a..b", "a/b", "x" * 129, "-lead"],
)
def test_credential_store_rejects_invalid_names_and_empty_secret(
    tmp_path: Path, bad_name: str
) -> None:
    store = FileCredentialStore(tmp_path / "creds.json")
    with pytest.raises(ValueError):
        store.put(bad_name, "non-empty-val")
    with pytest.raises(ValueError):
        store.get(bad_name)
    with pytest.raises(ValueError):
        store.delete(bad_name)
    with pytest.raises(ValueError):
        store.put("VALID_NAME", "")


def test_credential_store_refuses_symlink_and_redacts_corrupt_json(
    tmp_path: Path,
) -> None:
    target = tmp_path / "real.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    sym_store = FileCredentialStore(link)
    with pytest.raises(CredentialStoreError):
        sym_store.put("VALID", "secret-val")

    corrupt = tmp_path / "corrupt.json"
    secret = "must-not-leak-999888777"
    corrupt.write_text(f'{{"API_KEY": "{secret}', encoding="utf-8")
    bad_store = FileCredentialStore(corrupt)
    assert secret not in repr(bad_store)
    with pytest.raises(CredentialStoreError) as exc_info:
        bad_store.get("API_KEY")
    assert secret not in str(exc_info.value)


def test_credential_store_thread_safety(tmp_path: Path) -> None:
    store = FileCredentialStore(tmp_path / "concurrent.json")
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            for j in range(10):
                key = f"KEY_{idx}_{j}"
                store.put(key, f"val-{idx}-{j}")
                assert store.get(key) == f"val-{idx}-{j}"
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(store.names()) == 40
    assert stat.S_IMODE((tmp_path / "concurrent.json").stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# McpClient: stdio roundtrip, timeout process-group kill, HTTP via EgressPort
# ---------------------------------------------------------------------------
_FAKE_STDIO_SERVER = r"""
import json, os, subprocess, sys, time

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "notifications/initialized":
        continue
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "0.1"},
            },
        }
    elif method == "tools/list":
        # Emit an unsolicited notification first to test filtering.
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/log", "params": {"m": "hi"}}) + "\n")
        sys.stdout.flush()
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": [{"name": "echo", "description": "echoes args"}]},
        }
    elif method == "tools/call":
        name = msg["params"]["name"]
        args = msg["params"].get("arguments", {})
        if name == "echo":
            resp = {"jsonrpc": "2.0", "id": req_id, "result": {"echo": args, "has_token": bool(os.environ.get("MCP_TEST_TOKEN"))}}
        elif name == "fail_leak":
            tok = os.environ.get("MCP_TEST_TOKEN", "")
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": f"bad token {tok}"}}
        elif name == "hang":
            pid_file = args["pid_file"]
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            with open(pid_file, "w", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()} {child.pid}\n")
            time.sleep(60)
            continue
        else:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown tool"}}
    else:
        resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown method"}}
    sys.stdout.write(json.dumps(resp) + "\n")
    sys.stdout.flush()
"""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_mcp_stdio_roundtrip_and_redaction(tmp_path: Path) -> None:
    script = tmp_path / "fake_mcp.py"
    script.write_text(_FAKE_STDIO_SERVER, encoding="utf-8")
    creds = FileCredentialStore(tmp_path / "creds.json")
    secret = "mcp-secret-value-abcdef"
    creds.put("MCP_TEST_TOKEN", secret)

    async def run() -> None:
        async with McpClient(credentials=creds) as client:
            server = McpServer(
                name="local",
                transport="stdio",
                target=f"{sys.executable} {script}",
                credential="MCP_TEST_TOKEN",
            )
            tools = await client.connect(server)
            assert tools == [{"name": "echo", "description": "echoes args"}]
            assert client.status() == {"local": "connected"}

            res = await client.call("local", "echo", {"x": 42}, timeout_s=5.0)
            assert res == {"echo": {"x": 42}, "has_token": True}

            with pytest.raises(McpProtocolError) as exc_info:
                await client.call("local", "fail_leak", {}, timeout_s=5.0)
            assert secret not in str(exc_info.value)
            assert "[REDACTED]" in str(exc_info.value)

            await client.close("local")
            assert client.status() == {"local": "closed"}

    asyncio.run(run())


def test_mcp_stdio_timeout_kills_process_group(tmp_path: Path) -> None:
    script = tmp_path / "fake_mcp.py"
    script.write_text(_FAKE_STDIO_SERVER, encoding="utf-8")
    pid_file = tmp_path / "pids.txt"

    async def run() -> None:
        async with McpClient(kill_grace_s=0.1) as client:
            server = McpServer(
                name="hangsrv",
                transport="stdio",
                target=f"{sys.executable} {script}",
            )
            await client.connect(server)
            with pytest.raises(McpTimeoutError):
                await client.call(
                    "hangsrv", "hang", {"pid_file": str(pid_file)}, timeout_s=0.4
                )
            assert client.status()["hangsrv"] == "error"

    asyncio.run(run())
    assert pid_file.is_file()
    parent_pid, child_pid = (int(x) for x in pid_file.read_text("utf-8").split())
    # Give OS a tiny moment to reap zombie/process group.
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline and (_pid_alive(parent_pid) or _pid_alive(child_pid)):
        time.sleep(0.05)
    assert not _pid_alive(parent_pid), f"parent pid {parent_pid} still alive"
    assert not _pid_alive(child_pid), f"child pid {child_pid} still alive"


def test_mcp_http_delegates_to_egress_json_and_sse(tmp_path: Path) -> None:
    creds = FileCredentialStore(tmp_path / "creds.json")
    secret = "http-mcp-secret-112233"
    creds.put("HTTP_MCP_TOKEN", secret)
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {secret}"
        msg = json.loads(request.content.decode("utf-8"))
        seen.append({"msg": msg, "session": request.headers.get("mcp-session-id")})
        method = msg["method"]
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sess-99", "Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": msg["id"], "result": {"capabilities": {}}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            sse_body = (
                "event: message\n"
                f'data: {json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [{"name": "ping"}]}})}\n\n'
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=sse_body.encode("utf-8"),
            )
        if method == "tools/call":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": msg["id"], "result": {"pong": True}},
            )
        return httpx.Response(404)

    async def run() -> None:
        async with _make_mock_egress(handler) as egress:
            async with McpClient(egress=egress, credentials=creds) as client:
                server = McpServer(
                    name="remote",
                    transport="http",
                    target="https://mcp.example.org/rpc",
                    credential="HTTP_MCP_TOKEN",
                )
                tools = await client.connect(server)
                assert tools == [{"name": "ping"}]
                assert client.status() == {"remote": "connected"}
                res = await client.call("remote", "ping", {}, timeout_s=5.0)
                assert res == {"pong": True}
                await client.close("remote")
                assert client.status() == {"remote": "closed"}

    asyncio.run(run())
    assert seen[1]["session"] == "sess-99"
    assert seen[2]["session"] == "sess-99"
    assert seen[3]["session"] == "sess-99"


def test_mcp_http_requires_egress_and_blocks_private_targets() -> None:
    async def run() -> None:
        client = McpClient()
        with pytest.raises(McpError):
            await client.connect(
                McpServer(name="x", transport="http", target="https://example.org/rpc")
            )
        async with _make_mock_egress(lambda r: httpx.Response(200)) as egress:
            c2 = McpClient(egress=egress)
            with pytest.raises(McpError):
                await c2.connect(
                    McpServer(name="priv", transport="http", target="http://127.0.0.1/rpc")
                )

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Module import isolation sanity check
# ---------------------------------------------------------------------------
def test_runtime_net_import_isolation() -> None:
    root = Path(__file__).resolve().parents[1] / "openscidesk" / "runtime"

    def imported_tops(filename: str) -> set[str]:
        tree = ast.parse((root / filename).read_text("utf-8"))
        out: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    out.add(a.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                out.add(node.module)
        return out

    egress_mods = imported_tops("egress.py")
    assert "httpx" in egress_mods and "truststore" in egress_mods
    assert not any(m.startswith(("openai4s", "sqlite3")) for m in egress_mods)

    for other in ("credentials.py", "mcp.py"):
        mods = imported_tops(other)
        forbidden = {"httpx", "truststore", "urllib.request", "http.client", "sqlite3", "openai4s"}
        assert not any(m == f or m.startswith(f + ".") for m in mods for f in forbidden)
