"""Persistent MCP registry with masking and import/export compatibility."""

from __future__ import annotations

import copy
import json
import math
import re
import sys
import threading
import time
import uuid
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from ._client import (
    MCPManager,
    SecretRefError,
    is_ref,
    manager as _native_manager,
    parse_ref,
    redact_reflected_secret,
)

__all__ = [
    "MCPRegistryError",
    "MCPRegistryManager",
    "native_http_config",
    "native_stdio_options",
]

_SETTINGS_KEY = "osd.mcp_servers"
_DISMISSED_BUILTINS_KEY = "osd.mcp_dismissed_builtins"
_MEMORY: dict[str, str] = {}
_SCOPE = "mcp-registry"
_MASK = "***"
_SLUG = re.compile(r"[^a-z0-9]+")
_LOCK = threading.RLock()
_NATIVE_PREFIX = "osd-mcp-"
_CREDENTIAL_KEY_RE = re.compile(r"^osd\.mcp_registry\.[0-9a-f]{32}$")
_HTTP_COMMAND = ["@openscidesk/streamable-http"]
_HTTP_CONFIG = "OSD_MCP_HTTP_CONFIG"


def native_http_config(store: Any, connector: dict) -> dict | None:
    """Build the native transport config for a mirrored HTTP connector."""
    connector_id = str(connector.get("connector_id") or "")
    if (
        not connector_id.startswith(_NATIVE_PREFIX)
        or connector.get("command") != _HTTP_COMMAND
    ):
        return None
    env = store.connector_env(connector)
    connection = json.loads(env.get(_HTTP_CONFIG) or "{}")
    return {
        "transport": "streamable_http",
        "url": connection.get("url"),
        "headers": connection.get("headers"),
        "timeout": connection.get("timeout"),
        "cache_scope": f"store:{id(store)}",
    }


def native_stdio_options(store: Any, connector: dict) -> dict:
    """Carry registry-owned stdio timeout and cwd into host and gateway calls."""
    connector_id = str(connector.get("connector_id") or "")
    if (
        not connector_id.startswith(_NATIVE_PREFIX)
        or connector.get("command") == _HTTP_COMMAND
    ):
        return {}
    registry = MCPRegistryManager(store)
    with registry._lock:
        rows, _ = registry._record()
        server_id = connector_id[len(_NATIVE_PREFIX):]
        for row in rows:
            if row.get("id") == server_id and row.get("transport") == "stdio":
                options: dict[str, Any] = {}
                if row.get("timeout") is not None:
                    options["timeout"] = float(row["timeout"])
                if row.get("cwd"):
                    options["cwd"] = str(row["cwd"])
                return options
    return {}


def native_tool_policy(store: Any, connector: dict) -> dict:
    """Carry registry-owned tool selection into both host and gateway calls."""
    connector_id = str(connector.get("connector_id") or "")
    if not connector_id.startswith(_NATIVE_PREFIX):
        return {}
    registry = MCPRegistryManager(store)
    with registry._lock:
        rows, _ = registry._record()
        server_id = connector_id[len(_NATIVE_PREFIX):]
        for row in rows:
            if row.get("id") == server_id:
                return {"enabled_tools": row.get("enabled_tools") if row.get("enabled") else []}
    return {"enabled_tools": []}


class MCPRegistryError(RuntimeError):
    """A registry operation was rejected."""

    def __init__(self, message: str, *, status: int = 400, code: str = "invalid_mcp_server") -> None:
        self.status = int(status)
        self.code = code
        super().__init__(str(message))


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def _now_ms() -> int:
    return int(time.time() * 1000)


def _slug(value: Any) -> str:
    token = _SLUG.sub("-", str(value or "").strip().lower()).strip("-")
    return token[:64] or "server"


