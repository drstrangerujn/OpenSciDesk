"""openscidesk/api/routes/system.py - health, ready, boot, auth, settings, search."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from openscidesk.api.bodies import (
    AuthSessionBody,
    ChatGptPlanDisconnectBody,
    ChatGptPlanLoginCompleteBody,
    ChatGptPlanLoginStartBody,
    CredentialPutBody,
    ProviderProbeBody,
)
from openscidesk.api.http_util import (
    decode_body,
    decode_json_object,
    get_ctx,
    is_local_base_url,
    map_credential_store_error,
    parse_int_param,
    row_dict,
)
from openscidesk.api.security import ApiHttpError, json_response
from openscidesk.control.ledger import now_ms
from openscidesk.runtime.ports import (
    EFFORT_LEVELS,
    SPEED_TIERS,
    CredentialStoreError,
)

_RESERVED_SETTING_PREFIXES: tuple[str, ...] = (
    "auto_model:",
    "auto_effort:",
    "auto_thinking:",
    "auto_speed:",
)

_DEFAULT_PROVIDER_URLS: dict[str, str] = {
    "anthropic": "https://api.anthropic.com",
    "openai_responses": "https://api.openai.com",
    "openai_chat": "https://api.openai.com",
    "gemini": "https://generativelanguage.googleapis.com",
    "chatgpt_plan": "https://api.openai.com/v1",
}

_FALLBACK_PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "anthropic",
        "label": "Anthropic",
        "kind": "anthropic",
        "base_url": "https://api.anthropic.com",
        "default_credential_name": "anthropic_api_key",
        "default_model": "claude-sonnet-4-6",
        "reviewer_model": "claude-haiku-4-5",
        "is_local": False,
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "kind": "openai_responses",
        "base_url": "https://api.openai.com",
        "default_credential_name": "openai_api_key",
        "default_model": "gpt-5.4",
        "reviewer_model": "gpt-5-mini",
        "is_local": False,
    },
    {
        "id": "gemini",
        "label": "Google Gemini",
        "kind": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "default_credential_name": "gemini_api_key",
        "default_model": "gemini-2.5-pro",
        "reviewer_model": "gemini-2.5-flash",
        "is_local": False,
    },
    {
        "id": "chatgpt_plan",
        "label": "ChatGPT Plan (OAuth)",
        "kind": "chatgpt_plan",
        "base_url": "https://api.openai.com/v1",
        "default_credential_name": None,
        "default_model": "gpt-5.4",
        "reviewer_model": "gpt-5-mini",
        "is_local": False,
    },
    {
        "id": "ollama",
        "label": "Ollama (Local)",
        "kind": "openai_chat",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_credential_name": None,
        "default_model": "",
        "reviewer_model": "",
        "is_local": True,
    },
    {
        "id": "lmstudio",
        "label": "LM Studio (Local)",
        "kind": "openai_chat",
        "base_url": "http://127.0.0.1:1234/v1",
        "default_credential_name": None,
        "default_model": "",
        "reviewer_model": "",
        "is_local": True,
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "kind": "openai_chat",
        "base_url": "https://openrouter.ai/api/v1",
        "default_credential_name": "openrouter_api_key",
        "default_model": "",
        "reviewer_model": "",
        "is_local": False,
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "kind": "openai_chat",
        "base_url": "https://api.deepseek.com/v1",
        "default_credential_name": "deepseek_api_key",
        "default_model": "deepseek-chat",
        "reviewer_model": "deepseek-chat",
        "is_local": False,
    },
]

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[._-])(?:api[_-]?key|apikey|access[_-]?key|secret|token|password|passwd|private[_-]?key|credential)(?:$|[._-])"
    r"|(?:_api_key|_apikey|_token|_secret|_password|_passwd|_private_key)$"
)
_ALLOWED_PROVIDER_REF_KEYS: frozenset[str] = frozenset({"credential_name"})


def _is_secret_key(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key))


def _is_provider_entry_path(prefix: str) -> bool:
    parts = [p for p in prefix.split(".") if p]
    if not parts:
        return False
    if len(parts) == 2 and parts[0] == "providers":
        return True
    if len(parts) == 3 and parts[0] == "llm" and parts[1] == "providers":
        return True
    if len(parts) == 1 and parts[0].startswith("providers["):
        return True
    if len(parts) == 2 and parts[0] == "llm" and parts[1].startswith("providers["):
        return True
    return False


def _is_allowed_provider_ref(key: str, prefix: str) -> bool:
    return key.lower() in _ALLOWED_PROVIDER_REF_KEYS and _is_provider_entry_path(prefix)


def _find_secret_key(obj: Any, prefix: str = "") -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k)
            full = f"{prefix}.{ks}" if prefix else ks
            if _is_secret_key(ks) and not _is_allowed_provider_ref(ks, prefix):
                return full
            nested = _find_secret_key(v, full)
            if nested is not None:
                return nested
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            nested = _find_secret_key(item, f"{prefix}[{idx}]")
            if nested is not None:
                return nested
    return None


def _scrub_secrets(obj: Any, prefix: str = "") -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _is_secret_key(ks) and not _is_allowed_provider_ref(ks, prefix):
                continue
            full = f"{prefix}.{ks}" if prefix else ks
            out[k] = _scrub_secrets(v, full)
        return out
    if isinstance(obj, list):
        return [_scrub_secrets(v, f"{prefix}[{idx}]") for idx, v in enumerate(obj)]
    return obj


def _load_clean_settings(request: Request) -> dict[str, Any]:
    ctx = get_ctx(request)
    rows = ctx.store.fetchall("SELECT key, value, updated_at FROM setting ORDER BY key")
    out: dict[str, Any] = {}
    for r in rows:
        k = str(r["key"])
        if k.startswith(_RESERVED_SETTING_PREFIXES) or _is_secret_key(k):
            continue
        out[k] = _scrub_secrets(json.loads(r["value"]), k)
    return out


async def health(request: Request) -> Response:
    ctx = get_ctx(request)
    return json_response(
        {
            "status": "ok",
            "app": "openscidesk",
            "version": ctx.app_version,
            "boot_id": ctx.boot_id,
            "nonce": ctx.boot_id,
            "schema": 1,
            "isolation": ctx.isolation_level(),
        }
    )


async def ready(request: Request) -> Response:
    ctx = get_ctx(request)
    status_code = 200 if ctx.ready else 503
    return json_response(
        {
            "ready": ctx.ready,
            "boot_id": ctx.boot_id,
            "recovery": ctx.recovery,
            "isolation": ctx.isolation_level(),
        },
        status_code=status_code,
    )


async def boot(request: Request) -> Response:
    ctx = get_ctx(request)
    settings = _load_clean_settings(request)
    projects = [
        row_dict(r)
        for r in ctx.store.fetchall(
            "SELECT * FROM project WHERE archived_at IS NULL ORDER BY created_at DESC"
        )
    ]
    return json_response(
        {
            "boot_id": ctx.boot_id,
            "version": ctx.app_version,
            "schema": 1,
            "isolation": ctx.isolation_level(),
            "ready": ctx.ready,
            "recovery": ctx.recovery,
            "settings": settings,
            "projects": projects,
        }
    )


async def auth_session(request: Request) -> Response:
    ctx = get_ctx(request)
    body: AuthSessionBody = await decode_body(request, AuthSessionBody)
    if not ctx.security.exchange_launch_token(body.token):
        raise ApiHttpError(
            401, "invalid_launch_token", "Launch token is invalid or already used."
        )
    resp = json_response({"authenticated": True})
    ctx.security.attach_session_cookie(
        resp,
        secure=(request.url.scheme == "https"),
        port=request.url.port,
    )
    return resp


async def mint_launch_token_route(request: Request) -> Response:
    ctx = get_ctx(request)
    if not ctx.security.has_valid_bearer(request.headers):
        raise ApiHttpError(
            403,
            "bearer_required",
            "Bearer token required to mint a launch token.",
        )
    tok = ctx.security.mint_launch_token()
    scheme = request.url.scheme or "http"
    host_netloc = request.headers.get("host") or request.url.netloc
    return json_response(
        {
            "token": tok,
            "url": f"{scheme}://{host_netloc}/#token={tok}",
        }
    )


async def get_settings(request: Request) -> Response:
    return json_response({"settings": _load_clean_settings(request)})


async def patch_settings(request: Request) -> Response:
    ctx = get_ctx(request)
    updates = await decode_json_object(request)
    bad_key = _find_secret_key(updates)
    if bad_key is not None:
        raise ApiHttpError(
            422,
            "secret_not_allowed",
            f"Secrets must not be stored in settings (rejected key {bad_key!r}).",
            detail={"key": bad_key},
        )
    for k in updates:
        if not isinstance(k, str) or not k:
            raise ApiHttpError(
                422, "validation_error", "Setting keys must be non-empty strings."
            )
        for reserved_prefix in _RESERVED_SETTING_PREFIXES:
            if k.startswith(reserved_prefix):
                raise ApiHttpError(
                    422,
                    "validation_error",
                    f"Reserved internal setting prefix '{reserved_prefix}' cannot be written directly.",
                    detail={"key": k},
                )
    stamp = now_ms()
    with ctx.store.tx() as db:
        for k, v in updates.items():
            encoded = json.dumps(v, ensure_ascii=False, separators=(",", ":"))
            db.execute(
                """INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                (k, encoded, stamp),
            )
    if ctx.reload_providers is not None:
        ctx.reload_providers()
    return await get_settings(request)


