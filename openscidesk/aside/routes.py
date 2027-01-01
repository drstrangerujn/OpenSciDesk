"""Access-controlled endpoints for the contextual Aside drawer."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from openscidesk.osd import egress_sync
from openscidesk.osd.errors import OsdError

from .store import AsideStore


def _authorize(handler: Any, store: Any, session_id: Any) -> dict[str, Any]:
    del handler
    if not isinstance(session_id, str) or not session_id:
        raise ValueError("session_id is required")
    frame = store.get_frame(session_id)
    if not frame or frame.get("root_frame_id") not in (None, session_id):
        raise OsdError(404, "session not found")
    return frame


def _resolve_llm_and_model(store: Any, runner: Any) -> tuple[Any, str | None]:
    llm = getattr(runner, "llm", None) if runner is not None else None
    if llm is None and runner is not None:
        ctx = getattr(runner, "_ctx", None)
        llm = getattr(ctx, "llm", None) if ctx is not None else None
    if llm is None or type(llm).__name__ == "StubLlmPort":
        return None, None

    providers = getattr(llm, "_providers", None)
    model_name: str | None = None
    if store is not None and callable(getattr(store, "get_setting", None)):
        for key in ("llm.default_model", "default_model", "llm.reviewer_model"):
            val = store.get_setting(key)
            if isinstance(val, str) and val.strip():
                model_name = val.strip()
                break
    if not model_name and isinstance(providers, dict) and providers:
        default_prov = getattr(llm, "_default_provider", None)
        prov_cfg = providers.get(default_prov) if default_prov else next(iter(providers.values()))
        models = getattr(prov_cfg, "models", ()) if prov_cfg is not None else ()
        if models:
            model_name = str(models[0])
    if isinstance(providers, dict) and not providers:
        return None, None
    return llm, model_name


def _v1_completion(cfg: Any, store: Any, runner: Any):
    del cfg
    llm, model_name = _resolve_llm_and_model(store, runner)
    if llm is None:
        raise OsdError(
            503,
            "configure an available model for Aside",
            "aside_model_unavailable",
        )

    direct = getattr(llm, "complete", None)
    if callable(direct):
        def complete_direct(messages, *, tools):
            if tools:
                raise ValueError("Aside accepts text-only completions")
            return direct(messages, max_tokens=1200)

        return complete_direct

    stream_fn = getattr(llm, "stream", None)
    if not callable(stream_fn) or not model_name:
        raise OsdError(
            503,
            "configure an available model for Aside",
            "aside_model_unavailable",
        )

    from openscidesk.runtime.ports import LlmRequest

    def complete_stream(messages, *, tools):
        if tools:
            raise ValueError("Aside accepts text-only completions")
        system_parts = [
            str(m.get("content") or "")
            for m in messages
            if isinstance(m, dict) and m.get("role") == "system"
        ]
        chat_msgs = [
            m
            for m in messages
            if isinstance(m, dict) and m.get("role") != "system"
        ]
        req = LlmRequest(
            model=model_name,
            system="\n\n".join(system_parts),
            messages=chat_msgs,
            max_output_tokens=1200,
        )

        async def _collect() -> str:
            parts: list[str] = []
            async for ev in stream_fn(req):
                if getattr(ev, "kind", None) == "text":
                    parts.append(str(getattr(ev, "text", "")))
            return "".join(parts)

        return egress_sync._run_sync(_collect())

    return complete_stream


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
                raise OsdError(404, "aside not found")
            _authorize(handler, store, thread["session_id"])
            if match[2]:
                db.exchange(
                    thread,
                    body.get("question", body.get("content")),
                    complete or _v1_completion(cfg, store, runner),
                    request_id=body.get("request_id"),
                )
            payload = {"thread": thread, "messages": db.messages(match[1])}
        elif method == "POST":
            frame = _authorize(handler, store, body.get("session_id"))
            artifact_id, version_id = body.get("artifact_id"), body.get("version_id")
            if version_id:
                version = store.version_meta(version_id)
                if not version or artifact_id not in (None, version["artifact_id"]):
                    raise OsdError(404, "artifact version not found")
                artifact_id = version["artifact_id"]
            if artifact_id:
                artifact = store.get_artifact(artifact_id)
                if not artifact or (
                    artifact.get("root_frame_id") != body["session_id"]
                    and artifact.get("project_id") != frame.get("project_id")
                ):
                    raise OsdError(404, "artifact not found")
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
    except OsdError as error:
        body_out = {"error": error.message}
        if error.error_code:
            body_out["code"] = error.error_code
        handler._json(body_out, error.code)
    except (ValueError, TypeError):
        handler._json({"error": "invalid aside request"}, 400)
    except RuntimeError:
        handler._json({"error": "aside completion unavailable"}, 502)
    else:
        handler._json({"ok": True, **payload}, 200)
    return True
