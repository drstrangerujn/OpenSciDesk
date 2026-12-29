"""Lazy routing for the OpenSciDesk API namespace."""

from __future__ import annotations

import importlib
from typing import Any

from openai4s.server import team_policy
from openai4s.server.contract import RouteSpec
from openscidesk import PRODUCT_NAME, __version__

HEALTH_ROUTE = RouteSpec("osd.health", "GET", "/osd/health", mutates=False)
CAPABILITIES_ROUTE = RouteSpec("osd.capabilities", "GET", "/osd/capabilities", mutates=False)
UPDATE_STATUS_ROUTE = RouteSpec("osd.updates.status", "GET", "/osd/updates/status", mutates=False)
UPDATE_APPLY_ROUTE = RouteSpec("osd.updates.apply", "POST", "/osd/updates/apply", mutates=True)

_PACKAGES = {
    "models": "dual_slot",
    "connectors": "connectors",
    "mcp": "mcp_registry",
    "review": "review",
    "compute": "compute",
    "docs": "documents",
    "migration": "migration",
    "packs": "domain_packs",
    "preview": "preview",
    "aside": "aside",
    "skills": "skills_hub",
}


def handle(
    handler: Any,
    method: str,
    sub: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    if not (sub == "/osd" or sub.startswith("/osd/")):
        return False
    # The gateway dispatches here before its own instance-config guard runs, so
    # the shared policy table has to be asked again for this namespace.
    if team_policy.is_admin_only_surface(
        str(method or "").upper(), sub
    ) and not team_policy.may_change_instance_config(handler):
        handler._json({"error": "admin only", "code": "admin_only"}, 403)
        return True
    if HEALTH_ROUTE.match(method, sub) is not None:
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
    if CAPABILITIES_ROUTE.match(method, sub) is not None:
        from openai4s.project_folders import ProjectFolderError, require_local_project_folders
        from openai4s.security.sandbox import _sandbox_mode
        from openscidesk.documents.render_tools import (
            pdf_render_available,
            tex_compile_available,
        )
        from openscidesk.review.async_review import get_async_review_config

        try:
            require_local_project_folders(cfg)
            local_folders = True
        except (ProjectFolderError, Exception):
            local_folders = False
        async_cfg = get_async_review_config(store)
        handler._json(
            {
                "ok": True,
                "local_project_folders": local_folders,
                "local_project_folders_enabled": local_folders,
                "sandbox_mode": _sandbox_mode(None),
                "async_review_enabled": bool(async_cfg.get("enabled", True)),
                "tex_compile_available": tex_compile_available(),
                "pdf_render_available": pdf_render_available(),
            },
            200,
        )
        return True
    if sub.startswith("/osd/updates/"):
        from openscidesk import product_updates

        return product_updates.handle(
            handler, method, sub.removeprefix("/osd/updates"), query, cfg, store, runner
        )
    if sub.startswith("/osd/specialists/"):
        from openscidesk import specialists_routes

        return specialists_routes.handle(
            handler,
            method,
            sub.removeprefix("/osd/specialists"),
            query,
            cfg,
            store,
            runner,
        )
    if sub.startswith("/osd/artifacts/"):
        from openscidesk import artifacts_routes

        return artifacts_routes.handle(
            handler,
            method,
            sub.removeprefix("/osd/artifacts"),
            query,
            cfg,
            store,
            runner,
        )
    if sub.startswith("/osd/activity/"):
        from openscidesk import activity_routes

        return activity_routes.handle(
            handler,
            method,
            sub.removeprefix("/osd/activity"),
            query,
            cfg,
            store,
            runner,
        )
    if sub.startswith("/osd/usage/"):
        from openscidesk import usage_stats

        return usage_stats.handle(
            handler,
            method,
            sub.removeprefix("/osd/usage"),
            query,
            cfg,
            store,
            runner,
        )
    if sub.startswith("/osd/lab-profile/"):
        from openscidesk import lab_profile

        return lab_profile.handle(
            handler,
            method,
            sub.removeprefix("/osd/lab-profile"),
            query,
            cfg,
            store,
            runner,
        )
    if sub == "/osd/doctor" or sub.startswith("/osd/doctor/"):
        from openscidesk import env_doctor

        rest = "/doctor" if sub == "/osd/doctor" else sub.removeprefix("/osd/doctor")
        return env_doctor.handle(
            handler,
            method,
            rest,
            query,
            cfg,
            store,
            runner,
        )
    if sub == "/osd/templates" or sub.startswith("/osd/templates/"):
        from openscidesk import research_templates

        rest = (
            "/"
            if sub == "/osd/templates"
            else sub.removeprefix("/osd/templates")
        )
        return research_templates.handle(
            handler,
            method,
            rest,
            query,
            cfg,
            store,
            runner,
        )
    if sub == "/osd/toolkit" or sub.startswith("/osd/toolkit/"):
        from openscidesk import research_toolkit_routes

        rest = (
            "/"
            if sub == "/osd/toolkit"
            else sub.removeprefix("/osd/toolkit")
        )
        return research_toolkit_routes.handle(
            handler,
            method,
            rest,
            query,
            cfg,
            store,
            runner,
        )

    prefix, slash, rest = sub.removeprefix("/osd/").partition("/")
    pkg = _PACKAGES.get(prefix)
    if pkg is None:
        return False
    module_name = f"openscidesk.{pkg}.routes"
    try:
        routes = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
        handler._json({"error": f"module {pkg} not loaded"}, 501)
        return True
    return routes.handle(handler, method, slash + rest, query, cfg, store, runner)
