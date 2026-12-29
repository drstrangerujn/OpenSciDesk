"""Dynamic HTTP routes for the visual MCP registry."""

from __future__ import annotations

import re
from typing import Any, Mapping

from .lab_templates import (
    LAB_MCP_CATEGORIES,
    build_mcp_json_config,
    list_lab_mcp_templates,
)
from .manager import MCPRegistryError, MCPRegistryManager
from .presets import (
    BUILTIN_PRESETS,
    TOOLUNIVERSE_PRESET_ID,
    detect_tooluniverse_runtime,
    get_install_status,
    install_tooluniverse_runtime,
    list_presets,
    uninstall_tooluniverse_runtime,
)

__all__ = ["handle"]

_SERVER = re.compile(r"/servers/([^/]+)")
_PROBE = re.compile(r"/servers/([^/]+)/probe")
_PRESET_STATUS = re.compile(r"/presets/([^/]+)/status")
_PRESET_INSTALL = re.compile(r"/presets/([^/]+)/install")
_PRESET_RUNTIME = re.compile(r"/presets/([^/]+)/runtime")


def _data_dir(cfg: Any, store: Any) -> Any:
    raw = getattr(cfg, "data_dir", None)
    if raw:
        return raw
    db_path = getattr(store, "db_path", None) if store is not None else None
    if db_path:
        from pathlib import Path

        return Path(db_path).expanduser().parent
    return None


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


def _query_text(query: Mapping[str, Any], name: str) -> str | None:
    raw = query.get(name) if isinstance(query, Mapping) else None
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else None
    if raw is None:
        return None
    return str(raw)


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
        presets = list_presets(store, _data_dir(cfg, store))
        _json(handler, {"presets": presets, "templates": presets, "count": len(presets)})
        return True

    match = _PRESET_STATUS.fullmatch(sub)
    if match and method == "GET":
        preset_id = match.group(1).strip().lower()
        if preset_id not in BUILTIN_PRESETS:
            _error(
                handler,
                MCPRegistryError(f"unknown MCP preset {preset_id!r}", status=404, code="unknown_preset"),
            )
            return True
        data_dir = _data_dir(cfg, store)
        preset = next(
            (item for item in list_presets(store, data_dir) if item["id"] == preset_id),
            None,
        )
        _json(
            handler,
            {
                "preset": preset,
                "runtime": preset["runtime"] if preset else {},
                "install_status": preset["install_status"] if preset else {},
                "server": preset["server"] if preset else None,
            },
        )
        return True

    match = _PRESET_INSTALL.fullmatch(sub)
    if match and method == "POST":
        preset_id = match.group(1).strip().lower()
        if preset_id != TOOLUNIVERSE_PRESET_ID:
            _error(
                handler,
                MCPRegistryError(f"unknown MCP preset {preset_id!r}", status=404, code="unknown_preset"),
            )
            return True
        data_dir = _data_dir(cfg, store)
        if not data_dir:
            _error(
                handler,
                MCPRegistryError("data directory unavailable for managed install", status=400, code="no_data_dir"),
            )
            return True
        try:
            install_status = install_tooluniverse_runtime(
                data_dir,
                on_complete=lambda: manager.apply_preset(preset_id, data_dir=data_dir, overrides={"enabled": True}),
            )
        except RuntimeError as error:
            _error(handler, MCPRegistryError(str(error), status=400, code="unsupported_platform"))
            return True
        runtime = detect_tooluniverse_runtime(data_dir)
        _json(
            handler,
            {
                "ok": True,
                "preset_id": preset_id,
                "runtime": runtime,
                "install_status": install_status,
                "server": manager.get_server(preset_id),
            },
            202,
        )
        return True

    match = _PRESET_RUNTIME.fullmatch(sub)
    if match and method == "DELETE":
        preset_id = match.group(1).strip().lower()
        if preset_id != TOOLUNIVERSE_PRESET_ID:
            _error(
                handler,
                MCPRegistryError(f"unknown MCP preset {preset_id!r}", status=404, code="unknown_preset"),
            )
            return True
        data_dir = _data_dir(cfg, store)
        removed = bool(uninstall_tooluniverse_runtime(data_dir)) if data_dir else False
        from openai4s.mcp_client import manager as native_manager

        native_manager().disconnect(f"osd-mcp-{preset_id}")
        runtime = detect_tooluniverse_runtime(data_dir)
        server = manager.get_server(preset_id)
        if server is not None and not runtime["ready"] and server.get("enabled"):
            server = manager.update_server(preset_id, {"enabled": False})
        _json(
            handler,
            {
                "ok": True,
                "removed": removed,
                "runtime": runtime,
                "install_status": get_install_status(data_dir),
                "server": server,
            },
        )
        return True

    if sub == "/servers" and method == "POST":
        body = _body(handler)
        try:
            preset_id = str(body.get("preset") or "").strip()
            if preset_id:
                server = manager.apply_preset(
                    preset_id, data_dir=_data_dir(cfg, store), overrides=body
                )
            else:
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

    if sub == "/lab-templates" and method == "GET":
        try:
            templates = list_lab_mcp_templates(category=_query_text(query, "category"))
        except ValueError as error:
            _error(
                handler,
                MCPRegistryError(str(error), status=400, code="invalid_lab_mcp_category"),
            )
            return True
        _json(
            handler,
            {
                "ok": True,
                "templates": templates,
                "categories": sorted(LAB_MCP_CATEGORIES),
            },
        )
        return True

    if sub == "/lab-templates/export" and method == "POST":
        body = _body(handler)
        redact = body.get("redact_secrets", True)
        if not isinstance(redact, bool):
            _error(
                handler,
                MCPRegistryError(
                    "redact_secrets must be a boolean",
                    status=400,
                    code="invalid_lab_mcp_export",
                ),
            )
            return True
        try:
            config = build_mcp_json_config(
                body.get("template_ids"),
                env_values=body.get("env_values"),
                redact_secrets=redact,
            )
        except ValueError as error:
            _error(
                handler,
                MCPRegistryError(str(error), status=400, code="invalid_lab_mcp_export"),
            )
            return True
        _json(handler, {"ok": True, "config": config})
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