async def list_credentials(request: Request) -> Response:
    """Return stored credential names ONLY — never secret values (N-P0-1)."""
    ctx = get_ctx(request)
    if ctx.credentials is None:
        return json_response({"names": []})
    try:
        names = list(ctx.credentials.names())
    except CredentialStoreError as exc:
        raise map_credential_store_error(exc) from exc
    return json_response({"names": names})


async def put_credential(request: Request) -> Response:
    """Write-only credential storage; triggers provider config reload (N-P0-1)."""
    ctx = get_ctx(request)
    if ctx.credentials is None:
        raise ApiHttpError(
            503, "credentials_unavailable", "Credential store is not configured."
        )
    name = request.path_params["name"]
    body: CredentialPutBody = await decode_body(request, CredentialPutBody)
    raw_secret = body.value if body.value is not None else body.secret
    secret = raw_secret.strip() if isinstance(raw_secret, str) else ""
    if not secret:
        raise ApiHttpError(
            422, "validation_error", "Provide a non-empty 'value' or 'secret'."
        )
    try:
        ctx.credentials.put(name, secret)
    except CredentialStoreError as exc:
        raise map_credential_store_error(exc) from exc
    except ValueError as exc:
        raise ApiHttpError(422, "validation_error", str(exc)) from exc
    if ctx.reload_providers is not None:
        ctx.reload_providers()
    return json_response({"name": name, "stored": True})


