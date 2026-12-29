"""Tests for curated biomedical MCP server templates."""

from __future__ import annotations

import copy
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.mcp_registry import lab_templates, routes

REPO = Path(__file__).resolve().parents[1]

EXPECTED_IDS = {
    "biomcp",
    "arxiv_scholar",
    "fetch_reader",
    "filesystem_ro",
}

REQUIRED_FIELDS = {
    "id",
    "title_zh",
    "title_en",
    "description_zh",
    "description_en",
    "category",
    "transport",
    "command",
    "args",
    "requires_api_key",
    "optional_env_keys",
    "recommended_for",
}


def test_catalog_is_valid_and_contains_expected_templates() -> None:
    assert lab_templates.validate_template_catalog() == []
    assert set(lab_templates.LAB_MCP_TEMPLATES) == EXPECTED_IDS
    for template_id, template in lab_templates.LAB_MCP_TEMPLATES.items():
        assert REQUIRED_FIELDS <= set(template)
        assert template["id"] == template_id
        assert template["transport"] == "stdio"
        assert template["requires_api_key"] is False
        assert template["recommended_for"]
        assert template["category"] in lab_templates.LAB_MCP_CATEGORIES


def test_catalog_template_specifics_match_documented_commands() -> None:
    catalog = lab_templates.LAB_MCP_TEMPLATES
    assert catalog["biomcp"]["command"] == "uvx"
    assert catalog["biomcp"]["args"] == [
        "--from",
        "biomcp-python==0.7.3",
        "biomcp",
        "run",
    ]
    assert catalog["biomcp"]["category"] == "biomedical"
    assert catalog["biomcp"]["optional_env_keys"] == ["NCI_API_KEY"]

    assert catalog["arxiv_scholar"]["command"] == "uvx"
    assert catalog["arxiv_scholar"]["args"] == ["arxiv-mcp-server==0.8.2"]
    assert catalog["arxiv_scholar"]["category"] == "literature"
    assert catalog["arxiv_scholar"]["optional_env_keys"] == []

    assert catalog["fetch_reader"]["command"] == "uvx"
    assert catalog["fetch_reader"]["args"] == ["mcp-server-fetch==2026.12.11"]
    assert catalog["fetch_reader"]["category"] == "utilities"
    assert catalog["fetch_reader"]["optional_env_keys"] == []

    assert catalog["filesystem_ro"]["command"] == "npx"
    assert catalog["filesystem_ro"]["args"] == [
        "-y",
        "@modelcontextprotocol/server-filesystem@2.5.0",
        "--read-only",
        "<LIBRARY_DIR>",
    ]
    assert catalog["filesystem_ro"]["category"] == "utilities"
    assert catalog["filesystem_ro"]["optional_env_keys"] == []


def test_read_only_library_template_really_starts_a_read_only_server() -> None:
    # Without the flag, server-filesystem offers write_file, edit_file and
    # delete_file on the shared lab library.  The version is pinned because
    # releases before the flag would treat it as a directory name.
    entry = lab_templates.build_mcp_json_config(["filesystem_ro"])["mcpServers"][
        "filesystem_ro"
    ]
    package = entry["args"].index("@modelcontextprotocol/server-filesystem@2.5.0")
    assert entry["args"][package + 1 :] == ["--read-only", "<LIBRARY_DIR>"]


def test_no_template_runs_a_package_name_nobody_has_published() -> None:
    # Packages checked against PyPI and npm on 2026-12-28.  uvx and npx run
    # whatever is published under the name, so a new template needs a new check.
    published = {
        "biomcp-python==0.7.3",
        "arxiv-mcp-server==0.8.2",
        "mcp-server-fetch==2026.12.11",
        "@modelcontextprotocol/server-filesystem@2.5.0",
    }
    for template in lab_templates.LAB_MCP_TEMPLATES.values():
        args = [arg for arg in template["args"] if arg not in ("-y", "--from")]
        assert args[0] in published, template["id"]


