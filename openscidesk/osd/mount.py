"""Starlette `/osd` mount, OsdHandler compatibility layer, and pluggable route dispatcher."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from openscidesk import PRODUCT_NAME, __version__
from openscidesk import chatgpt_plan_auth as _plan_auth
from openscidesk.osd.adapter import OsdConfig, OsdRunner, OsdStore
from openscidesk.osd.errors import OsdError, WorkbenchError, error_code_for
from openscidesk.osd.local_folders import list_local_folders
from openscidesk.runtime.llm.chatgpt_plan import (
    PLAN_MESSAGES,
    clear_plan_catalog,
    local_plan_status,
)

log = logging.getLogger("openscidesk.osd")

MAX_BODY = 32 << 20
JSON_TYPE = "application/json; charset=utf-8"

OsdDispatchFn = Callable[
    ["OsdHandler", str, str, dict[str, list[str]], Any, Any, Any],
    bool,
]

_GLOBAL_HANDLERS: dict[str, OsdDispatchFn] = {}

# Built-in C3-B zero-openai4s `/osd/<prefix>/*` modules.
_LAZY_C3B_MODULES: dict[str, str] = {
    "packs": "openscidesk.domain_packs.routes",
    "skills": "openscidesk.skills_hub.routes",
    "aside": "openscidesk.aside.routes",
    "activity": "openscidesk.activity_routes",
    "usage": "openscidesk.usage_stats",
    "artifacts": "openscidesk.artifacts_routes",
    "toolkit": "openscidesk.research_toolkit_routes",
    "updates": "openscidesk.product_updates",
    "doctor": "openscidesk.env_doctor",
    "lab-profile": "openscidesk.lab_profile",
    "templates": "openscidesk.research_templates",
}

# Parallel C3-A `/osd/<prefix>/*` modules loaded lazily via try/import so C3-B
# remains green standalone and C3-A lights up automatically once merged.
_LAZY_C3A_MODULES: dict[str, str] = {
    "connectors": "openscidesk.connectors.routes",
    "preview": "openscidesk.preview.routes",
    "docs": "openscidesk.documents.routes",
    "compute": "openscidesk.compute.routes",
    "mcp": "openscidesk.mcp_registry.routes",
}


def _dispatch_lazy_module(
    prefix: str,
    module_name: str,
    *,
    optional: bool,
    handler: OsdHandler,
    method: str,
    sub_path: str,
    query: dict[str, list[str]],
    cfg: OsdConfig,
    store: OsdStore,
    runner: OsdRunner,
) -> bool:
    try:
        mod = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if optional and (
            exc.name == module_name
            or (exc.name or "").startswith(("openai4s", "openscidesk."))
        ):
            log.warning("optional /osd module %s unavailable: %s", module_name, exc)
            handler._json(
                {
                    "error": f"module {prefix} is not loaded",
                    "code": "module_unavailable",
                },
                501,
            )
            return True
        raise
    if prefix == "doctor" and sub_path == "/":
        sub_path = "/doctor"
    return bool(mod.handle(handler, method, sub_path, query, cfg, store, runner))


def _normalize_prefix(prefix: str) -> str:
    clean = str(prefix or "").strip().strip("/")
    if clean.startswith("osd/"):
        clean = clean.removeprefix("osd/").strip("/")
    if not clean:
        raise ValueError("OSD route prefix must not be empty")
    return clean


def register_osd_handler(prefix: str, handler: OsdDispatchFn) -> None:
    """Register a decoupled `/osd/<prefix>/*` handler on the global dispatch table."""
    _GLOBAL_HANDLERS[_normalize_prefix(prefix)] = handler


def unregister_osd_handler(prefix: str) -> None:
    """Remove a previously registered `/osd/<prefix>/*` handler."""
    _GLOBAL_HANDLERS.pop(_normalize_prefix(prefix), None)


def registered_osd_handlers() -> dict[str, OsdDispatchFn]:
    """Return a shallow copy of currently registered global `/osd` prefix handlers."""
    return dict(_GLOBAL_HANDLERS)


class OsdHandler:
    """The minimal v0.6 gateway handler surface consumed by `/osd` routes."""

    _team_identity = None

    def __init__(self, headers: Any, raw: bytes) -> None:
        self.headers = headers
        self._raw = raw
        self.response: Response | None = None

    def _body(self) -> dict[str, Any]:
        if not self._raw.strip():
            return {}
        try:
            value = json.loads(self._raw)
        except (ValueError, RecursionError):
            raise ValueError("request body must be valid JSON") from None
        if not isinstance(value, dict):
            raise ValueError("request body must be a JSON object")
        return value

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        self._send(status, body.encode("utf-8", "replace"), JSON_TYPE)

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: dict[str, str] | None = None,
    ) -> None:
        if self.response is not None:
            raise RuntimeError("the /osd route answered twice")
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            **{k: v for k, v in (extra or {}).items() if v},
        }
        if status != 304:
            headers["Content-Type"] = content_type
        self.response = Response(b"" if status == 304 else body, status, headers)


def _error(status: int, message: str, code: str) -> Response:
    handler = OsdHandler({}, b"")
    handler._json({"error": message, "code": code}, status)
    assert handler.response is not None
    return handler.response


class OsdRouter:
    """Pluggable zero-openai4s `/osd` route dispatcher."""

    def __init__(
        self,
        *,
        app: Starlette | None = None,
        handlers: dict[str, OsdDispatchFn] | None = None,
    ) -> None:
        self._app = app
        self._local_handlers: dict[str, OsdDispatchFn] = {}
        for prefix, fn in (handlers or {}).items():
            self.register(prefix, fn)

    def register(self, prefix: str, handler: OsdDispatchFn) -> None:
        self._local_handlers[_normalize_prefix(prefix)] = handler

    def unregister(self, prefix: str) -> None:
        self._local_handlers.pop(_normalize_prefix(prefix), None)

    def _reload_providers(self) -> None:
        if self._app is None:
            return
        ctx = getattr(self._app.state, "ctx", None)
        reload_fn = getattr(ctx, "reload_providers", None)
        if callable(reload_fn):
            reload_fn()

    def _chatgpt_plan_ops(self) -> Any:
        if self._app is None:
            return None
        return getattr(self._app.state, "chatgpt_plan_ops", None)

    def _handle_chatgpt_plan(
        self,
        handler: OsdHandler,
        method: str,
        rest: str,
        query: dict[str, list[str]],
        cfg: OsdConfig,
    ) -> bool:
        m = method.upper()
        ops = self._chatgpt_plan_ops()
        data_dir = Path(cfg.data_dir)

        if m == "GET" and rest == "/chatgpt-plan":
            refresh = (query.get("refresh") or [""])[0].strip().lower() in (
                "1",
                "true",
                "yes",
            )
            if ops is not None:
                if refresh and hasattr(ops, "status"):
                    try:
                        payload = asyncio.run(ops.status(refresh=True))
                    except Exception:  # noqa: BLE001
                        payload = ops.local_summary()
                else:
                    payload = ops.local_summary()
                handler._json({"ok": True, **payload}, 200)
                return True
            raw = _plan_auth.plan_status(data_dir)
            state, account_id = local_plan_status(data_dir)
            handler._json(
                {
                    "ok": True,
                    "state": state,
                    "available": state == "connected",
                    "account_id": account_id or raw.get("account_id"),
                    "accounts": list(raw.get("accounts") or ()),
                    **({"message": PLAN_MESSAGES[state]} if state in PLAN_MESSAGES else {}),
                },
                200,
            )
            return True

        if m == "GET" and rest == "/chatgpt-plan/login/status":
            if ops is not None:
                login_state = dict(ops.login_status())
                newly_connected = bool(ops.claim_activation())
            else:
                login_state = dict(_plan_auth.web_login_status(data_dir))
                newly_connected = bool(_plan_auth.claim_web_login_activation(data_dir))
            if newly_connected:
                self._reload_providers()
            handler._json({"ok": True, **login_state, "reloaded": newly_connected}, 200)
            return True

        if m == "POST" and rest == "/chatgpt-plan/login/start":
            body = handler._body()
            mode = body.get("mode", "loopback")
            if not isinstance(mode, str):
                raise ValueError("mode must be a string")
            account = body.get("account")
            if account is not None and not isinstance(account, str):
                raise ValueError("account must be a string")
            try:
                if ops is not None:
                    started = ops.start_login(
                        mode=mode.strip().lower() or "loopback",
                        reconsent=bool(body.get("reconsent", False)),
                        add=bool(body.get("add", False)),
                        account=account,
                    )
                else:
                    started = _plan_auth.start_web_login(
                        data_dir,
                        mode=mode.strip().lower() or "loopback",
                        reconsent=bool(body.get("reconsent", False)),
                        add=bool(body.get("add", False)),
                        account=account,
                    )
            except _plan_auth.PlanAuthError as exc:
                if exc.code == "invalid_request":
                    raise ValueError(str(exc)) from None
                raise OsdError(409, str(exc), f"chatgpt_plan_{exc.code}") from None
            handler._json({"ok": True, **started}, 200)
            return True

        if m == "POST" and rest == "/chatgpt-plan/login/complete":
            body = handler._body()
            attempt_id = body.get("attempt_id")
            callback_url = body.get("callback_url")
            if not isinstance(attempt_id, str) or not attempt_id.strip():
                raise ValueError("attempt_id is required")
            if not isinstance(callback_url, str) or not callback_url.strip():
                raise ValueError("callback_url is required")
            try:
                if ops is not None:
                    result = ops.complete_login(
                        attempt_id=attempt_id.strip(),
                        callback_url=callback_url.strip(),
                    )
                else:
                    result = _plan_auth.complete_web_login(
                        data_dir,
                        attempt_id=attempt_id.strip(),
                        callback_url=callback_url.strip(),
                    )
            except _plan_auth.PlanAuthError as exc:
                raise OsdError(409, str(exc), f"chatgpt_plan_{exc.code}") from None
            self._reload_providers()
            handler._json({"ok": True, **result}, 200)
            return True

        if m == "POST" and rest == "/chatgpt-plan/login/cancel":
            cancelled = ops.cancel_login() if ops is not None else _plan_auth.cancel_web_login()
            handler._json({"ok": True, **cancelled}, 200)
            return True

        if m == "POST" and rest == "/chatgpt-plan/disconnect":
            body = handler._body()
            account = body.get("account")
            if account is not None and not isinstance(account, str):
                raise ValueError("account must be a string")
            try:
                if ops is not None:
                    result = ops.disconnect(account=account)
                else:
                    result = _plan_auth.disconnect_plan(data_dir, account=account)
                    clear_plan_catalog()
            except (OSError, _plan_auth.PlanAuthError) as exc:
                raise OsdError(409, str(exc), "chatgpt_plan_authorization_unavailable") from None
            self._reload_providers()
            revoked = (
                result.get("revocation_confirmed", False)
                if isinstance(result, dict)
                else bool(result)
            )
            summary = (
                ops.local_summary()
                if ops is not None
                else {"state": local_plan_status(data_dir)[0], "available": False}
            )
            handler._json({"ok": True, **summary, "revocation_confirmed": revoked}, 200)
            return True

        return False

    def handle(
        self,
        handler: OsdHandler,
        method: str,
        sub: str,
        query: dict[str, list[str]],
        cfg: OsdConfig,
        store: OsdStore,
        runner: OsdRunner,
    ) -> bool:
        if not (sub == "/osd" or sub.startswith("/osd/")):
            return False
        m = str(method or "").upper()

        if m == "GET" and sub == "/osd/health":
            handler._json(
                {
                    "ok": True,
                    "product": PRODUCT_NAME,
                    "version": __version__,
                    "telemetry_disabled": True,
                    "cookie_max_age_days": 30,
                    "pubmed_enabled": True,
                },
                200,
            )
            return True

        if m == "GET" and sub == "/osd/capabilities":
            isolation = "none"
            if self._app is not None:
                ctx = getattr(self._app.state, "ctx", None)
                if ctx is not None and hasattr(ctx, "isolation_level"):
                    isolation = ctx.isolation_level()
            handler._json(
                {
                    "ok": True,
                    "local_project_folders": True,
                    "local_project_folders_enabled": True,
                    "sandbox_mode": isolation,
                },
                200,
            )
            return True

        # G8: local folder picker
        if m == "GET" and sub == "/osd/local-folders":
            raw_path = (query.get("path") or [None])[0]
            try:
                payload = list_local_folders(raw_path)
            except PermissionError as exc:
                raise OsdError(403, str(exc), "permission_denied") from None
            except ValueError as exc:
                raise OsdError(400, str(exc), "invalid_path") from None
            handler._json(payload, 200)
            return True

        # Legacy ChatGPT-plan endpoints bridged directly to v1 auth & ops
        if sub == "/osd/models/chatgpt-plan" or sub.startswith("/osd/models/chatgpt-plan/"):
            rest = sub.removeprefix("/osd/models")
            return self._handle_chatgpt_plan(handler, m, rest, query, cfg)

        # Pluggable prefix dispatch table (instance overrides global registry)
        tail = sub.removeprefix("/osd/")
        prefix, slash, rest = tail.partition("/")
        if not prefix:
            return False
        sub_path = (slash + rest) if slash else "/"
        target_fn = self._local_handlers.get(prefix) or _GLOBAL_HANDLERS.get(prefix)
        if target_fn is not None:
            return bool(target_fn(handler, m, sub_path, query, cfg, store, runner))
        c3b_mod = _LAZY_C3B_MODULES.get(prefix)
        if c3b_mod is not None:
            return _dispatch_lazy_module(
                prefix,
                c3b_mod,
                optional=False,
                handler=handler,
                method=m,
                sub_path=sub_path,
                query=query,
                cfg=cfg,
                store=store,
                runner=runner,
            )
        c3a_mod = _LAZY_C3A_MODULES.get(prefix)
        if c3a_mod is not None:
            return _dispatch_lazy_module(
                prefix,
                c3a_mod,
                optional=True,
                handler=handler,
                method=m,
                sub_path=sub_path,
                query=query,
                cfg=cfg,
                store=store,
                runner=runner,
            )
        return False


def osd_endpoint(
    dispatch: OsdDispatchFn,
    cfg: Any,
    store: Any,
    runner: Any,
) -> Callable[[Request], Any]:
    """Build a Starlette ASGI endpoint wrapping synchronous `/osd` route handlers."""

    async def endpoint(request: Request) -> Response:
        raw = bytearray()
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return _error(413, "request body is too large", "body_too_large")
        handler = OsdHandler(request.headers, bytes(raw))
        query = parse_qs(request.scope["query_string"].decode("latin-1"))
        try:
            handled = await run_in_threadpool(
                dispatch,
                handler,
                request.method,
                request.scope["path"],
                query,
                cfg,
                store,
                runner,
            )
        except OsdError as exc:
            return _error(exc.code, exc.message, exc.error_code or error_code_for(exc.code))
        except WorkbenchError as exc:
            return _error(exc.status, exc.message, exc.code)
        except ValueError as exc:
            return _error(400, str(exc), "invalid_request")
        except Exception:
            log.exception(
                "/osd route failed: %s %s", request.method, request.scope["path"]
            )
            return _error(500, "internal error", "internal_error")
        if handler.response is not None:
            return handler.response
        if handled:
            log.error("/osd route sent no response: %s", request.scope["path"])
            return _error(500, "internal error", "internal_error")
        return _error(404, "not found", "not_found")

    return endpoint


def mount_osd(
    app: Starlette,
    *,
    data_dir: Path | str,
    workspace: Path | str | None = None,
    router: OsdRouter | None = None,
) -> OsdRouter:
    """Attach `/osd` and `/osd/{path:path}` routes to a v1 Starlette app."""
    ctx = app.state.ctx
    store_obj = app.state.store
    data_path = Path(data_dir).expanduser().resolve()
    osd_store = OsdStore(
        store_obj,
        data_dir=data_path,
        credentials=ctx.credentials,
    )
    osd_cfg = OsdConfig(
        data_dir=data_path,
        artifacts_dir=data_path / "osd-cache",
        team_mode=False,
        store=osd_store,
    )
    osd_runner = OsdRunner(
        ctx,
        data_dir=data_path,
        default_workspace=workspace,
    )
    osd_router = router if router is not None else OsdRouter(app=app)
    endpoint = osd_endpoint(osd_router.handle, osd_cfg, osd_store, osd_runner)
    methods = ["GET", "POST", "PUT", "PATCH", "DELETE"]
    app.router.routes.append(Route("/osd", endpoint, methods=methods, name="osd-root"))
    app.router.routes.append(
        Route("/osd/{path:path}", endpoint, methods=methods, name="osd-mount")
    )
    app.state.osd_cfg = osd_cfg
    app.state.osd_store = osd_store
    app.state.osd_runner = osd_runner
    app.state.osd_router = osd_router
    return osd_router


__all__ = [
    "JSON_TYPE",
    "MAX_BODY",
    "OsdDispatchFn",
    "OsdHandler",
    "OsdRouter",
    "mount_osd",
    "osd_endpoint",
    "register_osd_handler",
    "registered_osd_handlers",
    "unregister_osd_handler",
]