async def delete_credential(request: Request) -> Response:
    """Delete a stored credential and reload provider config (N-P0-1)."""
    ctx = get_ctx(request)
    if ctx.credentials is None:
        raise ApiHttpError(
            503, "credentials_unavailable", "Credential store is not configured."
        )
    name = request.path_params["name"]
    try:
        ctx.credentials.delete(name)
    except CredentialStoreError as exc:
        raise map_credential_store_error(exc) from exc
    except ValueError as exc:
        raise ApiHttpError(422, "validation_error", str(exc)) from exc
    if ctx.reload_providers is not None:
        ctx.reload_providers()
    return json_response({"name": name, "deleted": True})


async def search_items(request: Request) -> Response:
    ctx = get_ctx(request)
    q = request.query_params.get("q", "")
    pid = request.query_params.get("pid") or None
    sid = request.query_params.get("sid") or None
    limit = parse_int_param(
        request.query_params.get("limit"), 50, lo=1, hi=200, name="limit"
    )
    rows = ctx.store.search(q, project_id=pid, session_id=sid, limit=limit)
    sessions_out, artifacts_out = ctx.store.search_sessions_and_artifacts(
        q,
        item_rows=rows,
        project_id=pid,
        session_id=sid,
        limit=min(limit, 20),
    )
    return json_response(
        {
            "items": [row_dict(r) for r in rows],
            "sessions": sessions_out,
            "artifacts": artifacts_out,
            "next": None,
        }
    )


def _get_chatgpt_plan_ops(request: Request) -> Any:
    ops = getattr(request.app.state, "chatgpt_plan_ops", None)
    if ops is None:
        raise ApiHttpError(
            503,
            "chatgpt_plan_unavailable",
            "ChatGPT plan authentication is not configured.",
        )
    return ops