def test_every_exported_command_names_one_exact_version() -> None:
    exact = re.compile(r"(?:[a-z0-9-]+==|@?[a-z0-9-]+(?:/[a-z0-9-]+)?@)\d+(?:\.\d+)+")
    config = lab_templates.build_mcp_json_config(list(lab_templates.LAB_MCP_TEMPLATES))
    for server, entry in config["mcpServers"].items():
        assert sum(map(bool, map(exact.fullmatch, entry["args"]))) == 1, server


def test_list_templates_returns_deep_copies() -> None:
    listed = lab_templates.list_lab_mcp_templates()
    assert [item["id"] for item in listed] == list(
        lab_templates.LAB_MCP_TEMPLATES
    )
    listed[0]["title_zh"] = "mutated"
    listed[0]["args"].append("--evil")
    listed[0]["optional_env_keys"].clear()
    listed[0]["recommended_for"].append("mutated-role")
    assert lab_templates.LAB_MCP_TEMPLATES[listed[0]["id"]]["title_zh"] != "mutated"
    assert "--evil" not in lab_templates.LAB_MCP_TEMPLATES[listed[0]["id"]]["args"]
    assert lab_templates.LAB_MCP_TEMPLATES["biomcp"]["optional_env_keys"] == [
        "NCI_API_KEY"
    ]


def test_list_templates_category_filtering() -> None:
    literature = lab_templates.list_lab_mcp_templates("literature")
    assert {item["id"] for item in literature} == {"arxiv_scholar"}
    assert all(item["category"] == "literature" for item in literature)

    biomedical = lab_templates.list_lab_mcp_templates("biomedical")
    assert [item["id"] for item in biomedical] == ["biomcp"]

    utilities = lab_templates.list_lab_mcp_templates("utilities")
    assert {item["id"] for item in utilities} == {"fetch_reader", "filesystem_ro"}


def test_list_templates_rejects_unknown_category() -> None:
    with pytest.raises(ValueError):
        lab_templates.list_lab_mcp_templates("chemistry")
    with pytest.raises(ValueError):
        lab_templates.list_lab_mcp_templates("")


def test_get_template_returns_deep_copy_and_rejects_unknown_id() -> None:
    template = lab_templates.get_lab_mcp_template("biomcp")
    assert template == lab_templates.LAB_MCP_TEMPLATES["biomcp"]
    template["args"].append("--changed")
    template["optional_env_keys"].append("EXTRA_KEY")
    assert lab_templates.LAB_MCP_TEMPLATES["biomcp"]["args"] == [
        "--from",
        "biomcp-python==0.7.3",
        "biomcp",
        "run",
    ]
    assert lab_templates.LAB_MCP_TEMPLATES["biomcp"]["optional_env_keys"] == [
        "NCI_API_KEY"
    ]

    with pytest.raises(KeyError):
        lab_templates.get_lab_mcp_template("does_not_exist")


def test_build_config_emits_standard_mcp_json_schema() -> None:
    config = lab_templates.build_mcp_json_config(["arxiv_scholar", "fetch_reader"])
    assert config == {
        "mcpServers": {
            "arxiv_scholar": {
                "command": "uvx",
                "args": ["arxiv-mcp-server==0.8.2"],
            },
            "fetch_reader": {
                "command": "uvx",
                "args": ["mcp-server-fetch==2026.12.11"],
            },
        }
    }
    assert "env" not in config["mcpServers"]["arxiv_scholar"]

    config["mcpServers"]["arxiv_scholar"]["args"].append("--mutated")
    assert lab_templates.LAB_MCP_TEMPLATES["arxiv_scholar"]["args"] == [
        "arxiv-mcp-server==0.8.2"
    ]


def test_build_config_deduplicates_preserving_order_and_accepts_tuple() -> None:
    config = lab_templates.build_mcp_json_config(
        ("fetch_reader", "arxiv_scholar", "fetch_reader", "biomcp", "arxiv_scholar")
    )
    assert list(config["mcpServers"]) == ["fetch_reader", "arxiv_scholar", "biomcp"]


