"""Access-controlled endpoints for the contextual Aside drawer."""

from __future__ import annotations

import re
from pathlib import Path

from openai4s.server import team_policy
from openai4s.llm.chatgpt_plan import PLAN_MESSAGES, PLAN_PROVIDER, PlanAccessError
from openai4s.server.errors import GatewayError
from openscidesk.dual_slot.profiles import ModelSlotConfig, complete_profile
from openscidesk.dual_slot.routes import load_profiles

from .store import AsideStore


def _authorize(handler, store, session_id):
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id is required")
    frame = store.get_frame(session_id)
    if (
        not frame
        or frame.get("root_frame_id") not in (None, session_id)
        or not team_policy.may_use_session(
            store, getattr(handler, "_team_identity", None), session_id
        )
    ):
        raise GatewayError(404, "session not found")


def _profile_completion(cfg, store):
    slots = ModelSlotConfig.load(store, cfg.data_dir)
    profiles = load_profiles(store, cfg)
    from openscidesk.dual_slot.routes import default_author

    profile = profiles.get(slots.reviewer_profile_id)
    if (
        profile
        and profile.is_fast_tier
        and profile.provider == PLAN_PROVIDER
        and not profile.available
    ):
        raise GatewayError(
            503, PLAN_MESSAGES[profile.plan_state], "chatgpt_plan_" + profile.plan_state
        )
    if not profile or not profile.is_fast_tier or not profile.available:
        profile = default_author(slots, profiles, store, cfg)
    if profile and profile.provider == PLAN_PROVIDER and not profile.available:
        raise GatewayError(
            503, PLAN_MESSAGES[profile.plan_state], "chatgpt_plan_" + profile.plan_state
        )
    if not profile or not profile.available:
        raise GatewayError(503, "configure an available fast or author model for Aside")

    def complete(messages, *, tools):
        if tools:
            raise ValueError("Aside accepts text-only completions")
        return complete_profile(profile, messages, max_tokens=1200)

    return complete


def handle(handler, method, rest, query, cfg, store, runner, *, complete=None):
    match = re.fullmatch(r"/threads/([a-f0-9]{32})(/messages)?", rest)
    if rest == "/threads":
        if method not in {"GET", "POST"}:
            return False
    elif not match or method != ("POST" if match[2] else "GET"):
        return False
    try:
        body = handler._body() if method == "POST" else {}
        db = AsideStore(Path(cfg.data_dir) / "osd_aside.db")
        if match:
            thread = db.thread(match[1])
            if thread is None:
                raise GatewayError(404, "aside not found")
            _authorize(handler, store, thread["session_id"])
            if match[2]:
                db.exchange(
                    thread,
                    body.get("question", body.get("content")),
                    complete or _profile_completion(cfg, store),
                    request_id=body.get("request_id"),
                )
            payload = {"thread": thread, "messages": db.messages(match[1])}
        elif method == "POST":
            _authorize(handler, store, body.get("session_id"))
            artifact_id, version_id = body.get("artifact_id"), body.get("version_id")
            if version_id:
                version = store.version_meta(version_id)
                if not version or artifact_id not in (None, version["artifact_id"]):
                    raise GatewayError(404, "artifact version not found")
                artifact_id = version["artifact_id"]
            if artifact_id:
                artifact = store.get_artifact(artifact_id)
                if not artifact or artifact.get("root_frame_id") != body["session_id"]:
                    raise GatewayError(404, "artifact not found")
            thread = db.get_or_create(
                body["session_id"],
                body.get("anchor_key"),
                body.get("title", ""),
                artifact_id,
                version_id,
                body.get("excerpt", ""),
            )
            payload = {"thread": thread, "messages": db.messages(thread["aside_id"])}
        else:
            params = {
                k: v[0] if isinstance(v, list) and v else v for k, v in query.items()
            }
            _authorize(handler, store, params.get("session_id"))
            payload = {
                "threads": db.list_threads(
                    params["session_id"], params.get("anchor_key")
                )
            }
    except GatewayError as error:
        handler._json({"error": error.message}, error.code)
    except (ValueError, TypeError):
        handler._json({"error": "invalid aside request"}, 400)
    except PlanAccessError as error:
        handler._json({"error": str(error), "code": "chatgpt_plan_" + error.state}, 503)
    except RuntimeError:
        handler._json({"error": "aside completion unavailable"}, 502)
    else:
        handler._json({"ok": True, **payload}, 200)
    return True