def _map_plan_error(exc: Exception) -> ApiHttpError:
    if isinstance(exc, ApiHttpError):
        return exc
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        status = 422 if code == "invalid_request" else 409
        return ApiHttpError(status, f"chatgpt_plan_{code}", str(exc))
    state = getattr(exc, "state", None)
    if isinstance(state, str) and state:
        return ApiHttpError(409, f"chatgpt_plan_{state}", str(exc))
    return ApiHttpError(500, "chatgpt_plan_error", str(exc))


async def chatgpt_plan_status_route(request: Request) -> Response:
    ops = _get_chatgpt_plan_ops(request)
    refresh = request.query_params.get("refresh") in ("1", "true", "yes")
    try:
        payload = await ops.status(refresh=refresh)
    except Exception as exc:
        raise _map_plan_error(exc) from exc
    return json_response(payload)


async def chatgpt_plan_login_start_route(request: Request) -> Response:
    ops = _get_chatgpt_plan_ops(request)
    body: ChatGptPlanLoginStartBody = await decode_body(
        request, ChatGptPlanLoginStartBody, allow_empty=True
    )
    try:
        payload = await asyncio.to_thread(
            ops.start_login,
            mode=body.mode,
            reconsent=body.reconsent,
            add=body.add,
            account=body.account,
            timeout=body.timeout,
        )
    except Exception as exc:
        raise _map_plan_error(exc) from exc
    return json_response(payload)


async def chatgpt_plan_login_status_route(request: Request) -> Response:
    ctx = get_ctx(request)
    ops = _get_chatgpt_plan_ops(request)
    try:
        payload = dict(ops.login_status())
        newly_connected = bool(ops.claim_activation())
        if newly_connected and ctx.reload_providers is not None:
            ctx.reload_providers()
        payload["reloaded"] = newly_connected
    except Exception as exc:
        raise _map_plan_error(exc) from exc
    return json_response(payload)


async def chatgpt_plan_login_complete_route(request: Request) -> Response:
    ctx = get_ctx(request)
    ops = _get_chatgpt_plan_ops(request)
    body: ChatGptPlanLoginCompleteBody = await decode_body(
        request, ChatGptPlanLoginCompleteBody
    )
    try:
        payload = await asyncio.to_thread(
            ops.complete_login,
            attempt_id=body.attempt_id,
            callback_url=body.callback_url,
        )
    except Exception as exc:
        raise _map_plan_error(exc) from exc
    if ctx.reload_providers is not None:
        ctx.reload_providers()
    return json_response(payload)


async def chatgpt_plan_login_cancel_route(request: Request) -> Response:
    ops = _get_chatgpt_plan_ops(request)
    try:
        payload = ops.cancel_login()
    except Exception as exc:
        raise _map_plan_error(exc) from exc
    return json_response(payload)


async def chatgpt_plan_disconnect_route(request: Request) -> Response:
    ctx = get_ctx(request)
    ops = _get_chatgpt_plan_ops(request)
    body: ChatGptPlanDisconnectBody = await decode_body(
        request, ChatGptPlanDisconnectBody, allow_empty=True
    )
    try:
        payload = await asyncio.to_thread(ops.disconnect, account=body.account)
    except Exception as exc:
        raise _map_plan_error(exc) from exc
    if ctx.reload_providers is not None:
        ctx.reload_providers()
    return json_response(payload)


