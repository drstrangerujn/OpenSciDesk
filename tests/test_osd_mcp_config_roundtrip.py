"""An exported MCP configuration must describe the same servers when imported."""

from __future__ import annotations

import json

import pytest

import openscidesk.mcp_registry.manager as registry_module
from openscidesk.mcp_registry.manager import MCPRegistryError, MCPRegistryManager


@pytest.fixture
def registry(monkeypatch):
    def fresh():
        monkeypatch.setattr(registry_module, "_MEMORY", {})
        return MCPRegistryManager()

    return fresh


def _stored(manager):
    return {row["name"]: row for row in manager._load()}


def test_an_executable_path_with_spaces_stays_one_word(registry):
    manager = registry()
    manager.import_mcp_config(
        {
            "mcpServers": {
                "node": {
                    "command": "/Applications/My Tools/node",
                    "args": ["server.js", "--root", "/data/my files"],
                }
            }
        }
    )
    row = _stored(manager)["node"]
    assert row["command"] + row["args"] == [
        "/Applications/My Tools/node",
        "server.js",
        "--root",
        "/data/my files",
    ]


def test_a_command_line_without_args_is_still_split(registry):
    manager = registry()
    manager.import_mcp_config({"mcpServers": {"a": {"command": "uvx arxiv-mcp"}}})
    assert _stored(manager)["a"]["command"] == ["uvx", "arxiv-mcp"]


def test_a_masked_value_is_reported_and_never_stored(registry):
    source = registry()
    source.create_server(
        {
            "name": "search",
            "command": ["uvx", "search"],
            "env": {"SEARCH_KEY": "example-value", "REGION": "eu"},
        }
    )
    source.create_server(
        {
            "name": "remote",
            "url": "https://mcp.example.org/v1",
            "headers": {"Authorization": "example-value"},
        }
    )
    exported = json.dumps(source.export_mcp_config())
    assert "example-value" not in exported

    target = registry()
    result = target.import_mcp_config(exported)

    rows = _stored(target)
    assert rows["search"]["env"] == {} and rows["remote"]["headers"] == {}
    assert result["missing_secrets"] == {
        "search": ["SEARCH_KEY", "REGION"],
        "remote": ["Authorization"],
    }


def test_the_timeout_survives_a_round_trip(registry):
    source = registry()
    source.create_server({"name": "slow", "command": ["slow"], "timeout": 240})
    exported = source.export_mcp_config(include_secrets=True)
    target = registry()
    target.import_mcp_config(exported)
    assert _stored(target)["slow"]["timeout"] == 240


def test_one_invalid_entry_imports_nothing(registry):
    manager = registry()
    with pytest.raises(MCPRegistryError):
        manager.import_mcp_config(
            {
                "mcpServers": {
                    "good": {"command": "uvx", "args": ["good"]},
                    "bad": {"url": "ftp://example.org"},
                }
            }
        )
    assert _stored(manager) == {}


def test_a_new_working_directory_drops_the_live_connection(tmp_path, monkeypatch):
    from openai4s.store import Store

    monkeypatch.setenv("OPENAI4S_SECRET_STORE", "plaintext")
    dropped: list[str] = []
    monkeypatch.setattr(
        MCPRegistryManager, "_disconnect", staticmethod(dropped.append)
    )
    manager = MCPRegistryManager(Store(tmp_path / "store.db"))
    manager.create_server({"name": "files", "command": ["files"], "cwd": "/one"})
    dropped.clear()
    manager.update_server("files", {"cwd": "/two"})
    assert dropped == ["osd-mcp-files"]