def test_build_config_includes_declared_env_values() -> None:
    config = lab_templates.build_mcp_json_config(
        ["arxiv_scholar", "biomcp"],
        env_values={
            "biomcp": {"NCI_API_KEY": "demo-nci-value"},
        },
    )
    assert "env" not in config["mcpServers"]["arxiv_scholar"]
    assert config["mcpServers"]["biomcp"]["env"] == {
        "NCI_API_KEY": "demo-nci-value"
    }


def test_build_config_redacts_secret_env_values() -> None:
    config = lab_templates.build_mcp_json_config(
        ["arxiv_scholar", "biomcp"],
        env_values={
            "biomcp": {"NCI_API_KEY": "demo-nci-value"},
        },
        redact_secrets=True,
    )
    assert config["mcpServers"]["biomcp"]["env"] == {"NCI_API_KEY": ""}
    assert "demo-nci-value" not in str(config)


def test_build_config_rejects_empty_and_unknown_template_ids() -> None:
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config([])
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(["unknown"])
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config("biomcp")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config([""])
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config([123])  # type: ignore[list-item]


def test_build_config_rejects_unknown_env_key_or_unselected_template() -> None:
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(
            ["biomcp"],
            env_values={"biomcp": {"UNDECLARED_KEY": "value"}},
        )
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(
            ["biomcp"],
            env_values={"biomcp": {"nci_api_key": "value"}},
        )
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(
            ["biomcp"],
            env_values={"templates": {"NCI_API_KEY": "value"}},
        )
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(
            ["arxiv_scholar"],
            env_values={"biomcp": {"NCI_API_KEY": "value"}},
        )
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(
            ["biomcp"],
            env_values={"biomcp": "not-a-mapping"},  # type: ignore[dict-item]
        )
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(
            ["biomcp"],
            env_values="not-a-mapping",  # type: ignore[arg-type]
        )


def test_build_config_rejects_non_string_and_control_char_env_values() -> None:
    with pytest.raises(ValueError):
        lab_templates.build_mcp_json_config(
            ["biomcp"],
            env_values={"biomcp": {"NCI_API_KEY": 123}},  # type: ignore[dict-item]
        )
    for bad_value in ("line\nbreak", "carriage\rreturn", "nul\x00byte", "del\x7f"):
        with pytest.raises(ValueError):
            lab_templates.build_mcp_json_config(
                ["biomcp"],
                env_values={"biomcp": {"NCI_API_KEY": bad_value}},
            )


def test_validate_template_catalog_reports_broken_entries() -> None:
    original = copy.deepcopy(lab_templates.LAB_MCP_TEMPLATES)
    try:
        broken = copy.deepcopy(original["biomcp"])
        broken.pop("title_en")
        broken["category"] = "not-a-category"
        broken["transport"] = "http"
        broken["args"] = "not-a-list"
        broken["requires_api_key"] = "no"
        broken["optional_env_keys"] = ["NCI_API_KEY", "NCI_API_KEY", "bad key"]
        broken["recommended_for"] = []
        lab_templates.LAB_MCP_TEMPLATES["biomcp"] = broken

        errors = lab_templates.validate_template_catalog()
        joined = "\n".join(errors)
        assert "missing required field 'title_en'" in joined
        assert "unknown category" in joined
        assert "transport must be 'stdio'" in joined
        assert "args must be a list" in joined
        assert "requires_api_key must be a bool" in joined
        assert "duplicate environment key" in joined
        assert "invalid environment key" in joined
        assert "recommended_for must be a non-empty list" in joined
    finally:
        lab_templates.LAB_MCP_TEMPLATES.clear()
        lab_templates.LAB_MCP_TEMPLATES.update(original)
    assert lab_templates.validate_template_catalog() == []


