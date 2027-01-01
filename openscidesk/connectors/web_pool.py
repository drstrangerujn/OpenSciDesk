"""Round-robin multi-key web search with cooldown failover."""

from __future__ import annotations

import hashlib
import inspect
import json
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from . import ConnectorError, ConnectorHTTPError, Transport, request_json

__all__ = ["WebSearchPool", "WebSearchPoolError"]

_KNOWN_PROVIDERS = ("tavily", "exa", "parallel", "brave")
_RETRYABLE_STATUSES = frozenset({401, 402, 429})
_DEFAULT_COOLDOWN_S = 60.0
_DEFAULT_TIMEOUT = 30.0


class WebSearchPoolError(ConnectorError):
    """Every configured provider and key failed."""


@dataclass
class _Provider:
    name: str
    keys: list[str] = field(default_factory=list)
    enabled: bool = True
    priority: int = 100
    index: int = 0


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def mask_key(key: str) -> str:
    text = str(key or "")
    if len(text) < 10:
        return "***"
    return f"{text[:4]}***{text[-2:]}"


_POOL_KEY = "osd.web_pool"
_POOL_SCOPE = "web_search"
_SETTINGS_LOCK = threading.RLock()


def _is_ref(value: object) -> bool:
    return isinstance(value, str) and value.startswith(("secret://v1/", "secret://v2/"))


def _accepts_scope(fn: Any) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "scope" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _get_secret_setting(store: Any, key: str, *, scope: str | None = None) -> Any:
    getter = getattr(store, "get_secret_setting", None)
    if not callable(getter):
        return None
    if scope is not None and _accepts_scope(getter):
        return getter(key, scope=scope)
    return getter(key)


def _set_secret_setting(
    store: Any, key: str, value: str | None, *, scope: str | None = None
) -> None:
    setter = getattr(store, "set_secret_setting", None)
    if not callable(setter):
        raise WebSearchPoolError("web search credential store unavailable")
    if scope is not None and _accepts_scope(setter):
        setter(key, value, scope=scope)
    else:
        setter(key, value)


def _persist(store: Any, pool: WebSearchPool) -> str:
    config = pool.to_config()
    serialized = json.dumps(config)
    existing_setting = store.get_setting(_POOL_KEY)
    if _is_ref(existing_setting) or any(row["keys"] for row in config["providers"]):
        try:
            _set_secret_setting(store, _POOL_KEY, serialized, scope=_POOL_SCOPE)
        except Exception as exc:
            raise WebSearchPoolError("web search credential store unavailable") from exc
        if not _is_ref(store.get_setting(_POOL_KEY)):
            store.set_setting(_POOL_KEY, "")
    else:
        store.set_setting(_POOL_KEY, serialized)
        if callable(getattr(store, "set_secret_setting", None)):
            try:
                _set_secret_setting(store, _POOL_KEY, None, scope=_POOL_SCOPE)
            except Exception:
                pass
    return serialized


def configured_pool(store: Any) -> WebSearchPool | None:
    """Resolve the saved pool; a store with no pool keeps the core search chain."""
    with _SETTINGS_LOCK:
        raw = store.get_setting(_POOL_KEY) if store is not None else None
        protected = False
        if _is_ref(raw):
            protected = True
            try:
                raw = _get_secret_setting(store, _POOL_KEY, scope=_POOL_SCOPE)
            except Exception as exc:
                raise WebSearchPoolError("web search credential store unavailable") from exc
            if not raw:
                raise WebSearchPoolError("saved web search credentials unavailable")
        elif not raw:
            if store is not None and callable(getattr(store, "get_secret_setting", None)):
                try:
                    secret_raw = _get_secret_setting(store, _POOL_KEY, scope=_POOL_SCOPE)
                except Exception as exc:
                    raise WebSearchPoolError(
                        "web search credential store unavailable"
                    ) from exc
                if secret_raw:
                    raw = secret_raw
                    protected = True
            if not raw:
                return None
        if not isinstance(raw, str):
            raw = json.dumps(raw)
        digest = hashlib.sha256(raw.encode()).digest()
        cached = getattr(store, "_osd_web_pool_cache", None)
        if cached and cached[0] == digest:
            return cached[1]
        try:
            pool = WebSearchPool(json.loads(raw))
        except (ValueError, TypeError) as exc:
            raise WebSearchPoolError("invalid saved web search configuration") from exc
        if not protected and any(row["keys"] for row in pool.to_config()["providers"]):
            # set_secret_setting verifies the credential write before replacing the
            # old settings row. A failed migration leaves the original intact.
            serialized = _persist(store, pool)
            digest = hashlib.sha256(serialized.encode()).digest()
        store._osd_web_pool_cache = (digest, pool)
        return pool


