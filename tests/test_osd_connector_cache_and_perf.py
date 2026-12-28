"""Offline tests for connector caching, 429/503 retries, S2 key, and parallel review."""

from __future__ import annotations

import json
import threading
import time

import pytest

from openscidesk.connectors import ConnectorHTTPError, HTTPResponse, request
from openscidesk.connectors import routes as connector_routes
from openscidesk.connectors.cache import ConnectorResultCache, make_cache_key
from openscidesk.connectors.scholarly_extra import search_semanticscholar
from openscidesk.connectors.unified_search import UnifiedScienceConnector

pytestmark = pytest.mark.stubbed_backend


class _FakeHandler:
    def __init__(self, body=None):
        self.body = dict(body or {})
        self.payload = None
        self.status = 200

    def _json(self, payload, code=200):
        self.payload = payload
        self.status = code

    def _body(self):
        return self.body


def test_connector_result_cache_persists_expires_and_evicts(tmp_path):
    db = tmp_path / "connector_cache.db"
    cache = ConnectorResultCache(db, max_memory=2, max_rows=2)
    cache.set("k1", {"n": 1}, ttl_s=60)
    cache.set("k2", {"n": 2}, ttl_s=60)
    assert cache.get("k1") == {"n": 1}

    # New instance reads persisted SQLite row
    reopened = ConnectorResultCache(db, max_memory=2, max_rows=2)
    assert reopened.get("k1") == {"n": 1}

    # Inserting a 3rd entry evicts the least-recently-used row (k2)
    time.sleep(0.01)
    reopened.set("k3", {"n": 3}, ttl_s=60)
    assert reopened.get("k2") is None
    assert reopened.get("k3") == {"n": 3}

    # TTL expiration
    reopened.set("short", {"n": 9}, ttl_s=0.05)
    time.sleep(0.08)
    assert reopened.get("short") is None

    assert make_cache_key("search", "PubMed", "a  b", 10, {"y": 1}) == make_cache_key(
        "search", "pubmed", "a b", 10, {"y": 1}
    )


def test_unified_search_uses_cache_and_skips_errors(tmp_path):
    cache = ConnectorResultCache(tmp_path / "cache.db")
    calls = 0

    def _transport(url, **_kwargs):
        nonlocal calls
        calls += 1
        if "fail" in url:
            return HTTPResponse(500, "boom")
        return HTTPResponse(
            200,
            json.dumps(
                {
                    "status": "ok",
                    "message": {
                        "items": [
                            {
                                "DOI": "10.1000/cached",
                                "title": ["Cached work"],
                                "author": [{"family": "Doe", "given": "J"}],
                                "issued": {"date-parts": [[2025]]},
                            }
                        ]
                    },
                }
            ),
        )

    connector = UnifiedScienceConnector(transport=_transport, cache=cache)
    first = connector.search("crossref", "cached query", limit=5)
    second = connector.search("crossref", "cached query", limit=5)
    assert calls == 1
    assert first.get("cached") is None
    assert second.get("cached") is True
    assert second["results"] == first["results"]

    with pytest.raises(ConnectorHTTPError):
        connector.search("crossref", "fail query", limit=5)
    assert calls == 2
    with pytest.raises(ConnectorHTTPError):
        connector.search("crossref", "fail query", limit=5)
    assert calls == 3


def test_request_retries_429_and_503_but_not_404(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("openscidesk.connectors.time.sleep", lambda s: sleeps.append(s))

    attempts = 0

    def _flaky(_url, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return HTTPResponse(429, "rate limited", headers={"Retry-After": "0.5"})
        if attempts == 2:
            return HTTPResponse(503, "busy", headers={})
        return HTTPResponse(200, '{"ok": true}')

    resp = request("https://example.org/api", transport=_flaky, retries=2)
    assert resp.status == 200
    assert attempts == 3
    assert sleeps == [0.5, 1.5]

    calls_404 = 0

    def _not_found(_url, **_kwargs):
        nonlocal calls_404
        calls_404 += 1
        return HTTPResponse(404, "missing")

    with pytest.raises(ConnectorHTTPError) as exc:
        request("https://example.org/missing", transport=_not_found, retries=2)
    assert exc.value.status == 404
    assert calls_404 == 1


def test_semanticscholar_forwards_api_key_header(monkeypatch):
    seen_headers: list[dict] = []

    def _transport(_url, *, headers=None, **_kwargs):
        seen_headers.append(dict(headers or {}))
        return HTTPResponse(200, json.dumps({"data": []}))

    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "s2-secret-key")
    search_semanticscholar("single cell", limit=3, transport=_transport)
    assert seen_headers == [{"x-api-key": "s2-secret-key"}]

    monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY", raising=False)
    search_semanticscholar("single cell", limit=3, transport=_transport)
    assert seen_headers[-1] == {}


def test_literature_review_runs_parallel_and_preserves_order(monkeypatch):
    lock = threading.Lock()
    active = 0
    max_active = 0

    class _SlowConnector:
        def __init__(self, **_kwargs):
            pass

        def search(self, name, query, limit=10):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.08 if name == "pubmed" else 0.04)
                return {
                    "database": name,
                    "count": 1,
                    "results": [
                        {
                            "doi": f"10.1000/{name}",
                            "title": f"Paper from {name}",
                            "authors": ["Doe, J"],
                            "year": "2025",
                            "source": name,
                        }
                    ],
                }
            finally:
                with lock:
                    active -= 1

    monkeypatch.setattr(connector_routes, "UnifiedScienceConnector", _SlowConnector)
    handler = _FakeHandler({"query": "osteoarthritis", "databases": ["pubmed", "crossref", "openalex"]})
    assert connector_routes.handle(handler, "POST", "/literature-review", {}, None, None, None) is True
    assert max_active >= 2
    assert list(handler.payload["databases"].keys()) == ["pubmed", "crossref", "openalex"]
    assert [row["doi"] for row in handler.payload["records"]] == [
        "10.1000/pubmed",
        "10.1000/crossref",
        "10.1000/openalex",
    ]
