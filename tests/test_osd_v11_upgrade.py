"""Offline contracts for the OpenSciDesk v1.1 backend."""

import base64
import io
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from openai4s.server.artifact_workbench import (
    WorkbenchError,
    format_located_annotations,
    normalize_locator,
)
from openai4s.server.gateway import _figure_with_pins, _format_annotations_block
from openai4s.store import Store
from openai4s.tools.science import ScienceListDatabasesTool, ScienceSearchTool
from openscidesk.connectors import ConnectorError
from openscidesk.connectors import routes as connector_routes
from openscidesk.connectors.unified_search import UnifiedScienceConnector
from openscidesk.connectors.web_pool import WebSearchPool, WebSearchPoolError
from openscidesk.mcp_registry import routes as mcp_routes
from tests.test_open_source_audit import repo as audit_repo

pytestmark = pytest.mark.stubbed_backend


class Handler:
    def __init__(self, body):
        self.body = body

    def _body(self):
        return self.body

    def _json(self, payload, status=200):
        self.payload, self.status = payload, status


def route(module, store, method, path, body=None):
    handler = Handler(body or {})
    assert module.handle(handler, method, path, {}, None, store, None)
    return handler.status, handler.payload


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / "v11.db")
    try:
        yield instance
    finally:
        instance.close()


def test_catalog_preferences(store):
    status, catalog = route(connector_routes, store, "GET", "/catalog")
    assert status == 200
    assert catalog["count"] == 62
    assert len(catalog["categories"]) == 6
    assert catalog["enabled_count"] == 21
    assert len({row["id"] for row in catalog["databases"]}) == 62
    assert {row["category"] for row in catalog["databases"]} == {
        "literature",
        "genomics",
        "omics",
        "proteins",
        "medchem_clinical",
        "repositories",
    }
    for row in catalog["databases"]:
        assert row["category_label_zh"] and row["category_label_en"]
        assert row["default_enabled"] == row["enabled"]
    runtime = SimpleNamespace(store=store, stage10_enabled=lambda: True)

    for body in (
        {"category": "literature", "enabled": True},
        {"id": "pubmed", "enabled": False},
    ):
        assert route(connector_routes, store, "PUT", "/preferences", body)[0] == 200
    listed = ScienceListDatabasesTool().execute(runtime, {"domain": "literature"})
    ids = {row["id"] for row in listed["databases"]}
    assert "pubmed" not in ids
    assert "medrxiv" in ids
    assert ScienceSearchTool().execute(
        runtime, {"database": "pubmed", "query": "TEST"}
    ) == {
        "error": "science_search: connector 'pubmed' is disabled. Enable it in Settings -> Connectors."
    }
    code, failure = route(
        connector_routes,
        store,
        "POST",
        "/search",
        {"database": "pubmed", "query": "test"},
    )
    assert code == 400 and "disabled in Settings" in failure["error"]
    assert (
        route(
            connector_routes,
            store,
            "PUT",
            "/preferences",
            {"category": "literature", "enabled": False},
        )[0]
        == 200
    )
    assert not UnifiedScienceConnector(store=store).is_enabled("medrxiv")
    assert (
        route(
            connector_routes,
            store,
            "PUT",
            "/preferences",
            {"enabled_ids": ["worldbank"]},
        )[1]["enabled_count"]
        == 1
    )
    assert UnifiedScienceConnector(store=store).is_enabled("worldbank")
    assert (
        route(connector_routes, store, "PUT", "/preferences", {"reset": True})[1][
            "enabled_count"
        ]
        == 21
    )
    assert (
        route(
            connector_routes,
            store,
            "PUT",
            "/preferences",
            {"id": "pubmed", "enabled": "false"},
        )[0]
        == 400
    )


def test_disabled_extended_adapter_before_fetch(store):
    def forbidden(*args, **kwargs):
        pytest.fail("disabled search reached the network transport")

    connector = UnifiedScienceConnector(
        store=store, enforce_preferences=True, transport=forbidden
    )
    with pytest.raises(ConnectorError, match="disabled in Settings"):
        connector.search("gnomad", "BRCA1")
    enum = ScienceSearchTool.parameters["properties"]["database"]["enum"]
    assert len(enum) == len(set(enum)) == 62


