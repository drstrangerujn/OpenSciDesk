"""Offline contracts for the Wave 2B connectors and MCP registry."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Mapping

import pytest

from openscidesk.connectors import HTTPResponse
from openscidesk.connectors.bio_extra import search_reactome
from openscidesk.connectors.crossref_retraction import doi_to_bibtex, verify_doi
from openscidesk.connectors.literature_ledger import LiteratureLedger
from openscidesk.connectors.pubmed_pmc import search_pubmed
from openscidesk.connectors.unified_search import (
    DELEGATED_DATABASES,
    RICH_IDS,
    UnifiedScienceConnector,
)
from openscidesk.connectors.web_pool import WebSearchPool
from openai4s.store import Store
from openscidesk.mcp_registry.manager import MCPRegistryManager

pytestmark = pytest.mark.stubbed_backend


class MappedTransport:
    """Route each URL to a canned body without touching the network."""

    def __init__(self, resolver):
        self._resolver = resolver
        self.calls: list[str] = []

    def __call__(self, url, *, method="GET", headers=None, body=None, timeout=30.0):
        self.calls.append(url)
        value = self._resolver(url, method=method, headers=headers or {}, body=body)
        if isinstance(value, HTTPResponse):
            return value
        if isinstance(value, tuple):
            return HTTPResponse(value[0], value[1])
        return HTTPResponse(200, value)


class FakeHandler:
    def __init__(self, body: Mapping[str, Any] | None = None) -> None:
        self.body = dict(body or {})
        self.payload: Any = None
        self.status = 200

    def _json(self, payload, code: int = 200) -> None:
        self.payload = payload
        self.status = code

    def _body(self) -> dict:
        return self.body


PUBMED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>12345</PMID>
      <Article>
        <Journal>
          <Title>Journal of Reproducible Tests</Title>
          <JournalIssue><PubDate><Year>2021</Year></PubDate></JournalIssue>
        </Journal>
        <ArticleTitle>A study of <i>retracted</i> things</ArticleTitle>
        <Abstract>
          <AbstractText Label="BACKGROUND">First part.</AbstractText>
          <AbstractText>Second part.</AbstractText>
        </Abstract>
        <AuthorList>
          <Author><LastName>Doe</LastName><Initials>J</Initials></Author>
        </AuthorList>
        <PublicationTypeList>
          <PublicationType>Retracted Publication</PublicationType>
          <PublicationType>Journal Article</PublicationType>
        </PublicationTypeList>
      </Article>
      <MeshHeadingList>
        <MeshHeading><DescriptorName>Neoplasms</DescriptorName></MeshHeading>
      </MeshHeadingList>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="doi">10.1000/XYZ</ArticleId>
        <ArticleId IdType="pmc">PMC999</ArticleId>
      </ArticleIdList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>
"""

PUBMED_SEARCH = json.dumps({"esearchresult": {"count": "1", "idlist": ["12345"]}})

CROSSREF_MESSAGE = {
    "status": "ok",
    "message": {
        "DOI": "10.1000/ABC",
        "title": ["A retracted paper"],
        "author": [{"family": "Doe", "given": "Jane"}],
        "container-title": ["Journal of Tests"],
        "issued": {"date-parts": [[2020]]},
        "type": "journal-article",
        "is-referenced-by-count": 7,
        "update-to": [{"type": "retraction", "DOI": "10.1000/RETRACT"}],
    },
}


def _pubmed_transport() -> MappedTransport:
    def resolve(url, **_kwargs):
        if "esearch.fcgi" in url:
            return PUBMED_SEARCH
        if "efetch.fcgi" in url:
            return PUBMED_XML
        raise AssertionError(url)

    return MappedTransport(resolve)


def test_all_databases_are_enabled_out_of_the_box():
    connector = UnifiedScienceConnector()
    catalog = connector.list_databases()

    assert catalog["count"] >= 18
    ids = {row["id"] for row in catalog["databases"]}
    assert set(DELEGATED_DATABASES) <= ids
    assert set(RICH_IDS) <= ids
    assert all(row["enabled"] for row in catalog["databases"])
    assert all(row["default_enabled"] for row in catalog["databases"])


def test_pubmed_xml_parses_mesh_abstract_and_retraction():
    transport = _pubmed_transport()
    records = search_pubmed("retracted things", limit=5, transport=transport)

    assert len(records) == 1
    record = records[0]
    assert record["pmid"] == "12345"
    assert record["pmcid"] == "PMC999"
    assert record["doi"] == "10.1000/xyz"
    assert "retracted" in record["title"]
    assert record["authors"] == ["Doe, J"]
    assert record["journal"] == "Journal of Reproducible Tests"
    assert record["year"] == "2021"
    assert record["mesh_terms"] == ["Neoplasms"]
    assert "BACKGROUND: First part." in record["abstract"]
    assert "Second part." in record["abstract"]
    assert record["is_retracted"] is True
    assert "retracted publication" in record["retraction_detail"].lower()