def save_pool(store: Any, candidate: Any) -> WebSearchPool:
    """Merge preserved keys and save under one lock shared with migration."""
    with _SETTINGS_LOCK:
        if not isinstance(candidate, (Mapping, list)):
            raise WebSearchPoolError("expected a pool configuration")
        if not isinstance(candidate, Mapping) or "providers" not in candidate:
            pool = WebSearchPool(candidate)
            _persist(store, pool)
            store._osd_web_pool_cache = None
            return pool
        if not isinstance(candidate["providers"], list):
            raise WebSearchPoolError("expected a providers list")
        keys = None
        entries = []
        for entry in candidate["providers"]:
            if not isinstance(entry, Mapping):
                raise WebSearchPoolError("invalid provider entry")
            row = dict(entry)
            submitted = row.get("keys") or []
            if isinstance(submitted, str):
                submitted = [submitted]
            if not isinstance(submitted, list) or any(not isinstance(k, str) for k in submitted):
                raise WebSearchPoolError("provider keys must be strings")
            if row.pop("preserve_keys", False) and not any(k.strip() for k in submitted):
                if keys is None:
                    existing = configured_pool(store)
                    providers = existing.to_config()["providers"] if existing else []
                    keys = {provider["name"]: provider["keys"] for provider in providers}
                name = str(row.get("name") or row.get("provider") or "").strip().lower()
                row["keys"] = keys.get(name, [])
            entries.append(row)
        pool = WebSearchPool({**candidate, "providers": entries})
        _persist(store, pool)
        store._osd_web_pool_cache = None
        return pool