def test_brave_and_openalex_search_pool(store, monkeypatch):
    calls = []

    def transport(url, *, method, body, headers, timeout):
        calls.append((url, method))
        if urlsplit(url).hostname == "api.search.brave.com":
            assert method == "GET" and body is None
            assert headers == {
                "X-Subscription-Token": "test-value",
                "Accept": "application/json",
            }
            assert parse_qs(urlsplit(url).query) == {
                "q": ["cartilage repair"],
                "count": ["5"],
            }
            return {
                "web": {
                    "results": [
                        {
                            "description": "summary",
                            "title": "Paper",
                            "url": "https://example.org/article",
                        }
                    ]
                }
            }
        if urlsplit(url).hostname == "api.duckduckgo.com":
            return {}
        assert urlsplit(url).hostname == "api.openalex.org"
        assert parse_qs(urlsplit(url).query)["search"] == ["cartilage repair"]
        return {
            "results": [{"title": "Scholarly work", "id": "https://openalex.org/W123"}]
        }

    config = {
        "providers": [{"name": "brave", "keys": ["test-value"]}],
        "keyless_fallback": False,
    }
    pool = WebSearchPool(config, transport=transport)
    assert pool.search("cartilage repair")[0]["source"] == "brave"
    assert pool.to_config()["keyless_fallback"] is False
    pool.configure({"providers": [], "keyless_fallback": False})
    with pytest.raises(WebSearchPoolError):
        pool.search("cartilage repair")
    assert len(calls) == 1
    pool.configure({"providers": [], "keyless_fallback": True})
    monkeypatch.setattr(connector_routes, "_pool", lambda store: pool)
    code, payload = route(
        connector_routes,
        store,
        "POST",
        "/web-pool/test",
        {"query": "cartilage repair", "limit": 5},
    )
    assert code == 200 and payload["count"] == 1
    assert payload["results"][0]["source"] == "openalex"
    assert len(calls) == 3


@pytest.mark.parametrize("transport", ["stdio", "streamable_http"])
def test_mcp_routes_sync_to_native_store(store, transport):
    config = {"name": f"Test {transport}", "transport": transport}
    if transport == "stdio":
        config.update(
            command="python3", args=["-m", "some_module"], env={"MODE": "fixture"}
        )
    else:
        config.update(url="https://example.org/mcp", headers={"X-Example": "fixture"})
    status, payload = route(mcp_routes, store, "POST", "/servers", config)
    assert status == 201
    server = payload["server"]
    path = "/servers/" + server["id"]
    synced = [row for row in store.list_connectors() if row["name"] == config["name"]]
    assert len(synced) == 1 and synced[0]["enabled"]
    native_id = synced[0]["connector_id"]
    assert "fixture" not in json.dumps(server)
    for enabled in (False, True):
        assert route(mcp_routes, store, "PATCH", path, {"enabled": enabled})[0] == 200
        assert store.get_connector(native_id)["enabled"] is enabled
    if transport == "stdio":
        assert store.get_connector(native_id)["args"] == config["args"]
        assert route(mcp_routes, store, "PATCH", path, {"command": "python"})[0] == 200
        assert store.get_connector(native_id)["command"] == ["python"]
    else:
        from openai4s.server.gateway import _connector_launch_config

        launch = _connector_launch_config(None, store, store.get_connector(native_id))
        assert launch["transport"] == "streamable_http"
        assert launch["url"] == config["url"]
        assert launch["headers"] == config["headers"]
        edited = {"url": "https://example.org/changed", "headers": {"X-Example": "***"}}
        assert route(mcp_routes, store, "PATCH", path, edited)[0] == 200
        launch = _connector_launch_config(None, store, store.get_connector(native_id))
        assert launch["url"] == edited["url"]
        assert launch["headers"] == config["headers"]
    assert route(mcp_routes, store, "DELETE", path)[0] == 200
    assert store.get_connector(native_id) is None


@pytest.mark.parametrize(
    ("shape", "label", "outline"),
    [
        ("circle", "圈选区域", (100, 50)),
        ("rect", "框选区域", (60, 50)),
        ("lasso", "套索区域", (100, 50)),
    ],
)
def test_image_regions(shape, label, outline):
    image = pytest.importorskip("PIL.Image")
    raw_locator = {
        "shape": shape,
        "rel_x": 0.3,
        "rel_y": 0.25,
        "rel_w": 0.4,
        "rel_h": 0.5,
    }
    if shape == "lasso":
        raw_locator["points"] = [[0.3, 0.25], [0.7, 0.25], [0.5, 0.75]]
    locator = normalize_locator("image", raw_locator)
    anno = {
        "locator": json.dumps(locator),
        "rel_x": 0.5,
        "rel_y": 0.5,
        "kind": "image",
        "number": 1,
        "body": "Revise axis",
    }
    for formatter in (format_located_annotations, _format_annotations_block):
        prompt = formatter([anno])
        assert label in prompt and "x=30%~70%, y=25%~75%" in prompt
        assert "Revise axis" in prompt
    raw = io.BytesIO()
    image.new("RGB", (200, 200), "white").save(raw, format="PNG")
    encoded, mime = _figure_with_pins(raw.getvalue(), [anno])
    assert mime == "image/png"
    with image.open(io.BytesIO(base64.b64decode(encoded))) as composite:
        assert composite.getpixel(outline) == (214, 40, 40)
        assert composite.getpixel((100, 100)) == (255, 255, 255)