def test_crossref_detects_update_to_retraction_and_emits_bibtex():
    transport = MappedTransport(lambda *_args, **_kwargs: json.dumps(CROSSREF_MESSAGE))
    record = verify_doi("https://doi.org/10.1000/ABC", transport=transport)

    assert record["doi"] == "10.1000/abc"
    # PR #48: `update-to` pointing to a different DOI identifies a retraction notice,
    # not a retracted article.
    assert record["is_retracted"] is False
    assert record["is_retraction_notice"] is True
    assert "retraction" in record["retraction_detail"]
    assert record["is_referenced_by_count"] == 7
    assert record["year"] == "2020"

    bib = doi_to_bibtex(record)
    assert bib.startswith("@article{")
    assert "title = {A retracted paper}" in bib
    assert "author = {Doe, Jane}" in bib
    assert "doi = {10.1000/abc}" in bib
    assert "note = {Retraction notice}" in bib


def test_ledger_deduplicates_and_exports_bibtex_and_ris(tmp_path):
    ledger = LiteratureLedger()
    pubmed_record = {
        "pmid": "1",
        "doi": "10.1000/shared",
        "title": "Shared finding",
        "authors": ["Doe, Jane"],
        "year": "2020",
        "journal": "Journal of Tests",
        "source": "pubmed",
        "is_retracted": False,
    }
    crossref_record = {
        "doi": "https://doi.org/10.1000/SHARED",
        "title": "Shared finding",
        "authors": ["Doe, Jane"],
        "year": "2020",
        "journal": "Journal of Tests",
        "source": "crossref",
    }
    biorxiv_record = {
        "title": "Shared finding",
        "authors": ["Doe, Jane"],
        "year": "2020",
        "type": "preprint",
        "source": "biorxiv",
    }
    ledger.add(pubmed_record)
    ledger.add(crossref_record)
    ledger.add(biorxiv_record)

    assert len(ledger) == 1
    entry = ledger.entries[0]
    assert set(entry["sources"]) >= {"pubmed", "crossref", "biorxiv"}
    assert entry["evidence_tier"] is None

    bib = ledger.export_bibtex()
    ris = ledger.export_ris()
    assert bib.count("@article{") == 1
    assert "TY  - JOUR" in ris
    assert "DO  - 10.1000/shared" in ris

    path = tmp_path / "ledger.jsonl"
    ledger.save(path)
    reloaded = LiteratureLedger(path)
    assert len(reloaded) == 1
    assert reloaded.entries[0]["doi"] == "10.1000/shared"

    ledger.add(
        {
            "title": "A retracted result",
            "authors": ["Roe, Richard"],
            "year": "2022",
            "is_retracted": True,
            "source": "crossref",
        }
    )
    assert ledger.entries[-1]["evidence_tier"] == "retracted"


def test_web_pool_rotates_keys_and_fails_over_on_429():
    class PoolTransport:
        def __init__(self) -> None:
            self.seen: list[str] = []

        def __call__(self, url, *, method="GET", headers=None, body=None, timeout=30.0):
            payload = json.loads(body)
            key = payload.get("api_key")
            self.seen.append(key)
            if key == "key-one":
                return HTTPResponse(429, '{"error": "rate limited"}')
            return HTTPResponse(
                200,
                json.dumps(
                    {
                        "results": [
                            {"title": "Result", "url": "https://example.org/a", "content": "snippet"}
                        ]
                    }
                ),
            )

    transport = PoolTransport()
    pool = WebSearchPool(
        [{"name": "tavily", "keys": ["key-one", "key-two", "key-three"]}],
        transport=transport,
    )

    hits = pool.search("evidence")
    assert transport.seen == ["key-one", "key-two"]
    assert hits == [
        {
            "title": "Result",
            "url": "https://example.org/a",
            "snippet": "snippet",
            "source": "tavily",
        }
    ]
    rendered = json.dumps(hits) + json.dumps(pool.status())
    assert "key-one" not in rendered
    assert "key-two" not in rendered
    assert "***" in rendered

    pool.search("more evidence")
    assert transport.seen == ["key-one", "key-two", "key-three"]


def test_mcp_registry_import_masks_secrets_and_probes_stdio(tmp_path):
    manager = MCPRegistryManager(Store(tmp_path / "registry.db"))
    imported = manager.import_mcp_config(
        json.dumps(
            {
                "mcpServers": {
                    "PubMed": {
                        "command": ["npx", "-y", "pubmed-mcp"],
                        "env": {"NCBI_API_KEY": "super-secret-value"},
                    },
                    "Remote": {
                        "transport": "streamable_http",
                        "url": "https://example.invalid/mcp",
                        "headers": {"Authorization": "Bearer super-secret-value"},
                    },
                }
            }
        )
    )
    assert imported["imported"] == 2

    listed = manager.list_servers()
    rendered = json.dumps(listed)
    assert "super-secret-value" not in rendered
    by_name = {row["name"]: row for row in listed}
    assert by_name["PubMed"]["env"]["NCBI_API_KEY"] == "***"
    assert by_name["Remote"]["headers"]["Authorization"] == "***"

    masked_export = json.dumps(manager.export_mcp_config())
    assert "super-secret-value" not in masked_export
    raw_export = manager.export_mcp_config(include_secrets=True)
    assert raw_export["mcpServers"]["PubMed"]["env"]["NCBI_API_KEY"] == "super-secret-value"

    example = manager.create_server(
        {
            "name": "Example",
            "transport": "stdio",
            "command": [sys.executable, str(Path(__file__).parent / "fixtures" / "stdio_echo_server.py")],
            "timeout": 20,
        }
    )
    result = manager.probe_server(example["id"])
    assert result["ok"] is True
    names = {tool["name"] for tool in result["tools"]}
    assert {"echo", "now", "calc", "random_int"} <= names

    updated = manager.set_tool_enabled(example["id"], "calc", False)
    assert manager.tool_enabled(updated, "calc") is False
    calc = next(tool for tool in updated["tools"] if tool["name"] == "calc")
    assert calc["enabled"] is False

    reenabled = manager.set_tool_enabled(example["id"], "calc", True)
    assert manager.tool_enabled(reenabled, "calc") is True


