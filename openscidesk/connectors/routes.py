"""Dynamic HTTP routes for the unified connector catalog.

The gateway hands this module the path after ``/osd/connectors``, so every
comparison below is against a leading-slash suffix such as ``/catalog``.
"""

from __future__ import annotations

import hashlib
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

from openai4s.host.science import ScienceConnectorError

from . import ConnectorError
from .literature_ledger import LiteratureLedger
from .state import ConnectorPreferences
from .unified_search import (
    ALL_CONNECTOR_IDS,
    CATEGORIES,
    DELEGATED_DATABASES,
    RICH_IDS,
    UnifiedScienceConnector,
)
from .web_pool import WebSearchPool, WebSearchPoolError, configured_pool, save_pool

__all__ = ["handle"]

_LEDGER_DIR = "literature-ledgers"
_MEMORY: dict[str, str] = {}
_FALLBACK_STORE = SimpleNamespace(
    get_setting=_MEMORY.get, set_setting=_MEMORY.__setitem__
)
_DEFAULT_REVIEW_SOURCES = ("pubmed", "crossref", "semanticscholar", "openalex", "biorxiv")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]{1,64}")
#: A review reads a ledger, adds to it and writes it back.
_LEDGER_LOCK = threading.Lock()


def _json(handler: Any, payload: Any, status: int = 200) -> None:
    handler._json(payload, status)


def _error(handler: Any, message: str, status: int = 400, code: str = "invalid_request") -> None:
    _json(handler, {"error": str(message), "code": code}, status)


def _body(handler: Any) -> dict:
    reader = getattr(handler, "_body", None)
    if callable(reader):
        value = reader()
        return value if isinstance(value, dict) else {}
    return {}


def _pool(store: Any) -> WebSearchPool:
    return configured_pool(store) or WebSearchPool()


def _int(value: Any, default: int, *, name: str, minimum: int = 1, maximum: int = 50) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise ConnectorError(f"{name} must be an integer") from error
    if not minimum <= number <= maximum:
        raise ConnectorError(f"{name} must be between {minimum} and {maximum}")
    return number


def _scope_path(store: Any, scope: str) -> Path | None:
    if not scope:
        return None
    safe = _SAFE_NAME.sub("_", scope)[:64]
    if safe != scope:
        # Two scopes must not share a file because their names were cut alike.
        digest = hashlib.sha256(scope.encode("utf-8", "surrogatepass")).hexdigest()
        safe = f"{safe[:47]}-{digest[:16]}"
    db_path = getattr(store, "db_path", None) if store is not None else None
    base = Path(db_path).parent if db_path is not None else Path.cwd() / ".openscidesk"
    return base / _LEDGER_DIR / f"{safe}.jsonl"


def _may_use_ledger(handler: Any, store: Any, project: str, session: str) -> bool:
    """A review shows the whole ledger of its scope, and adds to it."""
    from openai4s.server.team_policy import may_control_session, may_read_project

    identity = getattr(handler, "_team_identity", None)
    if project:
        return may_read_project(store, identity, project)
    return not session or may_control_session(store, identity, session)


def _catalog(store: Any) -> dict[str, Any]:
    connector = UnifiedScienceConnector(store=store)
    catalog = connector.list_databases()
    databases = catalog["databases"]
    return {
        "count": len(databases),
        "enabled_count": sum(1 for row in databases if row.get("enabled")),
        "databases": databases,
        "categories": [
            {
                "id": category,
                "label_zh": zh,
                "label_en": en,
                "count": sum(row["category"] == category for row in databases),
                "enabled_count": sum(
                    row["category"] == category and row["enabled"] for row in databases
                ),
            }
            for category, (zh, en) in CATEGORIES.items()
        ],
        "delegated": list(DELEGATED_DATABASES),
        "rich": list(RICH_IDS),
        "web_pool": _pool(store).status(),
    }


def _update_preferences(preferences: ConnectorPreferences, body: dict) -> None:
    if body.keys() == {"id", "enabled"} and isinstance(body["id"], str):
        preferences.set_enabled(body["id"], body["enabled"])
    elif body.keys() == {"category", "enabled"} and isinstance(body["category"], str):
        preferences.set_category_enabled(body["category"], body["enabled"])
    elif body.keys() == {"enabled_ids"} and isinstance(body["enabled_ids"], list):
        selected = body["enabled_ids"]
        if any(
            not isinstance(item, str) or item not in ALL_CONNECTOR_IDS
            for item in selected
        ):
            raise ConnectorError("enabled_ids must contain known connector IDs")
        preferences.set_many(
            {identifier: identifier in selected for identifier in ALL_CONNECTOR_IDS}
        )
    elif body.keys() == {"reset"} and body["reset"] is True:
        preferences.reset()
    else:
        raise ConnectorError(
            "expected id or category with enabled, enabled_ids, or reset=true"
        )