class WebSearchPool:
    """Search across providers without ever repeating a cooled key."""

    def __init__(
        self,
        providers: Any = None,
        *,
        transport: Transport | None = None,
        cooldown_s: float = _DEFAULT_COOLDOWN_S,
        keyless_enabled: bool = True,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._transport = transport
        self._cooldown_s = float(cooldown_s)
        self._keyless_enabled = bool(keyless_enabled)
        self._clock = clock or time.monotonic
        self._cooldown: dict[tuple[str, str], float] = {}
        self._lock = threading.RLock()
        self._providers: list[_Provider] = []
        self.configure(providers or [])

    # --- configuration ---------------------------------------------------
    def configure(self, config: Any) -> None:
        entries: list[Mapping[str, Any]] = []
        cooldown = self._cooldown_s
        keyless = self._keyless_enabled
        if isinstance(config, Mapping):
            if "keyless_fallback" in config:
                keyless = config["keyless_fallback"]
                if not isinstance(keyless, bool):
                    raise WebSearchPoolError("keyless_fallback must be a boolean")
            if config.get("cooldown_s") is not None:
                cooldown = float(config["cooldown_s"])
            if isinstance(config.get("providers"), list):
                entries = [item for item in config["providers"] if isinstance(item, Mapping)]
            else:
                for name, keys in config.items():
                    if name in {"keyless_fallback", "cooldown_s"}:
                        continue
                    if isinstance(keys, Mapping):
                        entry = dict(keys)
                        entry.setdefault("name", name)
                        entries.append(entry)
                    else:
                        entries.append({"name": name, "keys": keys or []})
        elif isinstance(config, list):
            entries = [item for item in config if isinstance(item, Mapping)]

        providers: list[_Provider] = []
        for position, entry in enumerate(entries):
            name = str(entry.get("name") or entry.get("provider") or "").strip().lower()
            if name not in _KNOWN_PROVIDERS:
                raise WebSearchPoolError(f"unknown web search provider {name!r}")
            raw_keys = entry.get("keys") or []
            if isinstance(raw_keys, str):
                raw_keys = [raw_keys]
            keys = [str(key).strip() for key in raw_keys if str(key or "").strip()]
            providers.append(
                _Provider(
                    name=name,
                    keys=keys,
                    enabled=bool(entry.get("enabled", True)),
                    priority=int(entry.get("priority", position)),
                )
            )
        providers.sort(key=lambda item: (item.priority, item.name))
        with self._lock:
            self._cooldown_s = cooldown
            self._keyless_enabled = keyless
            self._providers = providers

    def to_config(self) -> dict[str, Any]:
        with self._lock:
            return {
                "cooldown_s": self._cooldown_s,
                "keyless_fallback": self._keyless_enabled,
                "providers": [
                    {
                        "name": provider.name,
                        "enabled": provider.enabled,
                        "priority": provider.priority,
                        "keys": list(provider.keys),
                    }
                    for provider in self._providers
                ],
            }

    def status(self) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            rows = []
            for provider in self._providers:
                keys = []
                for index, key in enumerate(provider.keys):
                    until = self._cooldown.get((provider.name, key), 0.0)
                    keys.append(
                        {
                            "index": index,
                            "masked": mask_key(key),
                            "cooling": until > now,
                            "cooldown_remaining_s": max(0.0, round(until - now, 1)),
                        }
                    )
                rows.append(
                    {
                        "name": provider.name,
                        "enabled": provider.enabled,
                        "priority": provider.priority,
                        "key_count": len(provider.keys),
                        "keys": keys,
                        "ready": provider.enabled
                        and any(not item["cooling"] for item in keys),
                    }
                )
        return {
            "providers": rows,
            "keyless_fallback": self._keyless_enabled,
            "cooldown_s": self._cooldown_s,
        }

    # --- searching -------------------------------------------------------
    def search(self, query: str, limit: int = 5, *, timeout: float = _DEFAULT_TIMEOUT) -> list[dict[str, Any]]:
        deadline = self._clock() + timeout
        text = _clean(query)
        if not text:
            raise WebSearchPoolError("web search query must not be empty")
        requested = int(limit)
        if not 1 <= requested <= 50:
            raise WebSearchPoolError("web search limit must be between 1 and 50")
        with self._lock:
            providers = list(self._providers)
        enabled_providers = [p for p in providers if p.enabled and p.keys]
        for idx, provider in enumerate(enabled_providers):
            remaining_stages = len(enabled_providers) - idx + (
                1 if self._keyless_enabled else 0
            )
            stage_cap = (
                max(5.0, float(timeout) / max(2, remaining_stages))
                if remaining_stages > 1
                else None
            )
            hits = self._search_provider(
                provider, text, requested, deadline, stage_cap=stage_cap
            )
            if hits:
                return hits
        if self._keyless_enabled:
            hits = self._keyless(text, requested, deadline)
            if hits:
                return hits
        raise WebSearchPoolError("all web search providers failed")

    def _search_provider(
        self,
        provider: _Provider,
        query: str,
        limit: int,
        deadline: float,
        *,
        stage_cap: float | None = None,
    ) -> list[dict[str, Any]]:
        if not provider.keys:
            return []
        count = len(provider.keys)
        now = self._clock()
        with self._lock:
            remaining_keys = sum(
                1
                for k in provider.keys
                if self._cooldown.get((provider.name, k), 0.0) <= now
            )
        for _ in range(count):
            with self._lock:
                position = provider.index % count
                provider.index = (position + 1) % count
                key = provider.keys[position]
                if self._cooldown.get((provider.name, key), 0.0) > self._clock():
                    continue
            try:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                budget = remaining if stage_cap is None else min(remaining, stage_cap)
                if remaining_keys > 1:
                    call_timeout = min(budget, max(2.0, budget / remaining_keys))
                else:
                    call_timeout = budget
                remaining_keys = max(0, remaining_keys - 1)
                hits = self._call(provider.name, key, query, limit, call_timeout)
            except ConnectorHTTPError as error:
                if error.status in _RETRYABLE_STATUSES or error.status >= 500:
                    with self._lock:
                        self._cooldown[(provider.name, key)] = (
                            self._clock() + self._cooldown_s
                        )
                continue
            except ConnectorError:
                continue
            if hits:
                return hits
        return []

    def _payload(self, provider: str, key: str, query: str, limit: int) -> tuple[str, dict, dict]:
        if provider == "tavily":
            url = "https://api.tavily.com/search"
            body = {"api_key": key, "query": query, "max_results": limit}
            headers = {"Content-Type": "application/json"}
        elif provider == "exa":
            url = "https://api.exa.ai/search"
            body = {"query": query, "numResults": limit}
            headers = {"Content-Type": "application/json", "x-api-key": key}
        elif provider == "parallel":
            url = "https://api.parallel.ai/v1/search"
            body = {"search_queries": [query], "objective": query}
            headers = {"Content-Type": "application/json", "x-api-key": key}
        else:
            raise WebSearchPoolError(f"unknown web search provider {provider!r}")
        return url, body, headers

    def _call(
        self, provider: str, key: str, query: str, limit: int, timeout: float
    ) -> list[dict[str, Any]]:
        if provider == "brave":
            params = urllib.parse.urlencode({"q": query, "count": min(limit, 20)})
            payload = request_json(
                f"https://api.search.brave.com/res/v1/web/search?{params}",
                transport=self._transport,
                headers={"X-Subscription-Token": key, "Accept": "application/json"},
                timeout=timeout,
            )
            web = payload.get("web") if isinstance(payload, Mapping) else None
            return self._normalize(provider, web, limit)

        url, body, headers = self._payload(provider, key, query, limit)
        payload = request_json(
            url,
            transport=self._transport,
            method="POST",
            headers=headers,
            body=json.dumps(body),
            timeout=timeout,
        )
        return self._normalize(provider, payload, limit)

    @staticmethod
    def _normalize(provider: str, payload: Any, limit: int) -> list[dict[str, Any]]:
        rows: Any = None
        if isinstance(payload, Mapping):
            rows = payload.get("results") or payload.get("data") or payload.get("hits")
        if not isinstance(rows, list):
            return []
        hits: list[dict[str, Any]] = []
        for row in rows[:limit]:
            if not isinstance(row, Mapping):
                continue
            snippet = (
                row.get("content")
                or row.get("text")
                or row.get("snippet")
                or row.get("excerpts")
                or row.get("highlights")
                or row.get("excerpt")
                or row.get("description")
                or ""
            )
            if isinstance(snippet, list):
                snippet = " ".join(str(item) for item in snippet)
            url = _clean(row.get("url") or row.get("link"))
            title = _clean(row.get("title") or row.get("name")) or url
            if not url:
                continue
            hits.append(
                {
                    "title": title,
                    "url": url,
                    "snippet": _clean(snippet)[:2000],
                    "source": provider,
                }
            )
        return hits

    def _keyless(self, query: str, limit: int, deadline: float) -> list[dict[str, Any]]:
        if self._clock() >= deadline:
            return []
        params = urllib.parse.urlencode(
            {"q": query, "format": "json", "no_html": 1, "skip_disambig": 1}
        )
        try:
            payload = request_json(
                f"https://api.duckduckgo.com/?{params}",
                transport=self._transport,
                timeout=max(0.001, deadline - self._clock()),
            )
        except ConnectorError:
            payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        hits: list[dict[str, Any]] = []
        abstract = _clean(payload.get("AbstractText"))
        if abstract and payload.get("AbstractURL"):
            hits.append(
                {
                    "title": _clean(payload.get("Heading")) or abstract[:80],
                    "url": _clean(payload.get("AbstractURL")),
                    "snippet": abstract,
                    "source": "keyless",
                }
            )
        for topic in payload.get("RelatedTopics") or []:
            if len(hits) >= limit:
                break
            if isinstance(topic, Mapping) and topic.get("Topics"):
                queue: Iterable[Any] = topic.get("Topics") or []
            else:
                queue = [topic]
            for item in queue:
                if len(hits) >= limit:
                    break
                if not isinstance(item, Mapping):
                    continue
                text = _clean(item.get("Text"))
                url = _clean(item.get("FirstURL"))
                if text and url:
                    hits.append(
                        {
                            "title": text.split(" - ")[0][:120],
                            "url": url,
                            "snippet": text,
                            "source": "keyless",
                        }
                    )
        if hits:
            return hits[:limit]
        if self._clock() >= deadline:
            return []
        params = urllib.parse.urlencode({"search": query, "per-page": limit})
        try:
            works = request_json(
                f"https://api.openalex.org/works?{params}",
                transport=self._transport,
                timeout=max(0.001, deadline - self._clock()),
            )
        except ConnectorError:
            return []
        rows = works.get("results") if isinstance(works, Mapping) else None
        if not isinstance(rows, list):
            return []
        return self._normalize(
            "openalex",
            {
                "results": [
                    {
                        "title": row.get("title") or row.get("display_name"),
                        "url": row.get("doi") or row.get("id"),
                    }
                    for row in rows
                    if isinstance(row, Mapping)
                ]
            },
            limit,
        )