def test_invalid_regions_and_legacy_pins():
    assert normalize_locator("image", {"shape": "pin", "rel_x": 0.2, "rel_y": 0.8}) == {
        "rel_x": 0.2,
        "rel_y": 0.8,
    }
    locator = normalize_locator(
        "image", {"shape": "rect", "rel_x": -0.5, "rel_y": 2, "rel_w": 2, "rel_h": -0.5}
    )
    assert list(locator.values()) == ["rect", 0.0, 1.0, 1.0, 0.0]
    locator = normalize_locator("image", {"shape": "lasso", "points": [[0, 1]] * 130})
    assert len(locator["points"]) == 128
    for bad in (
        {"shape": "rect", "rel_w": float("inf")},
        {"shape": "lasso", "points": [[0], [0, 1], [1, 1]]},
    ):
        with pytest.raises(WorkbenchError):
            normalize_locator("image", bad)


def test_external_audit_blocklist(tmp_path, monkeypatch, audit_repo):
    import shutil

    from tests.test_open_source_audit import git, run_audit

    repo = audit_repo
    text = "synthetic" + "-audit-" + "fixture"
    (repo / "sample.py").write_text(f"# {text}\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Add fixture")
    blocklist = tmp_path / "blocklist.txt"
    blocklist.write_text(f"\n # comment\n ^# (?:{text})$\n", encoding="utf-8")
    monkeypatch.setenv("OSD_AUDIT_BLOCKLIST_FILE", str(blocklist))
    result = run_audit(repo, "--json")
    assert result.returncode == 1
    assert text not in result.stdout
    findings = json.loads(result.stdout)["findings"]
    assert {row["rule"] for row in findings} == {"owner-blocklist-1"}
    assert any(row["revision"] is None for row in findings)
    assert any(row["revision"] for row in findings)

    monkeypatch.delenv("OSD_AUDIT_BLOCKLIST_FILE")
    monkeypatch.setenv("HOME", str(tmp_path))
    default = tmp_path / ".openscidesk" / "owner-audit-blocklist.txt"
    default.parent.mkdir(exist_ok=True)
    shutil.copyfile(blocklist, default)
    result = run_audit(repo, "--json")
    assert result.returncode == 1
    assert {row["rule"] for row in json.loads(result.stdout)["findings"]} == {
        "owner-blocklist-1"
    }


@pytest.mark.parametrize(
    ("database", "response", "identifier", "method"),
    [
        (
            "gnomad",
            {"data": {"gene": {"gene_id": "ENSG123", "symbol": "BRCA1"}}},
            "ENSG123",
            "POST",
        ),
        (
            "opentargets",
            {
                "data": {
                    "search": {
                        "hits": [
                            {"id": "EFO_123", "name": "Condition", "entity": "disease"}
                        ]
                    }
                }
            },
            "EFO_123",
            "POST",
        ),
        ("dgidb", {"data": {"genes": {"nodes": [{"name": "BRCA1"}]}}}, "BRCA1", "POST"),
        (
            "cath",
            {"data": {"cath_id": "1.10.8.10", "classification_name": "Family"}},
            "1.10.8.10",
            "GET",
        ),
        (
            "regulomedb",
            {"variants": [{"spdi": "NC_1:1:C:G", "rsids": ["rs1"]}]},
            "NC_1:1:C:G",
            "GET",
        ),
        ("kegg", "map00010\tGlycolysis\n", "map00010", "GET"),
        ("worldbank", [{"page": 1}, [{"id": "GDP", "name": "GDP"}]], "GDP", "GET"),
    ],
)
def test_extended_wire_contract(database, response, identifier, method):
    def transport(url, **kwargs):
        assert kwargs["method"] == method
        assert kwargs["timeout"] == 12
        if method == "POST":
            payload = json.loads(kwargs["body"])
            assert "$q" in payload["query"]
            assert payload["variables"]["q"]
        return response

    result = UnifiedScienceConnector(transport=transport, timeout=12).search(
        database, "GDP"
    )
    assert result["count"] == 1
    (row,) = result["results"]
    assert {"id", "title", "type", "url", "source"} <= row.keys()
    assert row["id"] == identifier and row["source"] == database
    assert row["url"].startswith("https://")


