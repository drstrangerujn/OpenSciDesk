"""Zero-openai4s MCP client compatibility, secret-ref parsing, and redaction."""

from __future__ import annotations

import asyncio
import concurrent.futures
import shlex
import threading
from collections.abc import Coroutine, Mapping
from typing import Any, TypeVar

from openscidesk.runtime.egress import EgressClient
from openscidesk.runtime.mcp import McpClient
from openscidesk.runtime.ports import McpServer

_T = TypeVar("_T")

_REF_V1_PREFIX = "secret://v1/"
_REF_V2_PREFIX = "secret://v2/"
_SAFE_PART_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
)


class SecretRefError(RuntimeError):
    """Raised when a secret reference string is malformed."""


def is_ref(value: object) -> bool:
    """Return True when *value* looks like an opaque secret-broker reference."""
    return isinstance(value, str) and value.startswith((_REF_V1_PREFIX, _REF_V2_PREFIX))


def _sanitize_namespace(namespace: str) -> str:
    text = str(namespace or "").strip().lower()
    if len(text) != 32 or any(ch not in "0123456789abcdef" for ch in text):
        raise SecretRefError("secret namespace is invalid")
    return text


def _sanitize_part(part: str, label: str) -> str:
    text = str(part or "").strip()
    if not text:
        raise SecretRefError(f"secret {label} must not be empty")
    bad = set(text) - _SAFE_PART_CHARS
    if bad:
        raise SecretRefError(
            f"secret {label} {text!r} contains unsupported characters"
        )
    return text


def parse_ref(ref: str) -> tuple[int, str | None, str, str]:
    """Return ``(version, namespace, scope, name)`` for a v1/v2 secret ref."""
    if not isinstance(ref, str):
        raise SecretRefError(f"not a secret reference: {ref!r}")
    if ref.startswith(_REF_V2_PREFIX):
        parts = ref[len(_REF_V2_PREFIX) :].split("/")
        if len(parts) != 3:
            raise SecretRefError(f"malformed secret reference: {ref!r}")
        namespace, scope, name = parts
        return (
            2,
            _sanitize_namespace(namespace),
            _sanitize_part(scope, "scope"),
            _sanitize_part(name, "name"),
        )
    if ref.startswith(_REF_V1_PREFIX):
        parts = ref[len(_REF_V1_PREFIX) :].split("/")
        if len(parts) != 2:
            raise SecretRefError(f"malformed secret reference: {ref!r}")
        scope, name = parts
        return 1, None, _sanitize_part(scope, "scope"), _sanitize_part(name, "name")
    raise SecretRefError(f"not a secret reference: {ref!r}")


def redact_reflected_secret(value: Any, secret: str) -> Any:
    """Recursively scrub one reflected secret without dropping key collisions."""
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, (list, tuple)):
        return [redact_reflected_secret(item, secret) for item in value]
    if isinstance(value, Mapping):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            text = str(key).replace(secret, "[REDACTED]")
            candidate = text
            suffix = 2
            while candidate in safe:
                candidate = f"{text}#{suffix}"
                suffix += 1
            safe[candidate] = redact_reflected_secret(item, secret)
        return safe
    return value


def _run_sync(coro: Coroutine[Any, Any, _T]) -> _T:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class MCPManager:
    """Minimal synchronous compat wrapper over ``openscidesk.runtime.mcp.McpClient``."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._disconnected: list[str] = []

    def disconnect(self, connector_id: str, cache_scope: str | None = None) -> None:
        del cache_scope
        with self._lock:
            self._disconnected.append(str(connector_id))
            if len(self._disconnected) > 128:
                del self._disconnected[:-128]

    def probe(self, config: Mapping[str, Any]) -> dict[str, Any]:
        """Connect fresh via ``McpClient``, list tools, close, and return ``{ok, tools|error}``."""
        transport = str(config.get("transport") or "stdio").strip().lower()
        name = str(config.get("id") or config.get("name") or "probe")
        timeout_raw = config.get("timeout")
        try:
            timeout_s = max(1.0, min(600.0, float(timeout_raw))) if timeout_raw is not None else 30.0
        except (TypeError, ValueError):
            timeout_s = 30.0

        async def _do_probe() -> list[dict[str, Any]]:
            if transport in {"streamable_http", "http", "sse"}:
                url = str(config.get("url") or "").strip()
                if not url:
                    raise ValueError("HTTP MCP server requires a url")
                server = McpServer(name=name, transport="http", target=url)
                async with EgressClient(max_redirects=0) as egress:
                    async with McpClient(
                        egress=egress, connect_timeout_s=timeout_s
                    ) as client:
                        return await client.connect(server)
            raw_cmd = config.get("command")
            if isinstance(raw_cmd, list):
                argv = [str(part) for part in raw_cmd if str(part)]
            elif isinstance(raw_cmd, str):
                argv = shlex.split(raw_cmd)
            else:
                argv = []
            args = config.get("args")
            if isinstance(args, list):
                argv.extend(str(part) for part in args)
            if not argv:
                raise ValueError("stdio MCP server requires a command")
            env_map = {
                str(k): str(v)
                for k, v in (config.get("env") or {}).items()
                if isinstance(k, str) and v is not None
            }
            server = McpServer(
                name=name,
                transport="stdio",
                target=shlex.join(argv),
                env=env_map,
            )
            async with McpClient(connect_timeout_s=timeout_s) as client:
                return await client.connect(server)

        try:
            tools = _run_sync(_do_probe())
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        allowed = config.get("enabled_tools")
        if allowed is not None:
            tools = [item for item in tools if item.get("name") in allowed]
        return {"ok": True, "tools": tools}


_MANAGER: MCPManager | None = None
_MANAGER_LOCK = threading.Lock()


def manager() -> MCPManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = MCPManager()
        return _MANAGER


__all__ = [
    "MCPManager",
    "SecretRefError",
    "is_ref",
    "manager",
    "parse_ref",
    "redact_reflected_secret",
]
