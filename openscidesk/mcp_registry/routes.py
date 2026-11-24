"""Dynamic HTTP routes for the visual MCP registry."""

from __future__ import annotations

import re
from typing import Any, Mapping

from .manager import MCPRegistryError, MCPRegistryManager

__all__ = ["handle"]

_SERVER = re.compile(r"/servers/([^/]+)")
_PROBE = re.compile(r"/servers/([^/]+)/probe")


def _json(handler: Any, payload: Any, status: int = 200) -> None:
    handler._json(payload, status)


def _error(handler: Any, error: MCPRegistryError) -> None:
    _json(handler, {"error": str(error), "code": error.code}, error.status)


def _body(handler: Any) -> dict:
    reader = getattr(handler, "_body", None)
    if callable(reader):
        value = reader()
        return value if isinstance(value, dict) else {}
    return {}


def _query_flag(query: Mapping[str, Any], name: str) -> bool:
    raw = query.get(name) if isinstance(query, Mapping) else None
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def handle(
    handler: Any,
    method: str,
    sub: str,
    query: Mapping[str, Any],
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    del runner
    identity = getattr(handler, "_team_identity", None)
    if getattr(cfg, "team_mode", False) and not getattr(identity, "is_admin", False):
        # Registry edits and probes can launch daemon-wide connectors.
        _error(handler, MCPRegistryError("admin only", status=403, code="admin_only"))
        return True
    manager = MCPRegistryManager(store)

    if sub in ("", "/servers") and method == "GET":
        servers = manager.list_servers()
        _json(handler, {"servers": servers, "count": len(servers)})
        return True

    if sub == "/presets" and method == "GET":
        # Older clients query this route before listing configured servers.
        _json(handler, {"presets": [], "templates": [], "count": 0})
        return True

    if sub == "/servers" and method == "POST":
        body = _body(handler)
        try:
            preset_id = str(body.get("preset") or "").strip()
            if preset_id:
                raise MCPRegistryError(
                    f"unknown MCP preset {preset_id!r}", code="unknown_preset"
                )
            server = manager.create_server(body)
        except MCPRegistryError as error:
            _error(handler, error)
            return True
        _json(handler, {"server": server}, 201)
        return True

    match = _PROBE.fullmatch(sub)
    if match and method == "POST":
        try:
            result = manager.probe_server(match.group(1))
        except MCPRegistryError as error:
            _error(handler, error)
            return True
        _json(handler, result)
        return True

    match = _SERVER.fullmatch(sub)
    if match:
        server_id = match.group(1)
        if method == "GET":
            row = manager.get_server(server_id)
            if row is None:
                _error(
                    handler,
                    MCPRegistryError(
                        "MCP server not found", status=404, code="mcp_server_not_found"
                    ),
                )
                return True
            _json(handler, {"server": row})
            return True
        if method == "PATCH":
            try:
                row = manager.update_server(server_id, _body(handler))
            except MCPRegistryError as error:
                _error(handler, error)
                return True
            _json(handler, {"server": row})
            return True
        if method == "DELETE":
            try:
                deleted = manager.delete_server(server_id)
            except MCPRegistryError as error:
                _error(handler, error)
                return True
            if not deleted:
                _error(
                    handler,
                    MCPRegistryError(
                        "MCP server not found", status=404, code="mcp_server_not_found"
                    ),
                )
                return True
            _json(handler, {"deleted": True, "id": server_id})
            return True

    if sub == "/import-json" and method == "POST":
        body = _body(handler)
        try:
            if "json" in body and isinstance(body["json"], str):
                result = manager.import_mcp_config(body["json"])
            elif "content" in body and isinstance(body["content"], str):
                result = manager.import_mcp_config(body["content"])
            elif isinstance(body.get("config"), Mapping):
                result = manager.import_mcp_config(body["config"])
            elif isinstance(body.get("mcpServers"), Mapping):
                result = manager.import_mcp_config(body)
            else:
                result = manager.import_mcp_config(body)
        except MCPRegistryError as error:
            _error(handler, error)
            return True
        _json(handler, result)
        return True

    if sub == "/export-json" and method == "GET":
        include = _query_flag(query, "include_secrets")
        payload = manager.export_mcp_config(include_secrets=include)
        _json(handler, payload)
        return True

    return False