def test_extended_upstream_failure_is_reported():
    def transport(*args, **kwargs):
        return {"errors": [{"message": "bad query"}]}

    connector = UnifiedScienceConnector(transport=transport)
    with pytest.raises(ConnectorError, match="GraphQL query"):
        connector.search("gnomad", "BRCA1")


def test_annotation_route_persists_region_with_workbench_flag_off(tmp_path):
    from tests.test_artifact_workbench import _call, _setup

    _, runner, handler, frame_id = _setup(tmp_path, workbench=False)
    try:
        artifact = runner.upload_artifact(
            {
                "frame_id": frame_id,
                "filename": "plot.png",
                "content_text": "test fixture",
            }
        )
        locator = {
            "shape": "rect",
            "rel_x": 0.2,
            "rel_y": 0.3,
            "rel_w": 0.3,
            "rel_h": 0.4,
        }
        status, data = _call(
            handler,
            "POST",
            f"/frames/{frame_id}/annotations",
            body={
                "artifact_id": artifact["artifact_id"],
                "locator": locator,
                "x": 0,
                "y": 0,
                "body": "Revise axis",
            },
        )
        assert status == 201
        annotation = data["annotation"]
        assert annotation["locator"] == locator
        assert annotation["x"] == pytest.approx(0.35)
        assert annotation["y"] == pytest.approx(0.50)
        status, listed = _call(handler, "GET", f"/frames/{frame_id}/annotations")
        assert status == 200
        assert listed["annotations"][0]["locator"] == locator
    finally:
        runner.close()


def test_mcp_import_recovers_older_setting_rows(store):
    from openscidesk.mcp_registry.manager import MCPRegistryManager

    class SettingsOnly:
        get_setting = store.get_setting
        set_setting = store.set_setting

    older = MCPRegistryManager(SettingsOnly()).create_server(
        {"name": "Older", "command": "python3"}
    )
    assert not store.list_connectors()
    MCPRegistryManager(store).import_mcp_config(
        {"mcpServers": {"New": {"url": "https://example.org/mcp"}}}
    )
    assert {row["name"] for row in store.list_connectors()} == {"Older", "New"}
    assert MCPRegistryManager(store).get_server(older["id"])["enabled"]


def test_new_apis_are_in_egress_allowlist():
    from openai4s.egress import domain_in_allowlist
    from openscidesk.connectors.extended_catalog import SOURCES

    for source in SOURCES.values():
        if source.endpoint:
            assert domain_in_allowlist(source.endpoint.format(query="test"))
    for host in ("api.search.brave.com", "api.exa.ai", "api.parallel.ai"):
        assert domain_in_allowlist(host)
        assert not domain_in_allowlist(f"sub.{host}")


def test_web_pool_preserve_keys(store):
    code, status = route(
        connector_routes,
        store,
        "PUT",
        "/web-pool",
        {
            "web_pool": {
                "providers": [{"name": "tavily", "enabled": True, "keys": ["k-secret"], "priority": 1}],
                "keyless_fallback": True,
            }
        },
    )
    assert code == 200
    assert status["web_pool"]["providers"][0]["key_count"] == 1

    code2, status2 = route(
        connector_routes,
        store,
        "PUT",
        "/web-pool",
        {
            "web_pool": {
                "providers": [{"name": "tavily", "enabled": True, "keys": [], "preserve_keys": True, "priority": 1}],
                "keyless_fallback": False,
            }
        },
    )
    assert code2 == 200
    assert status2["web_pool"]["keyless_fallback"] is False
    assert status2["web_pool"]["providers"][0]["key_count"] == 1