def test_registry_migrates_legacy_credentials_and_enforces_tool_selection(tmp_path):
    from openai4s.host.mcp import MCPService
    from openai4s.mcp_client import MCPManager, manager as native_manager
    from openai4s.server.gateway import _connector_launch_config
    from openai4s.config import Config

    store = Store(tmp_path / "registry.db")
    registry = MCPRegistryManager(store)
    command = [sys.executable, str(Path(__file__).parent / "fixtures" / "stdio_echo_server.py")]
    legacy = registry._normalize({"name": "Echo", "command": command, "env": {"TOKEN": "offline-value"}})
    store.set_setting("osd.mcp_servers", json.dumps([legacy]))
    try:
        registry.migrate_legacy_secrets()
        record = json.loads(store.get_setting("osd.mcp_servers"))
        assert "offline-value" not in json.dumps(record)
        assert record["credentials"].startswith("secret://")
        assert registry.export_mcp_config(include_secrets=True)["mcpServers"]["Echo"]["env"]["TOKEN"] == "offline-value"
        registry.update_server("echo", {"enabled_tools": ["now"]})
        host = MCPService(store)
        assert [tool["name"] for tool in host.tools("osd-mcp-echo")["tools"]] == ["now"]
        assert "disabled" in host.call({"server": "osd-mcp-echo", "tool": "echo", "args": {}})["error"]
        assert "error" not in host.call({"server": "osd-mcp-echo", "tool": "now", "args": {}})
        gateway_config = _connector_launch_config(Config(data_dir=tmp_path), store, store.get_connector("osd-mcp-echo"))
        assert [tool["name"] for tool in MCPManager().probe(gateway_config)["tools"]] == ["now"]
        registry.delete_server("echo")
        assert store.secrets.get(record["credentials"]) is None
    finally:
        native_manager().disconnect("osd-mcp-echo")
        store.close()


def test_connector_and_mcp_routes_answer_expected_shapes(tmp_path):
    from openscidesk.connectors import routes as connector_routes
    from openscidesk.mcp_registry import routes as mcp_routes

    handler = FakeHandler()
    assert connector_routes.handle(handler, "GET", "/catalog", {}, None, None, None) is True
    assert handler.payload["count"] >= 18
    assert handler.payload["web_pool"]["keyless_fallback"] is True

    store = Store(tmp_path / "mcp-routes.db")
    handler = FakeHandler()
    assert mcp_routes.handle(handler, "GET", "/presets", {}, None, store, None) is True
    assert handler.payload["count"] >= 1
    assert handler.payload["presets"][0]["id"] == "tooluniverse"
    handler = FakeHandler({"preset": "pubmed-mcp"})
    assert mcp_routes.handle(handler, "POST", "/servers", {}, None, store, None)
    assert handler.payload["code"] == "unknown_preset"

    handler = FakeHandler(
        {"mcpServers": {"Local": {"command": ["python3", "-m", "server"], "env": {"TOKEN": "x"}}}}
    )
    assert mcp_routes.handle(handler, "POST", "/import-json", {}, None, store, None) is True
    assert handler.payload["imported"] == 1

    handler = FakeHandler()
    assert mcp_routes.handle(handler, "GET", "/servers", {}, None, store, None) is True
    assert handler.payload["count"] == 1
    assert "x" not in json.dumps(handler.payload)


def test_reactome_normalizes_grouped_entries():
    transport = MappedTransport(
        lambda *_args, **_kwargs: json.dumps(
            {
                "results": [
                    {
                        "entries": [
                            {
                                "stId": "R-HSA-109582",
                                "name": "Hemostasis",
                                "exactType": "Pathway",
                                "species": ["Homo sapiens"],
                            }
                        ]
                    }
                ]
            }
        )
    )
    rows = search_reactome("hemostasis", transport=transport)
    assert rows == [
        {
            "id": "R-HSA-109582",
            "name": "Hemostasis",
            "schema_class": "Pathway",
            "species": "Homo sapiens",
            "type": "pathway",
            "source": "reactome",
            "url": "https://reactome.org/content/detail/R-HSA-109582",
        }
    ]
