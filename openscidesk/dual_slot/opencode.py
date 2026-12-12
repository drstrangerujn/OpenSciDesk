"""One-click OpenCode Go / Zen subscription discovery and multi-protocol sync."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from openai4s.config import Config
from openai4s.endpoint_identity import normalize_endpoint
from openai4s.llm import provider_specs
from openai4s.server.model_profiles import (
    ModelProfileError,
    ModelProfileService,
    clean_api_key,
)

OPENCODE_PLANS: dict[str, dict[str, str]] = {
    "go": {
        "label": "OpenCode Go",
        "catalog_url": "https://opencode.ai/zen/go/v1/models",
        "endpoint": "https://opencode.ai/zen/go/v1",
    },
    "zen": {
        "label": "OpenCode Zen",
        "catalog_url": "https://opencode.ai/zen/v1/models",
        "endpoint": "https://opencode.ai/zen/v1",
    },
}

_API_TO_PROTOCOL: tuple[tuple[str, str], ...] = (
    ("chat-completions", "chatgpt"),
    ("responses", "openai_responses"),
    ("messages", "claude"),
    ("generate-content", "gemini"),
)
_MAX_CATALOG_BYTES = 4 * 1024 * 1024
_DISCOVERY_UA = "OpenAI4S-model-discovery/1"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


def opencode_plan_of(base_url: Any) -> str | None:
    """Classify an ``opencode.ai`` inference/zen URL into ``go`` or ``zen``."""
    raw = str(base_url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").rstrip(".").lower()
    if host != "opencode.ai":
        return None
    path = (parsed.path or "").lower().rstrip("/")
    if path.startswith("/inference/go/") or path == "/zen/go" or path.startswith("/zen/go/"):
        return "go"
    if path.startswith("/inference/") or path == "/zen" or path.startswith("/zen/"):
        return "zen"
    return None


def _valid_opencode_base_url(url: Any) -> str:
    text = normalize_endpoint(str(url or "").strip())
    if not text:
        return ""
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    host = (parsed.hostname or "").rstrip(".").lower()
    if parsed.scheme != "https" or host != "opencode.ai":
        return ""
    return text


def fetch_opencode_catalog(
    plan: str = "go",
    *,
    api_key: str = "",
    timeout_s: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch the live OpenCode Go or Zen model catalog JSON."""
    spec = OPENCODE_PLANS.get(plan)
    if spec is None:
        raise ValueError("plan must be 'go' or 'zen'")
    headers = {
        "Accept": "application/json",
        "User-Agent": _DISCOVERY_UA,
    }
    cleaned_key = clean_api_key(api_key)
    if cleaned_key:
        headers["Authorization"] = f"Bearer {cleaned_key}"
    req = Request(spec["catalog_url"], headers=headers, method="GET")
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read(_MAX_CATALOG_BYTES + 1)
    except HTTPError as exc:
        raise ValueError(f"OpenCode catalog request failed (HTTP {exc.code})") from None
    except (URLError, OSError, TimeoutError) as exc:
        raise ValueError(f"Could not reach OpenCode catalog: {exc}") from None
    if len(raw) > _MAX_CATALOG_BYTES:
        raise ValueError("OpenCode catalog response exceeded maximum size")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("OpenCode catalog returned invalid JSON") from None
    rows = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise ValueError("OpenCode catalog did not include a model list")
    return [row for row in rows if isinstance(row, dict)]