def test_prompt_synthesis_binds_pack_and_runbook(tmp_path, store):
    import sqlite3
    from openscidesk.domain_packs.registry import DomainPackRegistry
    from openscidesk.prompt_synthesis import build_session_context_addendum

    packs = DomainPackRegistry(tmp_path)
    packs.create_custom({"id": "test_pack", "name_en": "Fixture domain",
                         "system_rules": ["Verify example measurements"]})
    packs.bind("test_pack", project_id="proj-dock")
    store.set_setting(
        "osd.compute.runbooks",
        json.dumps({"ssh:cluster-a": {"scheduler": "none", "scratch_root": "/scratch/work", "memory_md": "Use conda env dock_env"}}),
    )
    kdb = sqlite3.connect(tmp_path / "osd_knowledge.db")
    kdb.execute(
        "CREATE TABLE osd_compute_runbooks (id INTEGER PRIMARY KEY, name TEXT, family TEXT, scheduler TEXT, scratch_root TEXT, memory_md TEXT)"
    )
    kdb.execute(
        "INSERT INTO osd_compute_runbooks (id, name, family, scheduler, scratch_root, memory_md) VALUES (1, ?, ?, ?, ?, ?)",
        ("ssh:cluster-b", "ssh", "slurm", "/scratch/b", "Use env sc_env"),
    )
    kdb.commit()
    kdb.close()

    addendum = build_session_context_addendum(
        cfg=SimpleNamespace(data_dir=tmp_path),
        store=store,
        project_id="proj-dock",
        session_id="sess-1",
    )
    for expected in (
        "Fixture domain",
        "ssh:cluster-a",
        "ssh:cluster-b",
        "dock_env",
        "sc_env",
        "BLUF",
        "[stated]",
        "[observed]",
        "[inferred]",
        "[hypothesis]",
        "deviations",
    ):
        assert expected in addendum



def test_mcp_probe_does_not_resurrect_deleted_server(store):
    from openscidesk.mcp_registry.manager import MCPRegistryManager

    manager = MCPRegistryManager(store)
    item = manager.create_server({"name": "Example", "command": "python3"})

    def prober(config):
        assert manager.delete_server(config["id"])
        return {"ok": True, "tools": []}

    assert MCPRegistryManager(store, prober=prober).probe_server(item["id"])["ok"]
    assert manager.get_server(item["id"]) is None
    assert not store.list_connectors()


def test_web_search_uses_migrated_pool_through_host(tmp_path, monkeypatch):
    from openai4s import webtools
    from openai4s.config import Config
    from openai4s.host_dispatch import HostDispatcher
    from openai4s.security.secret_broker import is_ref
    from openscidesk import connectors

    host = HostDispatcher(Config(data_dir=tmp_path), frame_id="osd-pool-test")
    host.store.seed_default_permission_rules()
    legacy = {"providers": [{"name": "parallel", "keys": ["token-a", "token-b"]}]}
    host.store.set_setting("osd.web_pool", json.dumps(legacy))
    seen = []

    def transport(url, *, headers, body, timeout, **kwargs):
        assert url == "https://api.parallel.ai/v1/search"
        assert json.loads(body)["search_queries"] == ["research question"]
        assert 0 < timeout <= 2
        seen.append(headers["x-api-key"])
        return {"results": [{"url": "https://example.org/a", "excerpts": ["observed"]}]}

    monkeypatch.setattr(connectors, "default_transport", transport)
    monkeypatch.setattr(webtools, "_identifier_route", lambda *args: None)
    try:
        for _ in range(2):
            result = host("web_search", [{"query": "research question", "timeout": 2}])
            assert result["source"] == "parallel" and result["count"] == 1
            assert result["results"][0]["snippet"] == "observed"
        assert seen == ["token-a", "token-b"]
        assert is_ref(host.store.get_setting("osd.web_pool"))
        status, payload = route(connector_routes, host.store, "GET", "/web-pool")
        assert status == 200 and "token-a" not in json.dumps(payload)
        host.store.set_permission_rule(
            scope="global", scope_id="", tool="web_search", pattern="*", decision="deny"
        )
        refused = host("web_search", [{"query": "research question"}])
        assert refused.get("error") and seen == ["token-a", "token-b"]
    finally:
        host.store.close()


def test_failed_web_pool_migration_preserves_legacy_keys(store, monkeypatch):
    from openscidesk.connectors.web_pool import configured_pool

    old = json.dumps({"providers": [{"name": "exa", "keys": ["old-key"]}]})
    store.set_setting("osd.web_pool", old)

    def unavailable(*args, **kwargs):
        raise RuntimeError("test broker offline")

    monkeypatch.setattr(store, "set_secret_setting", unavailable)
    with pytest.raises(WebSearchPoolError, match="unavailable"):
        configured_pool(store)
    assert store.get_setting("osd.web_pool") == old