async def list_providers_route(request: Request) -> Response:
    ctx = get_ctx(request)
    list_fn = getattr(request.app.state, "list_providers_fn", None)
    if callable(list_fn):
        return json_response(list_fn())

    # Fallback when create_app(...) is used directly without build_v1_app.
    raw_providers = getattr(ctx.llm, "_providers", None)
    cred_names: set[str] = set()
    if ctx.credentials is not None:
        try:
            cred_names = set(ctx.credentials.names())
        except Exception:
            cred_names = set()
    providers_out: list[dict[str, Any]] = []
    if isinstance(raw_providers, dict):
        for pname, cfg in sorted(raw_providers.items()):
            cred_name = getattr(cfg, "credential_name", None)
            has_cred = bool(getattr(cfg, "api_key", "")) or (
                bool(cred_name) and cred_name in cred_names
            )
            base_url = str(getattr(cfg, "base_url", ""))
            providers_out.append(
                {
                    "name": str(getattr(cfg, "name", pname)),
                    "kind": str(getattr(cfg, "kind", "openai_chat")),
                    "base_url": base_url,
                    "models": list(getattr(cfg, "models", ())),
                    "has_credential": has_cred,
                    "credential_name": cred_name,
                    "is_local": is_local_base_url(base_url),
                }
            )
    plan_summary: dict[str, Any] = {
        "state": "login_required",
        "available": False,
        "account_id": None,
    }
    ops = getattr(request.app.state, "chatgpt_plan_ops", None)
    if ops is not None and hasattr(ops, "local_summary"):
        try:
            plan_summary = dict(ops.local_summary())
        except Exception:
            pass
    return json_response(
        {
            "providers": providers_out,
            "presets": list(_FALLBACK_PROVIDER_PRESETS),
            "default_provider": getattr(ctx.llm, "_default_provider", None),
            "default_model": ctx.default_model or ctx.turn_loop.default_model,
            "reviewer_model": ctx.reviewer_model,
            "chatgpt_plan": plan_summary,
            "effort_levels": list(EFFORT_LEVELS),
            "speed_tiers": list(SPEED_TIERS),
        }
    )


async def probe_provider_route(request: Request) -> Response:
    ctx = get_ctx(request)
    probe_fn = getattr(request.app.state, "probe_provider_fn", None)
    if not callable(probe_fn):
        raise ApiHttpError(
            503, "probe_unavailable", "Provider model probing is not configured."
        )
    body: ProviderProbeBody = await decode_body(request, ProviderProbeBody)

    # Optionally hydrate defaults from an already-configured provider.
    configured_cfg: Any = None
    raw_providers = getattr(ctx.llm, "_providers", None)
    if body.provider and isinstance(raw_providers, dict):
        configured_cfg = raw_providers.get(body.provider)

    kind = body.kind or (
        getattr(configured_cfg, "kind", None) if configured_cfg is not None else None
    )
    if not kind:
        raise ApiHttpError(
            422,
            "validation_error",
            "Specify 'kind' or a configured 'provider' name.",
        )
    base_url = (
        (body.base_url or "").strip()
        or (str(getattr(configured_cfg, "base_url", "")).strip() if configured_cfg is not None else "")
        or _DEFAULT_PROVIDER_URLS.get(str(kind), "")
    )
    cred_name = body.credential_name
    if cred_name is None and configured_cfg is not None:
        cred_name = getattr(configured_cfg, "credential_name", None)
    extra_headers = (
        dict(getattr(configured_cfg, "extra_headers", {}))
        if configured_cfg is not None
        else None
    )

    secret = ""
    if body.api_key is not None and body.api_key.strip():
        secret = body.api_key.strip()
    elif cred_name:
        if ctx.credentials is None:
            raise ApiHttpError(
                503, "credentials_unavailable", "Credential store is not configured."
            )
        try:
            fetched = ctx.credentials.get(cred_name)
        except CredentialStoreError as exc:
            raise map_credential_store_error(exc) from exc
        if fetched:
            secret = fetched.strip()
    elif configured_cfg is not None and getattr(configured_cfg, "api_key", ""):
        secret = str(configured_cfg.api_key).strip()

    t0 = time.perf_counter()
    try:
        models = await probe_fn(
            kind=kind,
            base_url=base_url,
            api_key=secret,
            extra_headers=extra_headers,
        )
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        return json_response(
            {
                "ok": True,
                "kind": kind,
                "base_url": base_url,
                "models": models,
                "model_ids": [
                    str(m["id"]) for m in models if isinstance(m, dict) and m.get("id")
                ],
                "latency_ms": latency_ms,
            }
        )
    except Exception as exc:
        latency_ms = int(round((time.perf_counter() - t0) * 1000))
        err_text = str(exc)
        if secret and len(secret) >= 4:
            err_text = err_text.replace(secret, "[REDACTED]")
        return json_response(
            {
                "ok": False,
                "kind": kind,
                "base_url": base_url,
                "models": [],
                "model_ids": [],
                "latency_ms": latency_ms,
                "error": err_text,
            }
        )
