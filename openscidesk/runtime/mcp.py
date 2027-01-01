"""MCP client supporting ``stdio`` and ``http`` transports (McpPort).

HTTP transport delegates exclusively to an injected :class:`EgressPort`; this
module never imports ``httpx``, ``urllib.request``, or ``http.client``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import signal
import urllib.parse
from collections.abc import Mapping
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from openscidesk.runtime.llm.sse import SseParser
from openscidesk.runtime.ports import CredentialPort, EgressPort, McpServer

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_STDIO_ENV_ALLOWLIST: tuple[str, ...] = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")
_STDERR_TAIL_LINES = 20
_MAX_TOOL_PAGES = 100


class McpError(RuntimeError):
    """Base error raised by :class:`McpClient`."""


class McpProtocolError(McpError):
    """Raised on malformed JSON-RPC responses or server-reported errors."""


class McpTimeoutError(McpError, TimeoutError):
    """Raised when an MCP request or connect handshake times out."""


def _redact(text: str, secret: str | None) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _encode_jsonrpc(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def _extract_http_jsonrpc(
    body: bytes, content_type: str, expected_id: int | None
) -> dict[str, Any] | None:
    text = body.decode("utf-8", errors="replace").strip(" \t\r\n")
    if not text:
        return None
    if "text/event-stream" in content_type.lower():
        parser = SseParser()
        events = parser.feed(body) + parser.finish()
        first_obj: dict[str, Any] | None = None
        for ev in events:
            raw = ev.data.strip(" \t\r\n")
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise McpProtocolError(f"invalid SSE JSON-RPC frame: {exc}") from None
            if not isinstance(obj, dict):
                continue
            if first_obj is None:
                first_obj = obj
            if expected_id is not None:
                if "id" in obj and obj.get("id") == expected_id:
                    return obj
            else:
                return obj
        if expected_id is not None:
            raise McpProtocolError(
                f"no SSE JSON-RPC response matching request id {expected_id!r}"
            )
        return first_obj
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise McpProtocolError(f"invalid JSON-RPC HTTP response: {exc}") from None
    if isinstance(parsed, list) and expected_id is not None:
        for item in parsed:
            if isinstance(item, dict) and "id" in item and item.get("id") == expected_id:
                return item
        raise McpProtocolError(
            f"no JSON-RPC batch response matching request id {expected_id!r}"
        )
    if not isinstance(parsed, dict):
        raise McpProtocolError("JSON-RPC response must be a JSON object")
    if expected_id is not None and ("id" not in parsed or parsed.get("id") != expected_id):
        raise McpProtocolError(
            f"JSON-RPC response id mismatch: expected {expected_id!r}, got {parsed.get('id')!r}"
        )
    return parsed


def _header_get(headers: dict[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return ""


async def _terminate_process_group(
    proc: asyncio.subprocess.Process, grace_s: float
) -> None:
    if proc.stdin is not None:
        try:
            proc.stdin.close()
        except OSError:
            pass
    if proc.returncode is not None:
        return
    pgid: int | None = None
    if os.name == "posix":
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None

    def _signal(sig: signal.Signals) -> None:
        if pgid is not None and os.name == "posix":
            try:
                os.killpg(pgid, sig)
                return
            except OSError:
                pass
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass

    _signal(signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), timeout=max(0.05, grace_s))
        return
    except asyncio.TimeoutError:
        pass
    _signal(signal.SIGKILL)
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except asyncio.TimeoutError:
        pass


@dataclass
class _ServerSession:
    server: McpServer
    secret: str | None = None
    status: str = "closed"
    next_id: int = 1
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    proc: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[None] | None = None
    stderr_tail: deque[str] = field(
        default_factory=lambda: deque(maxlen=_STDERR_TAIL_LINES)
    )
    http_session_id: str | None = None

    def allocate_id(self) -> int:
        req_id = self.next_id
        self.next_id += 1
        return req_id


class McpClient:
    """Async MCP client over ``stdio`` subprocesses and ``EgressPort`` HTTP."""

    def __init__(
        self,
        *,
        egress: EgressPort | None = None,
        credentials: CredentialPort | None = None,
        connect_timeout_s: float = 15.0,
        protocol_version: str = "2024-11-05",
        client_name: str = "openscidesk",
        client_version: str = "1.0.0",
        max_response_bytes: int = 10_000_000,
        kill_grace_s: float = 0.5,
        server_env: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self._egress = egress
        self._credentials = credentials
        self._connect_timeout_s = connect_timeout_s
        self._protocol_version = protocol_version
        self._client_name = client_name
        self._client_version = client_version
        self._max_response_bytes = max_response_bytes
        self._kill_grace_s = kill_grace_s
        self._server_env: dict[str, dict[str, str]] = {
            name: dict(env_map) for name, env_map in (server_env or {}).items()
        }
        self._sessions: dict[str, _ServerSession] = {}

    def __repr__(self) -> str:
        return f"McpClient(servers={sorted(self._sessions.keys())!r})"

    def _resolve_secret(self, server: McpServer) -> str | None:
        if not server.credential:
            return None
        if self._credentials is None:
            raise McpError(
                f"MCP server {server.name!r} requires credential {server.credential!r}, "
                "but no CredentialPort is configured"
            )
        secret = self._credentials.get(server.credential)
        if not secret:
            raise McpError(
                f"missing credential {server.credential!r} for MCP server {server.name!r}"
            )
        return secret

    async def _drain_stderr(self, session: _ServerSession) -> None:
        proc = session.proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                session.stderr_tail.append(_redact(line, session.secret))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - draining stderr must not crash loop
            return

    async def _teardown_stdio(self, session: _ServerSession) -> None:
        proc = session.proc
        stderr_task = session.stderr_task
        session.proc = None
        session.stderr_task = None
        if proc is not None:
            await _terminate_process_group(proc, self._kill_grace_s)
        if stderr_task is not None:
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _stdio_send_notification(
        self, session: _ServerSession, method: str, params: dict[str, Any] | None = None
    ) -> None:
        proc = session.proc
        if proc is None or proc.stdin is None:
            raise McpError(f"MCP stdio server {session.server.name!r} is not running")
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        proc.stdin.write(_encode_jsonrpc(msg))
        await proc.stdin.drain()

    async def _stdio_request_unlocked(
        self,
        session: _ServerSession,
        method: str,
        params: dict[str, Any],
        timeout_s: float,
    ) -> dict[str, Any]:
        proc = session.proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            raise McpError(f"MCP stdio server {session.server.name!r} is not running")
        req_id = session.allocate_id()
        payload = _encode_jsonrpc(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )

        async def _exchange() -> dict[str, Any]:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(payload)
            await proc.stdin.drain()
            while True:
                line = await proc.stdout.readline()
                if not line:
                    stderr_hint = (
                        f" ({session.stderr_tail[-1]})" if session.stderr_tail else ""
                    )
                    raise McpProtocolError(
                        f"MCP stdio server {session.server.name!r} closed stdout"
                        f"{stderr_hint}"
                    )
                text = line.decode("utf-8", errors="replace").strip(" \t\r\n")
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise McpProtocolError(
                        f"invalid JSON-RPC line from {session.server.name!r}: {exc}"
                    ) from None
                if not isinstance(obj, dict):
                    continue
                if "id" not in obj or obj.get("id") != req_id:
                    continue
                return obj

        try:
            response = await asyncio.wait_for(_exchange(), timeout=timeout_s)
        except asyncio.TimeoutError:
            session.status = "error"
            await self._teardown_stdio(session)
            raise McpTimeoutError(
                f"MCP stdio server {session.server.name!r} timed out on {method!r}"
            ) from None
        except McpProtocolError:
            if proc.returncode is not None or proc.stdout.at_eof():
                session.status = "error"
                await self._teardown_stdio(session)
            raise
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            session.status = "error"
            await self._teardown_stdio(session)
            raise McpError(
                f"MCP stdio server {session.server.name!r} I/O error: "
                f"{_redact(str(exc), session.secret)}"
            ) from None
        return self._unwrap_result(session, response)

    async def _http_post(
        self,
        session: _ServerSession,
        method: str,
        params: dict[str, Any] | None,
        *,
        timeout_s: float,
        expect_response: bool = True,
    ) -> dict[str, Any]:
        if self._egress is None:
            raise McpError("http MCP transport requires an EgressPort")
        parsed = urllib.parse.urlsplit(session.server.target)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise McpError(f"invalid HTTP MCP target URL for {session.server.name!r}")
        req_id: int | None = session.allocate_id() if expect_response else None
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if req_id is not None:
            msg["id"] = req_id
        if params is not None:
            msg["params"] = params
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if session.secret:
            headers["Authorization"] = f"Bearer {session.secret}"
        if session.http_session_id:
            headers["Mcp-Session-Id"] = session.http_session_id
        body = json.dumps(msg, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        try:
            reply = await asyncio.wait_for(
                self._egress.fetch(
                    "POST",
                    session.server.target,
                    purpose=f"mcp:{session.server.name}:{method}",
                    headers=headers,
                    body=body,
                    max_bytes=self._max_response_bytes,
                    timeout_s=timeout_s,
                ),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            session.status = "error"
            raise McpTimeoutError(
                f"MCP HTTP server {session.server.name!r} timed out on {method!r}"
            ) from None
        except McpError:
            raise
        except Exception as exc:
            session.status = "error"
            raise McpError(
                f"MCP HTTP request failed for {session.server.name!r}: "
                f"{_redact(str(exc), session.secret)}"
            ) from None

        new_session_id = _header_get(reply.headers, "mcp-session-id")
        if new_session_id:
            session.http_session_id = new_session_id

        if reply.status >= 400:
            session.status = "error"
            raise McpError(
                f"MCP HTTP server {session.server.name!r} returned status {reply.status}"
            )
        if not expect_response:
            return {}
        content_type = _header_get(reply.headers, "content-type")
        parsed_resp = _extract_http_jsonrpc(reply.body, content_type, req_id)
        if parsed_resp is None:
            raise McpProtocolError(
                f"MCP HTTP server {session.server.name!r} returned empty response"
            )
        return self._unwrap_result(session, parsed_resp)

    @staticmethod
    def _unwrap_result(
        session: _ServerSession, response: dict[str, Any]
    ) -> dict[str, Any]:
        if "error" in response and response["error"] is not None:
            err = response["error"]
            if isinstance(err, dict):
                code = err.get("code", "unknown")
                message = _redact(str(err.get("message", "unknown error")), session.secret)
            else:
                code = "unknown"
                message = _redact(str(err), session.secret)
            raise McpProtocolError(
                f"MCP error from {session.server.name!r} (code={code}): {message}"
            )
        result = response.get("result")
        if result is None:
            return {}
        if not isinstance(result, dict):
            return {"value": result}
        return result

    def _build_stdio_env(self, server: McpServer, secret: str | None) -> dict[str, str]:
        """Build a minimal allowlisted environment for stdio MCP child processes."""
        env = {k: os.environ[k] for k in _STDIO_ENV_ALLOWLIST if k in os.environ}
        for source in (self._server_env.get(server.name, {}), getattr(server, "env", None) or {}):
            for k, v in source.items():
                if isinstance(k, str) and _ENV_NAME_RE.fullmatch(k) and isinstance(v, str):
                    env[k] = v
        if secret and server.credential and _ENV_NAME_RE.fullmatch(server.credential):
            env[server.credential] = secret
        return env

    def _init_params(self) -> dict[str, Any]:
        return {
            "protocolVersion": self._protocol_version,
            "capabilities": {},
            "clientInfo": {
                "name": self._client_name,
                "version": self._client_version,
            },
        }

    async def _handshake_session(self, session: _ServerSession) -> None:
        server = session.server
        init_params = self._init_params()
        if server.transport == "stdio":
            argv = shlex.split(server.target)
            if not argv:
                raise McpError(f"empty stdio command for MCP server {server.name!r}")
            env = self._build_stdio_env(server, session.secret)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                start_new_session=(os.name == "posix"),
                limit=self._max_response_bytes,
            )
            session.proc = proc
            session.stderr_task = asyncio.create_task(self._drain_stderr(session))
            await self._stdio_request_unlocked(
                session, "initialize", init_params, self._connect_timeout_s
            )
            await self._stdio_send_notification(session, "notifications/initialized")
        elif server.transport == "http":
            session.http_session_id = None
            await self._http_post(
                session,
                "initialize",
                init_params,
                timeout_s=self._connect_timeout_s,
                expect_response=True,
            )
            await self._http_post(
                session,
                "notifications/initialized",
                None,
                timeout_s=self._connect_timeout_s,
                expect_response=False,
            )
        else:
            raise McpError(f"unsupported MCP transport: {server.transport!r}")

    async def _list_all_tools_unlocked(self, session: _ServerSession) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        for _ in range(_MAX_TOOL_PAGES):
            params: dict[str, Any] = {"cursor": cursor} if cursor is not None else {}
            if session.server.transport == "stdio":
                page = await self._stdio_request_unlocked(
                    session, "tools/list", params, self._connect_timeout_s
                )
            else:
                page = await self._http_post(
                    session,
                    "tools/list",
                    params,
                    timeout_s=self._connect_timeout_s,
                    expect_response=True,
                )
            raw_tools = page.get("tools", [])
            if not isinstance(raw_tools, list):
                raise McpProtocolError(
                    f"MCP server {session.server.name!r} returned non-list tools payload"
                )
            tools.extend(item for item in raw_tools if isinstance(item, dict))
            next_cursor = page.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return tools

    async def _reconnect_session_unlocked(self, session: _ServerSession) -> None:
        await self._teardown_stdio(session)
        session.http_session_id = None
        session.status = "connecting"
        session.secret = self._resolve_secret(session.server)
        try:
            await self._handshake_session(session)
        except BaseException:
            session.status = "error"
            await self._teardown_stdio(session)
            raise
        session.status = "connected"

    async def connect(self, server: McpServer) -> list[dict[str, Any]]:
        """Connect to *server*, perform MCP initialization, and return its tool list."""
        if not server.name or not server.name.strip():
            raise ValueError("MCP server name must not be empty")
        if server.name in self._sessions:
            await self.close(server.name)

        secret = self._resolve_secret(server)
        session = _ServerSession(server=server, secret=secret, status="connecting")
        self._sessions[server.name] = session
        try:
            async with session.lock:
                await self._handshake_session(session)
                tools = await self._list_all_tools_unlocked(session)
        except BaseException:
            session.status = "error"
            await self._teardown_stdio(session)
            raise

        session.status = "connected"
        return tools

    async def call(
        self, server: str, tool: str, args: dict[str, Any], timeout_s: float
    ) -> dict[str, Any]:
        """Invoke *tool* on *server*, transparently reconnecting after timeout/drop."""
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        session = self._sessions.get(server)
        if session is None or session.status == "closed":
            raise McpError(f"MCP server {server!r} is not connected")
        params = {"name": tool, "arguments": args}
        if session.server.transport == "stdio":
            async with session.lock:
                if (
                    session.status != "connected"
                    or session.proc is None
                    or session.proc.returncode is not None
                ):
                    await self._reconnect_session_unlocked(session)
                return await self._stdio_request_unlocked(
                    session, "tools/call", params, timeout_s
                )
        if session.status != "connected":
            async with session.lock:
                if session.status != "connected":
                    await self._reconnect_session_unlocked(session)
        return await self._http_post(
            session, "tools/call", params, timeout_s=timeout_s, expect_response=True
        )

    def status(self) -> dict[str, str]:
        """Return a snapshot mapping server names to connection states."""
        return {name: sess.status for name, sess in self._sessions.items()}

    async def close(self, server: str) -> None:
        """Close *server* cleanly (idempotent)."""
        session = self._sessions.get(server)
        if session is None:
            return
        await self._teardown_stdio(session)
        session.http_session_id = None
        session.status = "closed"

    async def close_all(self) -> None:
        """Close all registered MCP servers."""
        for name in list(self._sessions.keys()):
            await self.close(name)

    async def __aenter__(self) -> McpClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close_all()