def handle(
    handler: Any,
    method: str,
    sub: str,
    query: Mapping[str, Any],
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    del cfg, runner
    if store is None:
        store = _FALLBACK_STORE

    # One settings key decides which databases every member's agent may
    # search and what the catalog renders, so the write is the group's --
    # the same class as the web-pool credentials below. Reads stay open.
    if sub == "/preferences" and method == "PUT":
        from openai4s.server.team_policy import may_change_instance_config

        if not may_change_instance_config(handler):
            _error(handler, "administrator permission required", 403, "forbidden")
            return True

    if sub in ("", "/", "/catalog") and method == "GET":
        _json(handler, _catalog(store))
        return True

    if sub == "/preferences" and method == "PUT":
        try:
            _update_preferences(ConnectorPreferences(store), _body(handler))
        except ConnectorError as error:
            _error(handler, str(error))
            return True
        _json(handler, _catalog(store))
        return True

    if sub == "/search" and method == "POST":
        body = _body(handler)
        try:
            database = str(body.get("database") or "").strip()
            if not database:
                raise ConnectorError("database is required")
            result = UnifiedScienceConnector(
                store=store, enforce_preferences=True
            ).search(
                database,
                str(body.get("query") or ""),
                limit=_int(body.get("limit"), 10, name="limit"),
                filters=(
                    body.get("filters") if isinstance(body.get("filters"), dict) else {}
                ),
            )
        except (ConnectorError, ScienceConnectorError, ValueError) as error:
            _error(handler, str(error), 400, "connector_error")
            return True
        _json(handler, result)
        return True

    if sub == "/verify-citation" and method == "POST":
        body = _body(handler)
        doi = str(body.get("doi") or "").strip()
        pmid = str(body.get("pmid") or "").strip()
        try:
            if doi:
                result = UnifiedScienceConnector().verify_citation("doi", doi)
            elif pmid:
                result = UnifiedScienceConnector().verify_citation("pmid", pmid)
            else:
                raise ConnectorError("doi or pmid is required")
        except (ConnectorError, ScienceConnectorError, ValueError) as error:
            _error(handler, str(error), 404 if "not found" in str(error).lower() else 400, "citation_error")
            return True
        _json(handler, result)
        return True

    if sub == "/literature-review" and method == "POST":
        body = _body(handler)
        try:
            text = " ".join(str(body.get("query") or "").split())
            if not text:
                raise ConnectorError("query is required")
            limit = _int(body.get("limit"), 10, name="limit")
            requested = body.get("databases") or list(_DEFAULT_REVIEW_SOURCES)
            if not isinstance(requested, (list, tuple)):
                raise ConnectorError("databases must be a list")
        except ConnectorError as error:
            _error(handler, str(error), 400, "invalid_request")
            return True

        project = str(body.get("project") or body.get("project_id") or "")
        session = str(body.get("session") or body.get("session_id") or "")
        if not _may_use_ledger(handler, store, project, session):
            _error(handler, "project or session not found", 404, "not_found")
            return True
        path = _scope_path(store, project or session)
        connector = UnifiedScienceConnector(store=store, enforce_preferences=True)
        names = [
            name
            for name in (str(database or "").strip().lower() for database in requested)
            if name
        ]
        by_source: dict[str, Any] = {}
        fetched: dict[int, tuple[str, dict[str, Any] | None, str | None]] = {}

        def _query_one(index: int, name: str) -> tuple[int, str, dict[str, Any] | None, str | None]:
            try:
                return index, name, connector.search(name, text, limit=limit), None
            except (ConnectorError, ScienceConnectorError) as error:
                return index, name, None, str(error)

        if len(names) > 1:
            with ThreadPoolExecutor(max_workers=min(5, len(names))) as pool:
                futures = [pool.submit(_query_one, idx, name) for idx, name in enumerate(names)]
                for future in futures:
                    idx, name, result, err = future.result()
                    fetched[idx] = (name, result, err)
        elif names:
            idx, name, result, err = _query_one(0, names[0])
            fetched[idx] = (name, result, err)

        with _LEDGER_LOCK:
            ledger = LiteratureLedger(path)
            for idx in range(len(names)):
                name, result, err = fetched[idx]
                if err is not None or result is None:
                    by_source[name] = {"count": 0, "error": err or "search failed"}
                    continue
                ledger.add_result(result, source=name)
                by_source[name] = {"count": len(result.get("results") or [])}
            if path is not None:
                ledger.save(path)
        _json(
            handler,
            {
                "query": text,
                "databases": by_source,
                "count": len(ledger),
                "records": ledger.to_dicts(),
                "bibtex": ledger.export_bibtex(),
                "ris": ledger.export_ris(),
                "ledger_path": f"{_LEDGER_DIR}/{path.name}" if path is not None else None,
            },
        )
        return True

    if sub == "/web-pool/test" and method == "POST":
        body = _body(handler)
        try:
            if not isinstance(body.get("query"), str):
                raise ConnectorError("query must be a string")
            results = _pool(store).search(
                body["query"], _int(body.get("limit"), 5, name="limit")
            )
        except (ConnectorError, ValueError) as error:
            _error(handler, str(error), 400, "web_pool_error")
            return True
        _json(handler, {"count": len(results), "results": results})
        return True

    if sub == "/web-pool" and method in {"GET", "PUT"}:
        if method == "GET":
            _json(handler, {"web_pool": _pool(store).status()})
            return True
        body = _body(handler)
        candidate = body.get("web_pool", body)
        from openai4s.server.team_policy import may_change_instance_config

        if not may_change_instance_config(handler):
            _error(handler, "administrator permission required", 403, "forbidden")
            return True
        try:
            pool = save_pool(store, candidate)
        except (WebSearchPoolError, TypeError, ValueError) as error:
            _error(handler, str(error), 400, "invalid_web_pool")
            return True
        _json(handler, {"web_pool": pool.status()})
        return True

    return False
