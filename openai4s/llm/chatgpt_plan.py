"""The fixed public API for OpenSciDesk's app-authorized ChatGPT plan."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .models import LLMError

PLAN_PROVIDER = "chatgpt_plan"
LEGACY_PLAN_PROVIDER = "codex_oauth"
PLAN_PROVIDERS = frozenset({PLAN_PROVIDER, LEGACY_PLAN_PROVIDER})
PLAN_BASE = "https://api.openai.com/v1"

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


class PlanAccessError(LLMError):
    def __init__(self, state: str) -> None:
        super().__init__(PLAN_MESSAGES[state])
        self.state = state


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


CatalogMeta = dict[str, dict[str, Any]]


def _fetch_catalog(
    token: str,
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    """Fetch the plan catalog as display pairs plus per-model metadata."""
    request = Request(
        f"{PLAN_BASE}/models",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    with build_opener(_NoRedirects).open(request, timeout=5) as response:
        body = response.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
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
            if token not in slug and token not in name:
                models.setdefault(slug, name)
                default_level = row.get("default_reasoning_level")
                levels: list[dict[str, str]] = []
                for item in row.get("supported_reasoning_levels") or []:
                    if isinstance(item, dict) and isinstance(item.get("effort"), str):
                        effort_val = item["effort"].strip().lower()
                        if effort_val:
                            levels.append(
                                {
                                    "effort": effort_val,
                                    "description": str(item.get("description") or "").strip(),
                                }
                            )
                    elif isinstance(item, str) and item.strip():
                        levels.append({"effort": item.strip().lower(), "description": ""})
                tiers: list[dict[str, str]] = []
                for item in row.get("service_tiers") or []:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        tier_id = item["id"].strip().lower()
                        if tier_id:
                            tiers.append(
                                {
                                    "id": tier_id,
                                    "name": str(item.get("name") or "").strip(),
                                    "description": str(item.get("description") or "").strip(),
                                }
                            )
                    elif isinstance(item, str) and item.strip():
                        tiers.append({"id": item.strip().lower(), "name": "", "description": ""})
                meta.setdefault(
                    slug,
                    {
                        "default_reasoning_level": (
                            default_level.strip().lower()
                            if isinstance(default_level, str) and default_level.strip()
                            else None
                        ),
                        "supported_reasoning_levels": levels,
                        "service_tiers": tiers,
                    },
                )
    return tuple(models.items()), meta


def _fetch_models(token: str) -> tuple[tuple[str, str], ...]:
    return _fetch_catalog(token)[0]


# Only token digests and catalog data stay in the cache. Switching sessions
# or refreshing a credential uses a new key. Failures are never cached.
_catalog_cache: dict[
    str, tuple[float, tuple[tuple[str, str], ...], CatalogMeta]
] = {}


def clear_plan_catalog() -> None:
    _catalog_cache.clear()


def _cached_catalog(
    token: str, *, refresh: bool
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    """Return ``(models, meta)``, hitting the network at most once per window."""
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = time.monotonic()
    cached = _catalog_cache.get(digest)
    if not refresh and cached is not None and cached[0] > now:
        return cached[1], cached[2]
    try:
        models, meta = _fetch_catalog(token)
    except HTTPError as exc:
        state = (
            "reauthorization_required"
            if exc.code in (401, 403)
            else "catalog_unavailable"
        )
        raise PlanAccessError(state) from None
    except (ValueError, OSError):
        raise PlanAccessError("catalog_unavailable") from None
    if len(_catalog_cache) >= 16:
        clear_plan_catalog()
    _catalog_cache[digest] = (now + 30, models, meta)
    return models, meta


def plan_catalog(token: str, *, refresh: bool = False) -> tuple[tuple[str, str], ...]:
    return _cached_catalog(token, refresh=refresh)[0]


def plan_catalog_full(
    token: str, *, refresh: bool = False
) -> tuple[tuple[tuple[str, str], ...], CatalogMeta]:
    """Return both catalog pairs and a safe copy of per-model official metadata."""
    models, meta = _cached_catalog(token, refresh=refresh)
    return models, {
        slug: {
            "default_reasoning_level": values.get("default_reasoning_level"),
            "supported_reasoning_levels": [
                dict(x) for x in (values.get("supported_reasoning_levels") or ())
            ],
            "service_tiers": [dict(x) for x in (values.get("service_tiers") or ())],
        }
        for slug, values in meta.items()
    }


def plan_catalog_meta(
    token: str, *, refresh: bool = False
) -> dict[str, dict[str, Any]]:
    """Per-model catalog metadata; ``{}`` when the catalog is unknown."""
    try:
        _, meta = plan_catalog_full(token, refresh=refresh)
    except PlanAccessError:
        return {}
    return meta


def local_plan_status(data_dir: Path) -> tuple[str, str | None]:
    """Translate the auth store's local status to model recovery states."""
    from openscidesk.chatgpt_plan_auth import plan_status

    status = plan_status(data_dir)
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
    if team_mode:
        raise PlanAccessError("team_disabled")
    if data_dir is None:
        raise PlanAccessError("login_required")
    from openscidesk.chatgpt_plan_auth import plan_access_token

    token = plan_access_token(data_dir)
    if not isinstance(token, str) or not token.strip():
        state, _ = local_plan_status(data_dir)
        raise PlanAccessError(
            "reauthorization_required" if state == "connected" else state
        )
    return token


def authorized_plan_model(
    data_dir: Path | None, model: str, *, team_mode: bool = False
) -> str:
    token = plan_token(data_dir, team_mode=team_mode)
    if model not in dict(plan_catalog(token)):
        raise PlanAccessError("model_unavailable")
    return token
