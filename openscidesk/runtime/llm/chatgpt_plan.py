"""openscidesk/runtime/llm/chatgpt_plan.py - Zero-openai4s ChatGPT plan catalog & token access."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import importlib
import json
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from openscidesk.runtime.egress import EgressClient, EgressError
from openscidesk.runtime.ports import EgressPort

PLAN_PROVIDER = "chatgpt_plan"
LEGACY_PLAN_PROVIDER = "codex_oauth"
PLAN_BASE = "https://api.openai.com/v1"

_MAX_CATALOG_BYTES = 1024 * 1024
_CATALOG_TTL_S = 300.0
_CATALOG_CACHE_MAX = 16
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

PLAN_MESSAGES = {
    "dependency_missing": "Install OpenSciDesk with its ChatGPT sign-in dependencies.",
    "unsupported_installation": "ChatGPT plan access requires a local owner installation.",
    "authorization_unavailable": "Cannot read OpenSciDesk's ChatGPT authorization.",
    "team_disabled": "ChatGPT plan access is disabled in team mode.",
    "login_required": "Authorize OpenSciDesk with `openscidesk chatgpt-plan login`.",
    "reauthorization_required": (
        "Reauthorize OpenSciDesk with `openscidesk chatgpt-plan login`."
    ),
    "catalog_unavailable": "The ChatGPT plan model catalog is temporarily unavailable.",
    "model_unavailable": (
        "This model is unavailable for the authorized ChatGPT account. "
        "Choose a model from its catalog."
    ),
    "plan_usage_limit": "The ChatGPT plan usage limit has been reached.",
    "plan_usage_unavailable": "ChatGPT plan usage is currently unavailable.",
}

CatalogMeta = dict[str, dict[str, Any]]


class PlanAccessError(RuntimeError):
    """Credential-free error raised when ChatGPT plan access or catalog fails."""

    def __init__(self, state: str) -> None:
        super().__init__(PLAN_MESSAGES.get(state, PLAN_MESSAGES["authorization_unavailable"]))
        self.state = state


def _get_auth_module() -> Any:
    return importlib.import_module("openscidesk.chatgpt_plan_auth")


def _safe_str(value: Any, token: str) -> str:
    text = str(value or "").strip()
    if token and token in text:
        return ""
    return text


def _parse_catalog_body(
    body: bytes, token: str
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    if len(body) > _MAX_CATALOG_BYTES:
        raise ValueError("ChatGPT plan model catalog is too large")
    payload = json.loads(body)
    rows = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("invalid ChatGPT plan model catalog")
    visible = [
        (idx, row)
        for idx, row in enumerate(rows)
        if isinstance(row, dict) and row.get("visibility") == "list"
    ]
    visible.sort(
        key=lambda pair: (
            pair[1]["priority"]
            if isinstance(pair[1].get("priority"), (int, float))
            and not isinstance(pair[1].get("priority"), bool)
            else float("inf"),
            pair[0],
        )
    )
    models: dict[str, str] = {}
    meta: CatalogMeta = {}
    for _, row in visible:
        slug, name = row.get("slug"), row.get("display_name")
        if isinstance(slug, str) and slug and isinstance(name, str) and name:
            if token and (token in slug or token in name):
                continue
            models.setdefault(slug, name)
            default_level = row.get("default_reasoning_level")
            clean_default = (
                _safe_str(default_level, token).lower()
                if isinstance(default_level, str) and default_level.strip()
                else ""
            )
            levels: list[dict[str, str]] = []
            for item in row.get("supported_reasoning_levels") or []:
                if isinstance(item, dict) and isinstance(item.get("effort"), str):
                    effort_val = _safe_str(item["effort"], token).lower()
                    if effort_val:
                        levels.append(
                            {
                                "effort": effort_val,
                                "description": _safe_str(item.get("description"), token),
                            }
                        )
                elif isinstance(item, str) and item.strip():
                    effort_val = _safe_str(item, token).lower()
                    if effort_val:
                        levels.append({"effort": effort_val, "description": ""})
            tiers: list[dict[str, str]] = []
            for item in row.get("service_tiers") or []:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    tier_id = _safe_str(item["id"], token).lower()
                    if tier_id:
                        tiers.append(
                            {
                                "id": tier_id,
                                "name": _safe_str(item.get("name"), token),
                                "description": _safe_str(item.get("description"), token),
                            }
                        )
                elif isinstance(item, str) and item.strip():
                    tier_id = _safe_str(item, token).lower()
                    if tier_id:
                        tiers.append({"id": tier_id, "name": "", "description": ""})
            meta.setdefault(
                slug,
                {
                    "default_reasoning_level": clean_default or None,
                    "supported_reasoning_levels": levels,
                    "service_tiers": tiers,
                },
            )
    return tuple(models.items()), meta


async def _fetch_catalog_async(
    token: str,
    *,
    egress: EgressPort | None = None,
    timeout_s: float = 5.0,
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    """Fetch the ChatGPT plan catalog via SSRF-safe EgressPort with no redirects."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        if egress is not None and not (
            isinstance(egress, EgressClient)
            and getattr(egress, "_max_redirects", 0) > 0
        ):
            reply = await egress.fetch(
                "GET",
                f"{PLAN_BASE}/models",
                purpose="chatgpt_plan_catalog",
                headers=headers,
                max_bytes=_MAX_CATALOG_BYTES,
                timeout_s=timeout_s,
            )
        elif egress is not None and isinstance(egress, EgressClient):
            async with EgressClient(
                max_redirects=0,
                transport=getattr(egress, "_transport", None),
                resolver=getattr(egress, "_resolver", None),
                client=(
                    getattr(egress, "_client", None)
                    if not getattr(egress, "_owns_client", True)
                    else None
                ),
            ) as no_redir:
                reply = await no_redir.fetch(
                    "GET",
                    f"{PLAN_BASE}/models",
                    purpose="chatgpt_plan_catalog",
                    headers=headers,
                    max_bytes=_MAX_CATALOG_BYTES,
                    timeout_s=timeout_s,
                )
        else:
            async with EgressClient(max_redirects=0) as client:
                reply = await client.fetch(
                    "GET",
                    f"{PLAN_BASE}/models",
                    purpose="chatgpt_plan_catalog",
                    headers=headers,
                    max_bytes=_MAX_CATALOG_BYTES,
                    timeout_s=timeout_s,
                )
    except EgressError:
        raise PlanAccessError("catalog_unavailable") from None
    except OSError:
        raise PlanAccessError("catalog_unavailable") from None

    if reply.status in _REDIRECT_STATUSES:
        raise PlanAccessError("catalog_unavailable")
    if reply.status in (401, 403):
        raise PlanAccessError("reauthorization_required")
    if reply.status != 200:
        raise PlanAccessError("catalog_unavailable")
    try:
        return _parse_catalog_body(reply.body, token)
    except (ValueError, TypeError):
        raise PlanAccessError("catalog_unavailable") from None


