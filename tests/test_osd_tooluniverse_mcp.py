"""Offline tests for ToolUniverse MCP launcher, presets, and core MCP fixes."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from openai4s.config import Config
from openai4s.host.mcp import connector_runtime_config
from openai4s.mcp_client import MCPManager
from openai4s.mcp_protocol import OPENAI4S_PYTHON
from openai4s.store import Store
from openscidesk import cli, prompt_synthesis
from openscidesk.mcp_registry import manager as registry_mod
from openscidesk.mcp_registry import presets as presets_mod
from openscidesk.mcp_registry import routes as mcp_routes
from openscidesk.mcp_registry import tooluniverse_launcher as launcher

pytestmark = pytest.mark.stubbed_backend


class _FakeHandler:
    def __init__(self, body: Mapping[str, Any] | None = None) -> None:
        self.body = dict(body or {})
        self.payload: Any = None
        self.status = 200

    def _json(self, payload: Any, code: int = 200) -> None:
        self.payload = payload
        self.status = code

    def _body(self) -> dict:
        return self.body


def _make_exec(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_launcher_resolution_priority_and_compact_mode(tmp_path, monkeypatch):
    # 1) Nothing installed -> exit 2 with actionable stderr and empty stdout
    monkeypatch.setattr(launcher, "_which", lambda name, path: None)
    data_dir = tmp_path / "data"
    cmd, kind, extra_env, cwd = launcher.resolve_tooluniverse_command(data_dir, env={"PATH": ""})
    assert cmd is None
    assert kind == "not_installed"
    assert cwd == data_dir / "tooluniverse"
    assert extra_env["TOOLUNIVERSE_STDIO_MODE"] == "1"
    assert extra_env["PYTHONIOENCODING"] == "utf-8"

    # 2) uvx fallback
    monkeypatch.setattr(launcher, "_which", lambda name, path: "/usr/bin/uvx" if name == "uvx" else None)
    cmd, kind, _env, cwd = launcher.resolve_tooluniverse_command(data_dir, env={"PATH": ""})
    assert kind == "uvx"
    assert cmd == ["/usr/bin/uvx", "--from", launcher.TOOLUNIVERSE_REQUIREMENT, "tooluniverse-smcp-stdio", "--compact-mode"]
    assert cwd == data_dir / "tooluniverse"

    # 3) System executable beats uvx
    monkeypatch.setattr(
        launcher,
        "_which",
        lambda name, path: "/usr/local/bin/tooluniverse-smcp-stdio"
        if name == "tooluniverse-smcp-stdio"
        else "/usr/bin/uvx",
    )
    cmd, kind, _env, _cwd = launcher.resolve_tooluniverse_command(data_dir, env={"PATH": ""})
    assert kind == "system"
    assert cmd == ["/usr/local/bin/tooluniverse-smcp-stdio", "--compact-mode"]

    # 4) Managed venv beats system and uvx
    venv_bin = launcher.managed_runtime_dir(data_dir) / ("Scripts" if os.name == "nt" else "bin")
    managed_exe = _make_exec(venv_bin / "tooluniverse-smcp-stdio")
    cmd, kind, _env, _cwd = launcher.resolve_tooluniverse_command(data_dir, env={"PATH": ""})
    assert kind == "managed_venv"
    assert cmd == [str(managed_exe), "--compact-mode"]


def test_launcher_missing_runtime_writes_only_stderr(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "_which", lambda name, path: None)
    rc = launcher.main(["--data-dir", str(tmp_path / "empty")])
    captured = capsys.readouterr()
    assert rc == 2
    assert captured.out == ""
    assert "ToolUniverse runtime is not installed" in captured.err


def test_detect_runtime_macos_arm64_floor(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "_which", lambda name, path: None)
    unsupported = presets_mod.detect_tooluniverse_runtime(
        tmp_path, env={"PATH": ""}, system="Darwin", machine="arm64", mac_ver="13.6.1"
    )
    assert unsupported["platform_supported"] is False
    assert unsupported["status"] == "unsupported"
    assert unsupported["ready"] is False
    assert "macOS 14" in unsupported["unsupported_reason"]

    supported = presets_mod.detect_tooluniverse_runtime(
        tmp_path, env={"PATH": ""}, system="Darwin", machine="arm64", mac_ver="14.2"
    )
    assert supported["platform_supported"] is True
    assert supported["status"] == "not_installed"


def test_builtin_seeding_idempotent_and_respects_delete_tombstone(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "_which", lambda name, path: None)
    store = Store(tmp_path / "registry.db")
    try:
        mgr = registry_mod.MCPRegistryManager(store)
        added = mgr.ensure_builtin_servers(data_dir=tmp_path)
        assert added == ["tooluniverse"]
        # Second call is idempotent
        assert mgr.ensure_builtin_servers(data_dir=tmp_path) == []

        row = mgr.get_server("tooluniverse")
        assert row is not None
        assert row["source"] == "builtin"
        assert row["enabled"] is False
        assert row["timeout"] == 240.0
        assert row["env"] == {}
        assert row["has_secrets"] is False

        # Deleting a built-in records a tombstone so startup seeding won't resurrect it
        assert mgr.delete_server("tooluniverse") is True
        assert mgr.ensure_builtin_servers(data_dir=tmp_path) == []
        assert mgr.get_server("tooluniverse") is None

        # Explicit apply_preset clears tombstone and preserves user secrets on update
        created = mgr.apply_preset(
            "tooluniverse",
            data_dir=tmp_path,
            overrides={"enabled": True, "env": {"NCBI_API_KEY": "secret-ncbi"}},
        )
        assert created["enabled"] is True
        assert created["env"]["NCBI_API_KEY"] == "***"
        updated = mgr.apply_preset("tooluniverse", data_dir=tmp_path, overrides={"enabled": False})
        assert updated["enabled"] is False
        exported = mgr.export_mcp_config(include_secrets=True)
        assert exported["mcpServers"]["ToolUniverse"]["env"]["NCBI_API_KEY"] == "secret-ncbi"
    finally:
        store.close()


def test_builtin_auto_enables_when_runtime_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(
        launcher, "_which", lambda name, path: "/usr/bin/uvx" if name == "uvx" else None
    )
    store = Store(tmp_path / "ready.db")
    try:
        mgr = registry_mod.MCPRegistryManager(store)
        mgr.ensure_builtin_servers(data_dir=tmp_path)
        row = mgr.get_server("tooluniverse")
        assert row is not None
        assert row["enabled"] is True
    finally:
        store.close()


def test_preset_routes_status_install_and_uninstall(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "_which", lambda name, path: None)
    store = Store(tmp_path / "routes.db")
    cfg = SimpleNamespace(data_dir=tmp_path, team_mode=False)
    try:
        handler = _FakeHandler()
        assert mcp_routes.handle(handler, "GET", "/presets", {}, cfg, store, None) is True
        assert handler.payload["count"] == 1
        assert handler.payload["presets"][0]["id"] == "tooluniverse"

        handler = _FakeHandler()
        assert mcp_routes.handle(handler, "GET", "/presets/tooluniverse/status", {}, cfg, store, None) is True
        assert handler.status == 200
        assert handler.payload["runtime"]["status"] == "not_installed"

        handler = _FakeHandler()
        assert mcp_routes.handle(handler, "GET", "/presets/missing/status", {}, cfg, store, None) is True
        assert handler.status == 404
        assert handler.payload["code"] == "unknown_preset"

        monkeypatch.setattr(
            mcp_routes,
            "install_tooluniverse_runtime",
            lambda data_dir, on_complete=None: (
                on_complete() if on_complete else None,
                {"phase": "ready", "message": "done", "log_tail": [], "error": ""},
            )[1],
        )
        handler = _FakeHandler()
        assert mcp_routes.handle(handler, "POST", "/presets/tooluniverse/install", {}, cfg, store, None) is True
        assert handler.status == 202
        assert handler.payload["ok"] is True
        assert handler.payload["server"]["enabled"] is True

        # Simulate managed dir removal
        managed = launcher.managed_runtime_dir(tmp_path)
        managed.mkdir(parents=True, exist_ok=True)
        handler = _FakeHandler()
        assert mcp_routes.handle(handler, "DELETE", "/presets/tooluniverse/runtime", {}, cfg, store, None) is True
        assert handler.status == 200
        assert handler.payload["removed"] is True
        assert handler.payload["server"]["enabled"] is False
    finally:
        store.close()


def test_stdio_options_propagate_timeout_and_cwd(tmp_path):
    store = Store(tmp_path / "opts.db")
    try:
        mgr = registry_mod.MCPRegistryManager(store)
        work = tmp_path / "work"
        mgr.create_server(
            {
                "id": "custom",
                "name": "Custom",
                "transport": "stdio",
                "command": [sys.executable, "-c", "pass"],
                "timeout": 180.5,
                "cwd": str(work),
            }
        )
        connector = store.get_connector("osd-mcp-custom")
        assert connector is not None
        runtime = connector_runtime_config(store, connector)
        assert runtime["timeout"] == 180.5
        assert runtime["cwd"] == str(work)
    finally:
        store.close()


def test_manager_injects_source_pythonpath_only_for_openai4s_python(monkeypatch):
    captured: dict[str, Any] = {}

    class _FakeConn:
        def __init__(self, command, env=None, cwd=None, *, timeout=None):
            captured.update(command=command, env=env, cwd=cwd, timeout=timeout)

    monkeypatch.setenv("PYTHONPATH", "/untrusted/ambient")
    monkeypatch.setenv("HTTP_PROXY", "http://secret:pass@proxy.invalid")
    import openai4s.mcp_client as mcp_client_mod

    monkeypatch.setattr(mcp_client_mod, "MCPConnection", _FakeConn)
    mgr = MCPManager()
    mgr._connect({"command": [OPENAI4S_PYTHON, "-m", "openscidesk.mcp_registry.tooluniverse_launcher"]})
    expected_root = str(Path(mcp_client_mod.__file__).resolve().parents[1])
    assert captured["env"]["PYTHONPATH"] == expected_root
    assert captured["env"]["PYTHONPATH"] != "/untrusted/ambient"
    assert "HTTP_PROXY" not in captured["env"]


def test_manager_does_not_inject_pythonpath_for_third_party_commands(monkeypatch):
    captured: dict[str, Any] = {}

    class _FakeConn:
        def __init__(self, command, env=None, cwd=None, *, timeout=None):
            captured.update(command=command, env=env, cwd=cwd, timeout=timeout)

    monkeypatch.setenv("PYTHONPATH", "/untrusted/ambient")
    monkeypatch.setenv("HTTP_PROXY", "http://secret:pass@proxy.invalid")
    import openai4s.mcp_client as mcp_client_mod

    monkeypatch.setattr(mcp_client_mod, "MCPConnection", _FakeConn)
    mgr = MCPManager()
    mgr._connect({"command": ["uvx", "--from", "tooluniverse", "tooluniverse-smcp-stdio", "--compact-mode"]})
    assert "PYTHONPATH" not in captured["env"]
    assert "HTTP_PROXY" not in captured["env"]


def test_prompt_synthesis_includes_tooluniverse_guidance_only_when_enabled(tmp_path):
    store = Store(tmp_path / "prompt.db")
    cfg = Config(data_dir=tmp_path)
    try:
        text_off = prompt_synthesis.build_session_context_addendum(
            cfg=cfg, store=store, include_turn_memory=False
        )
        assert "osd-mcp-tooluniverse" not in text_off

        mgr = registry_mod.MCPRegistryManager(store)
        mgr.apply_preset("tooluniverse", data_dir=tmp_path, overrides={"enabled": True})
        text_on = prompt_synthesis.build_session_context_addendum(
            cfg=cfg, store=store, include_turn_memory=False
        )
        assert "osd-mcp-tooluniverse" in text_on
        assert "Compact Mode" in text_on
    finally:
        store.close()


def test_doctor_json_reports_mcp_summary(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "_which", lambda name, path: None)
    # The launcher writes its defaults into the environment. On a copy, they do
    # not reach the tests that run after this one.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    rc = cli._doctor(["--json", "--osd-only", "--data-dir", str(tmp_path)])
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert "mcp" in payload["openscidesk"]
    tu = payload["openscidesk"]["mcp"]["tooluniverse"]
    assert tu["mode"] == "compact"
    assert tu["runtime_status"] == "not_installed"
    assert tu["ready"] is False
    assert isinstance(rc, int)