def plan_opencode_entries(
    raw_models: Sequence[Mapping[str, Any]],
    *,
    plan: str = "go",
    include_free: bool = False,
) -> dict[str, Any]:
    """Convert raw OpenCode catalog entries into per-protocol profile specs."""
    spec = OPENCODE_PLANS.get(plan)
    if spec is None:
        raise ValueError("plan must be 'go' or 'zen'")
    label = spec["label"]
    entries: list[dict[str, str]] = []
    protocol_counts: dict[str, int] = {}
    excluded_free_count = 0
    excluded_non_chat_count = 0
    seen_ids: set[str] = set()

    for row in raw_models:
        if not isinstance(row, Mapping):
            continue
        model_id = str(row.get("id") or "").strip()
        if not model_id or model_id in seen_ids:
            continue
        model_type = str(row.get("type") or "").strip().lower()
        if model_type and model_type != "chat":
            excluded_non_chat_count += 1
            continue
        api_map = row.get("api")
        chosen: tuple[str, str] | None = None
        if isinstance(api_map, Mapping):
            for api_key_name, core_provider in _API_TO_PROTOCOL:
                meta = api_map.get(api_key_name)
                if isinstance(meta, Mapping):
                    base_url = _valid_opencode_base_url(meta.get("base_url"))
                    if base_url:
                        chosen = (core_provider, base_url)
                        break
        elif not model_type:
            # Minimal fallback if a mock/catalog omits `api` metadata.
            chosen = ("chatgpt", spec["endpoint"])

        if chosen is None:
            excluded_non_chat_count += 1
            continue
        if not include_free and model_id.lower().endswith("-free"):
            excluded_free_count += 1
            continue

        seen_ids.add(model_id)
        core_provider, base_url = chosen
        protocol_counts[core_provider] = protocol_counts.get(core_provider, 0) + 1
        entries.append(
            {
                "provider": core_provider,
                "base_url": base_url,
                "model": model_id,
                "name": f"{label} · {model_id}",
            }
        )

    return {
        "entries": entries,
        "protocol_counts": protocol_counts,
        "excluded_free_count": excluded_free_count,
        "excluded_non_chat_count": excluded_non_chat_count,
    }


def sync_opencode_subscription(
    store: Any,
    cfg: Config,
    *,
    plan: str = "go",
    api_key: str = "",
    include_free: bool = False,
    catalog_fetcher: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Fetch OpenCode Go/Zen models and atomically sync them under one shared key."""
    normalized_plan = str(plan or "go").strip().lower()
    if normalized_plan not in OPENCODE_PLANS:
        raise ValueError("plan must be 'go' or 'zen'")
    spec = OPENCODE_PLANS[normalized_plan]
    cleaned_key = clean_api_key(api_key)

    existing_ids = [
        str(p.get("id") or "")
        for p in store.list_model_profiles()
        if not p.get("deleted_at")
        and opencode_plan_of(p.get("base_url")) == normalized_plan
        and p.get("id")
    ]
    service = ModelProfileService(store, cfg, providers=provider_specs)
    effective_key = cleaned_key
    if not effective_key and existing_ids:
        for p in store.list_model_profiles():
            if not p.get("deleted_at") and str(p.get("id") or "") in existing_ids:
                resolved = clean_api_key(service.resolve_key(p))
                if resolved:
                    effective_key = resolved
                    break
    if not effective_key:
        raise ValueError("API key is required to sync OpenCode subscription")

    fetcher = catalog_fetcher or fetch_opencode_catalog
    raw_models = fetcher(normalized_plan, api_key=effective_key)
    planned = plan_opencode_entries(
        raw_models, plan=normalized_plan, include_free=bool(include_free)
    )
    if not planned["entries"]:
        raise ValueError("OpenCode catalog returned no supported chat models")

    try:
        result = service.sync_mixed_batch(
            planned["entries"],
            api_key=cleaned_key,
            reuse_key_from_ids=existing_ids,
            rotate_existing_key=bool(cleaned_key),
        )
    except ModelProfileError as exc:
        raise ValueError(str(exc)) from None

    return {
        "ok": True,
        "plan": normalized_plan,
        "group_label": spec["label"],
        "endpoint": spec["endpoint"],
        "created": result["created"],
        "created_count": result["created_count"],
        "updated_count": result["updated_count"],
        "skipped": result["skipped"],
        "skipped_count": result["skipped_count"],
        "total_synced": result["created_count"]
        + result["updated_count"]
        + result["skipped_count"],
        "excluded_free_count": planned["excluded_free_count"],
        "excluded_non_chat_count": planned["excluded_non_chat_count"],
        "protocol_counts": planned["protocol_counts"],
    }