def _fetch_catalog(
    token: str,
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    """Synchronous catalog fetch wrapper safe inside or outside a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_fetch_catalog_async(token))
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _fetch_catalog_async(token)).result()


# Only token SHA-256 digests and catalog data stay in the cache.
# Switching accounts or refreshing a credential uses a new digest. Failures are never cached.
_catalog_lock = threading.Lock()
_cache_epoch = 0
_catalog_cache: dict[
    str, tuple[float, tuple[tuple[str, str], ...], CatalogMeta]
] = {}
_inflight_by_loop: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, int], asyncio.Task[tuple[tuple[tuple[str, str], ...], CatalogMeta]]],
] = weakref.WeakKeyDictionary()


def clear_plan_catalog() -> None:
    """Clear the in-memory ChatGPT plan model catalog cache."""
    global _cache_epoch
    with _catalog_lock:
        _cache_epoch += 1
        _catalog_cache.clear()


def _store_catalog(
    digest: str,
    start_epoch: int,
    models: tuple[tuple[str, str], ...],
    meta: CatalogMeta,
) -> None:
    with _catalog_lock:
        if _cache_epoch != start_epoch:
            return
        if len(_catalog_cache) >= _CATALOG_CACHE_MAX:
            _catalog_cache.clear()
        _catalog_cache[digest] = (time.monotonic() + _CATALOG_TTL_S, models, meta)


def _copy_meta(meta: CatalogMeta) -> CatalogMeta:
    return {
        slug: {
            "default_reasoning_level": values.get("default_reasoning_level"),
            "supported_reasoning_levels": [
                dict(x) for x in (values.get("supported_reasoning_levels") or ())
            ],
            "service_tiers": [dict(x) for x in (values.get("service_tiers") or ())],
        }
        for slug, values in meta.items()
    }


def _cached_catalog(
    token: str, *, refresh: bool
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _catalog_lock:
        start_epoch = _cache_epoch
        cached = _catalog_cache.get(digest)
    if not refresh and cached is not None and cached[0] > now:
        return cached[1], cached[2]
    try:
        models, meta = _fetch_catalog(token)
    except PlanAccessError:
        raise
    except (ValueError, OSError):
        raise PlanAccessError("catalog_unavailable") from None
    _store_catalog(digest, start_epoch, models, meta)
    return models, meta


async def plan_catalog_full_async(
    token: str,
    *,
    refresh: bool = False,
    egress: EgressPort | None = None,
    timeout_s: float = 5.0,
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    """Async variant returning ``(models, meta)`` with 5m SHA-256-keyed cache & in-flight coalescing."""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _catalog_lock:
        start_epoch = _cache_epoch
        cached = _catalog_cache.get(digest)
    if not refresh and cached is not None and cached[0] > now:
        return cached[1], _copy_meta(cached[2])

    loop = asyncio.get_running_loop()
    key = (digest, id(egress) if egress is not None else 0)
    loop_map = _inflight_by_loop.setdefault(loop, {})

    async def _run_and_store() -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
        models, meta = await _fetch_catalog_async(
            token, egress=egress, timeout_s=timeout_s
        )
        _store_catalog(digest, start_epoch, models, meta)
        return models, meta

    task = None if refresh else loop_map.get(key)
    if task is None or task.done():
        task = loop.create_task(_run_and_store())
        if not refresh:
            loop_map[key] = task

            def _cleanup(done: asyncio.Task[Any]) -> None:
                if loop_map.get(key) is done:
                    loop_map.pop(key, None)

            task.add_done_callback(_cleanup)
    models, meta = await asyncio.shield(task)
    return models, _copy_meta(meta)


def plan_catalog(token: str, *, refresh: bool = False) -> tuple[tuple[str, str], ...]:
    """Return ``((slug, display_name), ...)`` for the authorized ChatGPT plan."""
    return _cached_catalog(token, refresh=refresh)[0]


_DEFAULT_PLAN_CATALOG = plan_catalog


def plan_catalog_full(
    token: str, *, refresh: bool = False
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    """Return both catalog pairs and a safe copy of per-model official metadata."""
    models, meta = _cached_catalog(token, refresh=refresh)
    return models, _copy_meta(meta)


def local_plan_status(data_dir: Path) -> tuple[str, str | None]:
    """Translate the local auth store status to recovery states without network I/O."""
    auth_mod = _get_auth_module()
    status = auth_mod.plan_status(data_dir)
    state, account = status.get("status"), status.get("account_id")
    if state == "connected":
        return "connected", account
    if state == "plan_permission_required" or (
        state == "authorization_required" and account
    ):
        return "reauthorization_required", account
    if state == "authorization_required":
        return "login_required", account
    if state in {"dependency_missing", "unsupported_installation"}:
        return state, account
    return "authorization_unavailable", account


def plan_token(data_dir: Path | None, *, team_mode: bool = False) -> str:
    """Resolve a live bearer access token for the active ChatGPT plan account."""
    if team_mode:
        raise PlanAccessError("team_disabled")
    if data_dir is None:
        raise PlanAccessError("login_required")
    auth_mod = _get_auth_module()
    token = auth_mod.plan_access_token(data_dir)
    if not isinstance(token, str) or not token.strip():
        state, _ = local_plan_status(data_dir)
        raise PlanAccessError(
            "reauthorization_required" if state == "connected" else state
        )
    return token