class MCPRegistryManager:
    """Store, mask, probe, and exchange MCP server configurations."""

    def __init__(
        self,
        store: Any = None,
        *,
        prober: Callable[[dict], dict] | None = None,
    ) -> None:
        self._store = store
        self._prober = prober
        self._lock = _LOCK

    # --- storage ---------------------------------------------------------
    def _record(self) -> tuple[list[dict], str]:
        try:
            raw = json.loads(self._get_setting(_SETTINGS_KEY) or "[]")
        except (ValueError, TypeError) as error:
            raise MCPRegistryError("invalid stored MCP registry") from error
        if isinstance(raw, list):  # original settings-only format
            return raw, ""
        if not isinstance(raw, dict) or not isinstance(raw.get("servers"), list):
            raise MCPRegistryError("invalid stored MCP registry")
        ref = raw.get("credentials") or ""
        if ref:
            if not isinstance(ref, str):
                raise MCPRegistryError("invalid MCP registry credential reference")
            if _CREDENTIAL_KEY_RE.fullmatch(ref):
                return raw["servers"], ref
            try:
                version, _, scope, name = parse_ref(ref)
            except SecretRefError as exc:
                raise MCPRegistryError(
                    "invalid MCP registry credential reference"
                ) from exc
            if version != 2 or scope != _SCOPE or not re.fullmatch(r"[0-9a-f]{32}", name):
                raise MCPRegistryError("invalid MCP registry credential reference")
        return raw["servers"], ref

    def _secret_get(self, ref: str) -> str | None:
        if self._store is None:
            return None
        broker = getattr(self._store, "secrets", None)
        if broker is not None and not _CREDENTIAL_KEY_RE.fullmatch(ref):
            return broker.get(ref)
        getter = getattr(self._store, "get_secret_setting", None)
        if callable(getter):
            return getter(ref)
        if broker is not None:
            return broker.get(ref)
        return None

    def _secret_put(self, data: str, previous: str) -> str:
        broker = getattr(self._store, "secrets", None)
        if broker is not None:
            if previous and not _CREDENTIAL_KEY_RE.fullmatch(previous) and broker.get(previous) == data:
                return previous
            ref = broker.put(_SCOPE, uuid.uuid4().hex, data)
            if broker.get(ref) != data:
                raise MCPRegistryError("could not verify registry credentials")
            return ref
        setter = getattr(self._store, "set_secret_setting", None)
        getter = getattr(self._store, "get_secret_setting", None)
        if not callable(setter) or not callable(getter):
            raise MCPRegistryError("MCP registry credential store unavailable", status=503)
        if previous and _CREDENTIAL_KEY_RE.fullmatch(previous) and getter(previous) == data:
            return previous
        ref = f"osd.mcp_registry.{uuid.uuid4().hex}"
        setter(ref, data)
        if getter(ref) != data:
            raise MCPRegistryError("could not verify registry credentials")
        return ref

    def _secret_delete(self, ref: str) -> None:
        if not ref or self._store is None:
            return
        broker = getattr(self._store, "secrets", None)
        if broker is not None and not _CREDENTIAL_KEY_RE.fullmatch(ref):
            broker.delete(ref)
            return
        setter = getattr(self._store, "set_secret_setting", None)
        if callable(setter):
            setter(ref, None)

    def _load(self) -> list[dict[str, Any]]:
        rows, ref = self._record()
        if ref:
            raw = self._secret_get(ref)
            if raw is None:
                raise MCPRegistryError("MCP registry credentials unavailable", status=503)
            private = json.loads(raw)
            for row in rows:
                row.update(private.get(row["id"], {}))
        elif self._store is not None and any(row.get("env") or row.get("headers") for row in rows):
            self._save_and_sync(rows, rows)
        return rows

    def migrate_legacy_secrets(self) -> None:
        """Remove credentials from older settings JSON when opening the daemon."""
        with self._lock:
            rows, ref = self._record()
            if not ref and any(row.get("env") or row.get("headers") for row in rows):
                self._save_and_sync(rows, rows)

    def _save(self, rows: list[dict[str, Any]]) -> None:
        if self._store is None:  # ephemeral registry with no disk or broker
            self._set_setting(_SETTINGS_KEY, json.dumps(rows, ensure_ascii=False))
            return
        _, previous = self._record()
        public = []
        private = {}
        for row in rows:
            safe = dict(row)
            fields = {key: safe.pop(key) for key in ("env", "headers") if safe.get(key)}
            if fields:
                private[row["id"]] = fields
            public.append(safe)
        ref = ""
        try:
            if private:
                data = json.dumps(private, sort_keys=True, ensure_ascii=False)
                ref = self._secret_put(data, previous)
            record = {"servers": public, "credentials": ref}
            self._set_setting(_SETTINGS_KEY, json.dumps(record, ensure_ascii=False))
        except Exception:
            if ref and ref != previous:
                self._secret_delete(ref)
            raise
        if previous and ref != previous:
            self._secret_delete(previous)

    def _sync_to_store(self, rows: list[dict[str, Any]], previous=()) -> None:
        """Mirror only registry-owned connector IDs into the native table."""
        store = self._store
        required = ("upsert_connector", "set_connector_enabled", "delete_connector")
        if not all(callable(getattr(store, name, None)) for name in required):
            return

        old_rows = {row["id"]: row for row in previous}
        for row in rows:
            old = old_rows.pop(row["id"], None)
            connector_id = _NATIVE_PREFIX + row["id"]
            command, args, env = row.get("command"), row.get("args"), row.get("env")
            if row["transport"] == "streamable_http":
                command, args = _HTTP_COMMAND, []
                config = {
                    key: row[key] for key in ("url", "headers", "timeout") if key in row
                }
                env = {_HTTP_CONFIG: json.dumps(config, sort_keys=True)}
            if (
                old is not None
                and all(
                    row.get(key) == old.get(key)
                    for key in (
                        "name",
                        "description",
                        "transport",
                        "command",
                        "args",
                        "cwd",
                        "env",
                        "url",
                        "headers",
                        "timeout",
                    )
                )
                and store.set_connector_enabled(connector_id, row["enabled"])
            ):
                if old["enabled"] != row["enabled"]:
                    self._disconnect(connector_id)
                continue
            store.upsert_connector(
                connector_id=connector_id,
                name=row["name"],
                description=row["description"],
                command=command,
                args=args,
                env=env,
                enabled=row["enabled"],
            )
            self._disconnect(connector_id)
        for row in old_rows.values():
            connector_id = _NATIVE_PREFIX + row["id"]
            store.delete_connector(connector_id)
            self._disconnect(connector_id)

    @staticmethod
    def _disconnect(connector_id: str) -> None:
        _native_manager().disconnect(connector_id)

    def _save_and_sync(self, rows: list[dict[str, Any]], previous) -> None:
        try:
            self._sync_to_store(rows, previous)
            self._save(rows)
        except (RuntimeError, ValueError) as error:
            self._sync_to_store(previous, rows)
            raise MCPRegistryError(
                "could not synchronize MCP connector settings"
            ) from error

    def _get_setting(self, key: str) -> str | None:
        if self._store is not None and hasattr(self._store, "get_setting"):
            return self._store.get_setting(key)
        return _MEMORY.get(key)

    def _set_setting(self, key: str, value: str) -> None:
        if self._store is not None and hasattr(self._store, "set_setting"):
            self._store.set_setting(key, value)
        else:
            _MEMORY[key] = value

    # --- normalization and masking --------------------------------------
    @staticmethod
    def _transport(config: Mapping[str, Any]) -> str:
        value = str(config.get("transport") or "").strip().lower().replace("-", "_")
        if value in {"streamable_http", "http", "sse"}:
            return "streamable_http"
        if not value and config.get("url") and not config.get("command"):
            return "streamable_http"
        return "stdio"

    @staticmethod
    def _string_map(value: Any) -> dict[str, str]:
        if not isinstance(value, Mapping):
            return {}
        result: dict[str, str] = {}
        for key, item in value.items():
            name = str(key or "").strip()
            if not name:
                continue
            result[name] = "" if item is None else str(item)
        return result

    @classmethod
    def _normalize(cls, config: Mapping[str, Any]) -> dict[str, Any]:
        name = _clean(config.get("name") or config.get("id") or config.get("label")) or "server"
        transport = cls._transport(config)
        row: dict[str, Any] = {
            "id": _slug(config.get("id") or name),
            "name": name,
            "label": _clean(config.get("label")) or name,
            "description": _clean(config.get("description"))[:2000],
            "transport": transport,
            "enabled": bool(config.get("enabled", not config.get("disabled", False))),
            "source": _clean(config.get("source")) or "custom",
            "env": cls._string_map(config.get("env")),
            "headers": cls._string_map(config.get("headers")),
            "enabled_tools": None,
            "tools": [],
        }
        if transport == "stdio":
            command = config.get("command")
            if isinstance(command, list):
                row["command"] = [str(part) for part in command if str(part)]
            elif isinstance(command, str):
                row["command"] = command.split()
            else:
                row["command"] = []
            args = config.get("args")
            row["args"] = [str(part) for part in args] if isinstance(args, list) else []
            if config.get("cwd"):
                row["cwd"] = str(config["cwd"])
        else:
            row["url"] = _clean(config.get("url"))
        if config.get("timeout") is not None:
            try:
                row["timeout"] = float(config["timeout"])
            except (TypeError, ValueError):
                pass
        allowed = config.get("enabled_tools")
        if isinstance(allowed, list):
            row["enabled_tools"] = [str(item) for item in allowed]
        row["created_at"] = _now_ms()
        row["updated_at"] = row["created_at"]
        return row

    @staticmethod
    def _validate(row: Mapping[str, Any]) -> None:
        if row["transport"] == "stdio":
            if not row.get("command"):
                raise MCPRegistryError("a stdio server needs a command")
        else:
            try:
                url = urlsplit(row.get("url") or "")
                _ = url.port
                valid = (
                    url.scheme in {"http", "https"}
                    and url.hostname
                    and not (
                        url.username is not None
                        or url.password is not None
                        or url.fragment
                    )
                )
            except ValueError:
                valid = False
            if not valid:
                raise MCPRegistryError(
                    "an HTTP server needs a valid HTTP(S) URL without embedded credentials"
                )
        if row.get("timeout") is not None and (
            not math.isfinite(row["timeout"]) or row["timeout"] <= 0
        ):
            raise MCPRegistryError("timeout must be a positive finite number")
        if any(is_ref(value) for value in row.get("env", {}).values()):
            raise MCPRegistryError("env values must be literal values")
        if any(
            not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
            or any(char in value for char in "\r\n\x00")
            for name, value in row.get("headers", {}).items()
        ):
            raise MCPRegistryError("invalid HTTP header")

    @staticmethod
    def _redact(text: Any, row: Mapping[str, Any]) -> str:
        value = str(text or "")
        for section in ("env", "headers"):
            for secret in (row.get(section) or {}).values():
                if secret:
                    value = value.replace(str(secret), _MASK)
        return value

    @classmethod
    def _masked(cls, row: Mapping[str, Any]) -> dict[str, Any]:
        result = copy.deepcopy(dict(row))
        for section in ("env", "headers"):
            values = result.get(section)
            if isinstance(values, dict):
                result[section] = {key: _MASK for key in values}
        tools = result.get("tools")
        if isinstance(tools, list):
            allowed = result.get("enabled_tools")
            result["tools"] = [
                {
                    **{key: value for key, value in tool.items() if key != "enabled"},
                    "enabled": True if allowed is None else tool.get("name") in allowed,
                }
                for tool in tools
                if isinstance(tool, dict)
            ]
        result["has_secrets"] = bool(row.get("env") or row.get("headers"))
        return result

    # --- CRUD ------------------------------------------------------------
    def list_servers(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._masked(row) for row in self._load()]

    def get_server(self, server_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._find(self._load(), server_id)
            return self._masked(row) if row is not None else None

    @staticmethod
    def _find(rows: list[dict[str, Any]], server_id: str) -> dict[str, Any] | None:
        wanted = str(server_id or "").strip()
        for row in rows:
            if row.get("id") == wanted or row.get("name") == wanted:
                return row
        return None

    def create_server(self, config: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(config, Mapping):
            raise MCPRegistryError("server config must be an object")
        with self._lock:
            rows = self._load()
            row = self._normalize(config)
            self._validate(row)
            base = row["id"]
            existing = {item.get("id") for item in rows}
            candidate = base
            suffix = 2
            while candidate in existing:
                candidate = f"{base}-{suffix}"
                suffix += 1
            row["id"] = candidate
            self._save_and_sync([*rows, row], rows)
            return self._masked(row)

    def update_server(self, server_id: str, patch: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, Mapping):
            raise MCPRegistryError("patch must be an object")
        with self._lock:
            rows = self._load()
            row = self._find(rows, server_id)
            if row is None:
                raise MCPRegistryError("MCP server not found", status=404, code="mcp_server_not_found")
            config = dict(row)
            for key in (
                "name",
                "label",
                "description",
                "transport",
                "url",
                "cwd",
                "timeout",
                "enabled",
                "source",
                "command",
                "args",
                "enabled_tools",
            ):
                if key in patch:
                    config[key] = patch[key]
            if "disabled" in patch:
                config["enabled"] = not bool(patch["disabled"])
            for section in ("env", "headers"):
                if section in patch:
                    merged = dict(row.get(section) or {})
                    values = patch.get(section)
                    if not isinstance(values, Mapping):
                        raise MCPRegistryError(f"{section} must be an object")
                    for key, value in self._string_map(values).items():
                        if values.get(key) is None:
                            merged.pop(key, None)
                        elif value != _MASK:
                            merged[key] = value
                    config[section] = merged
            updated = self._normalize(config)
            self._validate(updated)
            updated["id"] = row["id"]
            updated["created_at"] = row["created_at"]
            updated["tools"] = row.get("tools", [])
            if "last_probe" in row:
                updated["last_probe"] = row["last_probe"]
            self._save_and_sync(
                [updated if item is row else item for item in rows], rows
            )
            return self._masked(updated)

    def _dismissed_builtins(self) -> set[str]:
        raw = self._get_setting(_DISMISSED_BUILTINS_KEY)
        if not raw:
            return set()
        try:
            items = json.loads(raw)
        except (TypeError, ValueError):
            return set()
        if not isinstance(items, list):
            return set()
        return {str(item) for item in items if item}

    def _set_dismissed_builtins(self, dismissed: set[str]) -> None:
        self._set_setting(_DISMISSED_BUILTINS_KEY, json.dumps(sorted(dismissed)))

    def _effective_data_dir(self, data_dir: Any = None) -> str | None:
        if data_dir:
            return str(data_dir)
        db_path = getattr(self._store, "db_path", None) if self._store is not None else None
        if db_path:
            from pathlib import Path

            return str(Path(db_path).expanduser().parent)
        return None

    def ensure_builtin_servers(self, data_dir: Any = None) -> list[str]:
        """Idempotently register built-in MCP presets unless dismissed by the user."""
        from .presets import BUILTIN_PRESETS, TOOLUNIVERSE_PRESET_ID, detect_tooluniverse_runtime

        resolved_dir = self._effective_data_dir(data_dir)
        added: list[str] = []
        with self._lock:
            rows = self._load()
            existing_ids = {str(row.get("id") or "") for row in rows}
            dismissed = self._dismissed_builtins()
            for preset_id, meta in BUILTIN_PRESETS.items():
                if preset_id in existing_ids or preset_id in dismissed:
                    continue
                if preset_id != TOOLUNIVERSE_PRESET_ID:
                    continue
                runtime = detect_tooluniverse_runtime(resolved_dir)
                command = [
                    sys.executable,
                    "-m",
                    "openscidesk.mcp_registry.tooluniverse_launcher",
                ]
                if resolved_dir:
                    command.extend(["--data-dir", resolved_dir])
                row = self._normalize(
                    {
                        "id": preset_id,
                        "name": meta["name"],
                        "label": meta["label"],
                        "description": meta["description"],
                        "transport": "stdio",
                        "command": command,
                        "timeout": meta.get("timeout", 240.0),
                        "source": "builtin",
                        "enabled": bool(runtime["ready"]),
                        "env": {},
                    }
                )
                self._validate(row)
                rows = [*rows, row]
                self._save_and_sync(rows, rows[:-1])
                existing_ids.add(preset_id)
                added.append(preset_id)
        return added

    def apply_preset(
        self,
        preset_id: str,
        *,
        data_dir: Any = None,
        overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Install or re-enable a built-in MCP preset while preserving user secrets."""
        from .presets import BUILTIN_PRESETS, TOOLUNIVERSE_PRESET_ID, detect_tooluniverse_runtime

        pid = str(preset_id or "").strip().lower()
        meta = BUILTIN_PRESETS.get(pid)
        if meta is None or pid != TOOLUNIVERSE_PRESET_ID:
            raise MCPRegistryError(
                f"unknown MCP preset {preset_id!r}", code="unknown_preset"
            )
        resolved_dir = self._effective_data_dir(data_dir)
        extra = dict(overrides or {})
        runtime = detect_tooluniverse_runtime(resolved_dir)
        command = [
            sys.executable,
            "-m",
            "openscidesk.mcp_registry.tooluniverse_launcher",
        ]
        if resolved_dir:
            command.extend(["--data-dir", resolved_dir])

        with self._lock:
            dismissed = self._dismissed_builtins()
            if pid in dismissed:
                dismissed.discard(pid)
                self._set_dismissed_builtins(dismissed)

            rows = self._load()
            current = self._find(rows, pid)
            desired_enabled = bool(
                extra.get("enabled", True if runtime["ready"] else False)
            )
            if current is not None:
                patch: dict[str, Any] = {
                    "enabled": desired_enabled,
                    "command": command,
                    "timeout": extra.get("timeout", current.get("timeout") or meta.get("timeout", 240.0)),
                    "source": current.get("source") or "builtin",
                }
                if isinstance(extra.get("env"), Mapping):
                    patch["env"] = dict(extra["env"])
                if "enabled_tools" in extra:
                    patch["enabled_tools"] = extra["enabled_tools"]
                return self.update_server(current["id"], patch)

            env: dict[str, str] = {}
            if isinstance(extra.get("env"), Mapping):
                for key, val in self._string_map(extra["env"]).items():
                    if val != _MASK:
                        env[key] = val
            row = self._normalize(
                {
                    "id": pid,
                    "name": meta["name"],
                    "label": meta["label"],
                    "description": meta["description"],
                    "transport": "stdio",
                    "command": command,
                    "timeout": extra.get("timeout", meta.get("timeout", 240.0)),
                    "source": "builtin",
                    "enabled": desired_enabled,
                    "env": env,
                }
            )
            self._validate(row)
            self._save_and_sync([*rows, row], rows)
            return self._masked(row)

    def delete_server(self, server_id: str) -> bool:
        from .presets import BUILTIN_PRESETS

        with self._lock:
            rows = self._load()
            row = self._find(rows, server_id)
            if row is None:
                return False
            self._save_and_sync([item for item in rows if item is not row], rows)
            if row.get("source") == "builtin" or row.get("id") in BUILTIN_PRESETS:
                dismissed = self._dismissed_builtins()
                dismissed.add(str(row["id"]))
                self._set_dismissed_builtins(dismissed)
            return True

    # --- import / export -------------------------------------------------
    def import_mcp_config(self, raw_json: str | Mapping[str, Any]) -> dict[str, Any]:
        if isinstance(raw_json, Mapping):
            data: Any = dict(raw_json)
        else:
            try:
                data = json.loads(str(raw_json or ""))
            except (TypeError, ValueError) as error:
                raise MCPRegistryError(f"invalid MCP JSON: {error}", code="invalid_mcp_json") from error
        if not isinstance(data, Mapping):
            raise MCPRegistryError("MCP JSON must be an object", code="invalid_mcp_json")
        servers = data.get("mcpServers") or data.get("mcp_servers")
        if servers is None:
            servers = data
        if not isinstance(servers, Mapping):
            raise MCPRegistryError("mcpServers must be an object", code="invalid_mcp_json")
        entries: list[tuple[dict[str, Any], list[str]]] = []
        for name, config in servers.items():
            if not isinstance(config, Mapping):
                continue
            entry = dict(config)
            entry.setdefault("name", str(name))
            entry.setdefault("source", "imported")
            if isinstance(entry.get("command"), str) and isinstance(
                entry.get("args"), list
            ):
                # With separate args, the command is one executable, and its
                # path may contain spaces.
                entry["command"] = [entry["command"]]
            missing = self._drop_masked_values(entry)
            # Check every entry first: a bad one must not leave half a file
            # imported, which a second try would then duplicate.
            self._validate(self._normalize(entry))
            entries.append((entry, missing))
        imported: list[str] = []
        missing_secrets: dict[str, list[str]] = {}
        with self._lock:
            for entry, missing in entries:
                server_id = self.create_server(entry)["id"]
                imported.append(server_id)
                if missing:
                    missing_secrets[server_id] = missing
        result: dict[str, Any] = {"imported": len(imported), "servers": imported}
        if missing_secrets:
            result["missing_secrets"] = missing_secrets
        return result

    @staticmethod
    def _drop_masked_values(entry: dict[str, Any]) -> list[str]:
        """Remove values an export masked; return the names that need a value."""
        missing: list[str] = []
        for section in ("env", "headers"):
            values = entry.get(section)
            if not isinstance(values, Mapping):
                continue
            missing += [str(key) for key, value in values.items() if value == _MASK]
            entry[section] = {
                key: value for key, value in values.items() if value != _MASK
            }
        return missing

    def export_mcp_config(self, include_secrets: bool = False) -> dict[str, Any]:
        with self._lock:
            rows = self._load()
        output: dict[str, Any] = {}
        for row in rows:
            name = str(row.get("name") or row.get("id"))
            env = dict(row.get("env") or {})
            headers = dict(row.get("headers") or {})
            if not include_secrets:
                env = {key: _MASK for key in env}
                headers = {key: _MASK for key in headers}
            if row.get("transport") == "streamable_http":
                config: dict[str, Any] = {
                    "transport": "streamable_http",
                    "url": row.get("url") or "",
                }
                if headers:
                    config["headers"] = headers
            else:
                command = list(row.get("command") or [])
                executable = str(command[0]) if command else ""
                config = {
                    "command": executable,
                    "args": command[1:] + list(row.get("args") or []),
                }
                if env:
                    config["env"] = env
                if row.get("cwd"):
                    config["cwd"] = row["cwd"]
            if row.get("timeout") is not None:
                config["timeout"] = row["timeout"]
            if not row.get("enabled", True):
                config["disabled"] = True
            output[name] = config
        return {"mcpServers": output}

    # --- probing and tool allowlists ------------------------------------
    def probe_server(self, server: str | Mapping[str, Any]) -> dict[str, Any]:
        with self._lock:
            rows = self._load()
            row = self._find(rows, str(server)) if isinstance(server, str) else None
            if isinstance(server, str) and row is None:
                raise MCPRegistryError("MCP server not found", status=404, code="mcp_server_not_found")
            config = copy.deepcopy(row) if row is not None else dict(server)
        try:
            result = (self._prober or self._default_probe)(config)
        except Exception as error:  # noqa: BLE001 - surfaced through the registry
            result = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        if not isinstance(result, Mapping):
            result = {"ok": False, "error": "probe returned an unsupported result"}

        public = dict(result)
        if isinstance(public.get("tools"), list):
            for section in ("env", "headers"):
                for secret in (config.get(section) or {}).values():
                    if secret:
                        public["tools"] = [
                            {key: redact_reflected_secret(value, secret) for key, value in tool.items()}
                            for tool in public["tools"] if isinstance(tool, Mapping)
                        ]
        if not public.get("ok"):
            public["error"] = self._redact(public.get("error"), row or config)
        tools = public.get("tools")
        if not isinstance(tools, list):
            tools = []
        if row is not None:
            with self._lock:
                rows = self._load()
                current = self._find(rows, row["id"])
                if current is not None and current == row:
                    current["tools"] = [tool for tool in tools if isinstance(tool, Mapping)]
                    current["last_probe"] = {
                        "ok": bool(public.get("ok")),
                        "tool_count": len(tools),
                        "at": _now_ms(),
                        "error": public.get("error") if not public.get("ok") else "",
                    }
                    current["updated_at"] = _now_ms()
                    self._save(rows)
        return public

    @staticmethod
    def _default_probe(config: Mapping[str, Any]) -> dict[str, Any]:
        # The operator inventories all tools here, including disabled ones.
        launch = dict(config)
        launch.pop("enabled_tools", None)
        return MCPManager().probe(launch)

    def set_tool_enabled(self, server_id: str, tool: str, enabled: bool) -> dict[str, Any]:
        name = str(tool or "").strip()
        if not name:
            raise MCPRegistryError("tool name is required")
        with self._lock:
            rows = self._load()
            row = self._find(rows, server_id)
            if row is None:
                raise MCPRegistryError("MCP server not found", status=404, code="mcp_server_not_found")
            known = [str(item.get("name")) for item in row.get("tools") or [] if isinstance(item, Mapping)]
            allowed = row.get("enabled_tools")
            if allowed is None:
                if not enabled and not known:
                    raise MCPRegistryError(
                        "probe the server before disabling an individual tool",
                        code="probe_required",
                    )
                allowed = list(known)
            if enabled:
                if name not in allowed:
                    allowed.append(name)
            else:
                allowed = [item for item in allowed if item != name]
            row["enabled_tools"] = allowed
            row["updated_at"] = _now_ms()
            self._save(rows)
            return self._masked(row)

    def tool_enabled(self, server: str | Mapping[str, Any], tool: str) -> bool:
        if isinstance(server, str):
            with self._lock:
                row = self._find(self._load(), server)
            if row is None:
                return False
        else:
            row = dict(server)
        allowed = row.get("enabled_tools")
        return True if allowed is None else str(tool) in [str(item) for item in allowed]