def test_module_imports_cleanly_with_pure_stdlib() -> None:
    script = (
        "import importlib, sys\n"
        "try:\n"
        "    importlib.import_module('pytest')\n"
        "except ModuleNotFoundError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('isolation check failed: third-party pytest is importable')\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "mod = importlib.import_module('openscidesk.mcp_registry.lab_templates')\n"
        "assert mod.validate_template_catalog() == []\n"
        "assert len(mod.list_lab_mcp_templates()) == 4\n"
        "print('STDLIB_OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "STDLIB_OK"


class _RouteHandler:
    def __init__(self, body=None) -> None:
        self.body = dict(body or {})
        self.payload = None
        self.status = 200
        self._team_identity = None

    def _body(self) -> dict:
        return self.body

    def _json(self, payload, status: int = 200) -> None:
        self.payload = payload
        self.status = status


def _call_route(method: str, sub: str, *, query=None, body=None):
    handler = _RouteHandler(body)
    handled = routes.handle(
        handler,
        method,
        sub,
        query or {},
        SimpleNamespace(team_mode=False),
        None,
        None,
    )
    assert handled is True
    return handler.status, handler.payload


def test_route_lists_all_templates_and_categories() -> None:
    status, payload = _call_route("GET", "/lab-templates")
    assert status == 200
    assert payload["ok"] is True
    assert [item["id"] for item in payload["templates"]] == list(
        lab_templates.LAB_MCP_TEMPLATES
    )
    assert payload["categories"] == sorted(lab_templates.LAB_MCP_CATEGORIES)


def test_route_filters_templates_by_category() -> None:
    status, payload = _call_route(
        "GET", "/lab-templates", query={"category": ["literature"]}
    )
    assert status == 200
    assert {item["id"] for item in payload["templates"]} == {
        "arxiv_scholar",
    }

    status, payload = _call_route(
        "GET", "/lab-templates", query={"category": "biomedical"}
    )
    assert status == 200
    assert [item["id"] for item in payload["templates"]] == ["biomcp"]
    assert payload["categories"] == sorted(lab_templates.LAB_MCP_CATEGORIES)


def test_route_rejects_invalid_category() -> None:
    status, payload = _call_route(
        "GET", "/lab-templates", query={"category": "chemistry"}
    )
    assert status == 400
    assert payload["code"] == "invalid_lab_mcp_category"
    assert "unknown lab MCP template category" in payload["error"]

    status, payload = _call_route("GET", "/lab-templates", query={"category": [""]})
    assert status == 400
    assert payload["code"] == "invalid_lab_mcp_category"


def test_route_exports_config_with_default_redaction() -> None:
    status, payload = _call_route(
        "POST",
        "/lab-templates/export",
        body={
            "template_ids": ["biomcp", "fetch_reader"],
            "env_values": {"biomcp": {"NCI_API_KEY": "demo-ncbi-secret"}},
        },
    )
    assert status == 200
    assert payload["ok"] is True
    config = payload["config"]
    assert list(config["mcpServers"]) == ["biomcp", "fetch_reader"]
    assert config["mcpServers"]["biomcp"]["env"] == {"NCI_API_KEY": ""}
    assert "demo-ncbi-secret" not in str(payload)


def test_route_export_respects_explicit_redaction_flag_and_rejects_non_bool() -> None:
    status, payload = _call_route(
        "POST",
        "/lab-templates/export",
        body={
            "template_ids": ["biomcp"],
            "env_values": {"biomcp": {"NCI_API_KEY": "demo-nci-value"}},
            "redact_secrets": False,
        },
    )
    assert status == 200
    assert payload["config"]["mcpServers"]["biomcp"]["env"] == {
        "NCI_API_KEY": "demo-nci-value"
    }

    status, payload = _call_route(
        "POST",
        "/lab-templates/export",
        body={"template_ids": ["biomcp"], "redact_secrets": "false"},
    )
    assert status == 400
    assert payload["code"] == "invalid_lab_mcp_export"


def test_route_export_rejects_invalid_ids_env_keys_and_control_chars() -> None:
    cases = [
        {"template_ids": []},
        {"template_ids": ["unknown"]},
        {"template_ids": "biomcp"},
        {
            "template_ids": ["biomcp"],
            "env_values": {"biomcp": {"UNDECLARED_KEY": "value"}},
        },
        {
            "template_ids": ["biomcp"],
            "env_values": {"biomcp": {"NCI_API_KEY": "line\nbreak"}},
        },
    ]
    for body in cases:
        status, payload = _call_route("POST", "/lab-templates/export", body=body)
        assert status == 400, body
        assert payload["code"] == "invalid_lab_mcp_export"
        assert payload["error"]
