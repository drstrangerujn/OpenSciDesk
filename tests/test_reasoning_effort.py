"""Composer 快速/标准/深入 is a real turn setting, not inert UI.

The three levels map to the only effort fields this build serializes (OpenAI
Chat Completions' ``reasoning_effort`` and Responses' ``reasoning.effort``).
A level a provider or model cannot accept is refused before it is stored; the
session keeps it across reloads and turns, and a model switch clears it only
when the new model cannot use it.
"""

from __future__ import annotations

import io
import json

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.llm import effort as llm_effort
from openai4s.server import gateway as gateway_mod
from openai4s.server import local_auth
from tests.test_team_auth_routes import (  # noqa: F401  (fixture reuse)
    _fast_pbkdf2,
    _get,
    _login,
    _post,
    _TeamDaemon,
)


class _Hub:
    def emitter(self, root_frame_id):
        return lambda event: None

    def broadcast(self, root_frame_id, event):
        return None


@pytest.fixture
def api(tmp_path):
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="chatgpt", model="gpt-5.1", api_key="test-key"),
        max_turns=1,
    )
    runner = gateway_mod.SessionRunner(cfg, _Hub())
    handler_class = gateway_mod.make_handler(cfg, _Hub(), runner)
    token = local_auth.read_token(tmp_path) or ""

    def call(method, path, body=None):
        handler = object.__new__(handler_class)
        handler._correlation_id = "req-1"
        sent: dict = {}
        handler._send = (
            lambda code, payload, ctype, extra=None, security=None: sent.update(
                code=code, body=json.loads(payload.decode("utf-8"))
            )
        )
        handler.command = method
        handler.path = f"/api/v1{path}"
        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        handler.headers = {
            "Content-Length": str(len(raw)),
            "Content-Type": "application/json",
            local_auth.TOKEN_HEADER: token,
        }
        handler.rfile = io.BytesIO(raw)
        handler._route(method)
        return sent

    try:
        yield runner, call
    finally:
        runner.close()


def _profile(call, name, provider, model, api_key="sk-test"):
    created = call(
        "POST",
        "/model-profiles",
        {"name": name, "provider": provider, "model": model, "api_key": api_key},
    )
    assert created["code"] == 201, created
    return created["body"]["id"]


def _session_pinned_to(runner, call, profile_id):
    project = runner.store.create_project(name="p", description="", context="")
    if isinstance(project, dict):
        project = project["project_id"]
    created = call("POST", "/frames", {"project_id": project})
    assert created["code"] == 200, created
    frame = created["body"]["id"]
    assert call("POST", f"/model-profiles/{profile_id}/activate")["code"] == 200
    runner.bind_model_revision(frame)
    return frame


def _effort(frame_or_runner, frame=None):
    row = frame_or_runner.store.get_frame(frame) if frame else frame_or_runner
    return row.get("effort")


def test_levels_map_to_vendor_values_and_unsupported_models_are_excluded():
    assert llm_effort.vendor_effort("quick") == "low"
    assert llm_effort.vendor_effort("standard") == "medium"
    assert llm_effort.vendor_effort("deep") == "high"
    assert llm_effort.vendor_effort("xhigh") == "xhigh"
    assert llm_effort.supports_effort("chatgpt", "gpt-5.1")
    assert llm_effort.supports_effort("openai_responses", "o3")
    assert llm_effort.supports_effort("chatgpt_plan", "gpt-5.1")
    # Not reasoning families, and wires this build does not serialize effort on.
    assert not llm_effort.supports_effort("chatgpt", "gpt-4o")
    assert not llm_effort.supports_effort("claude", "claude-sonnet-4-5")
    with pytest.raises(ValueError):
        llm_effort.normalize_level("maximum")


def test_choosing_effort_persists_on_the_session_and_is_read_back(api):
    runner, call = api
    profile = _profile(call, "GPT", "chatgpt", "gpt-5.1")
    frame = _session_pinned_to(runner, call, profile)

    answer = call("POST", f"/frames/{frame}/reasoning-effort", {"level": "high"})
    assert answer["code"] == 200, answer
    assert answer["body"]["reasoning_effort"] == "high"
    assert answer["body"]["supported"] is True
    assert answer["body"]["vendor_effort"]["high"] == "high"
    assert _effort(runner, frame) == "high"

    # Legacy UI alias ("deep") is normalized cleanly to official "high".
    legacy = call("POST", f"/frames/{frame}/reasoning-effort", {"level": "deep"})
    assert legacy["code"] == 200, legacy
    assert legacy["body"]["reasoning_effort"] == "high"

    shown = call("GET", f"/frames/{frame}")
    assert shown["code"] == 200
    assert shown["body"]["reasoning_effort"] == "high"

    cleared = call("POST", f"/frames/{frame}/reasoning-effort", {"level": None})
    assert cleared["code"] == 200
    assert cleared["body"]["reasoning_effort"] is None
    assert _effort(runner, frame) is None


def test_effort_reaches_the_turn_configuration_the_adapter_serializes(api):
    runner, call = api
    profile = _profile(call, "GPT", "chatgpt", "gpt-5.1")
    frame = _session_pinned_to(runner, call, profile)
    assert call("POST", f"/frames/{frame}/reasoning-effort", {"level": "low"})["code"] == 200

    row = runner.store.get_frame(frame)
    state = runner._state(frame, row["project_id"])
    state.frozen_model_binding = (
        row.get("model_profile_id") or "",
        int(row.get("model_profile_revision") or 0),
    )
    state.effort = llm_effort.normalize_level(row["effort"])
    cfg = runner._llm_cfg(state, apply_user_key=False)
    assert cfg.reasoning_effort == "low"


def test_a_level_the_model_cannot_send_is_refused_and_nothing_is_stored(api):
    runner, call = api
    # `gpt-4o` is on an effort-capable provider but does not accept the field.
    profile = _profile(call, "4o", "chatgpt", "gpt-4o")
    frame = _session_pinned_to(runner, call, profile)

    refused = call("POST", f"/frames/{frame}/reasoning-effort", {"level": "high"})
    assert refused["code"] == 409, refused
    assert refused["body"]["code"] == "reasoning_effort_unsupported"
    assert _effort(runner, frame) is None

    invalid = call("POST", f"/frames/{frame}/reasoning-effort", {"level": "maximum"})
    assert invalid["code"] == 400
    assert invalid["body"]["code"] == "invalid_reasoning_effort"


def test_switching_models_clears_only_an_effort_the_new_model_cannot_use(api):
    runner, call = api
    gpt_a = _profile(call, "A", "chatgpt", "gpt-5.1", "sk-a")
    gpt_b = _profile(call, "B", "chatgpt", "gpt-5.2", "sk-b")
    claude = _profile(call, "C", "claude", "claude-sonnet-4-5", "sk-c")
    frame = _session_pinned_to(runner, call, gpt_a)
    assert call("POST", f"/frames/{frame}/reasoning-effort", {"level": "high"})["code"] == 200

    # Both OpenAI models accept it: the choice survives.
    assert call("POST", f"/frames/{frame}/model-binding", {"model_id": gpt_b})["code"] == 200
    assert _effort(runner, frame) == "high"

    # Claude does not: the dead level is cleared rather than left as inert UI.
    assert call("POST", f"/frames/{frame}/model-binding", {"model_id": claude})["code"] == 200
    assert _effort(runner, frame) is None


def test_a_message_can_carry_an_explicit_level_and_the_ticket_freezes_it(api):
    runner, call = api
    profile = _profile(call, "GPT", "chatgpt", "gpt-5.1")
    frame = _session_pinned_to(runner, call, profile)
    row = runner.store.get_frame(frame)

    seen: dict = {}

    def fake_run(*args, **kwargs):
        seen.update(kwargs)
        return {"status": "completed"}

    runner.run_message = fake_run  # type: ignore[assignment]
    job = runner.submit_message(
        frame,
        row["project_id"],
        "hello",
        effort="low",
        on_admitted=None,
    )
    assert job.done.wait(5)
    assert job.effort == "low"
    assert seen.get("effort") == "low"
    assert _effort(runner, frame) == "low"

    legacy_job = runner.submit_message(
        frame,
        row["project_id"],
        "legacy alias",
        effort="quick",
        on_admitted=None,
    )
    assert legacy_job.done.wait(5)
    assert legacy_job.effort == "low"
    assert _effort(runner, frame) == "low"


def test_chat_completions_payload_carries_the_session_effort(monkeypatch):
    from openai4s import llm

    captured: dict = {}

    def post_json(url, payload, headers, timeout):
        captured.update(url=url, payload=payload)
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        }

    monkeypatch.setattr(llm.transport, "post_json", post_json)
    monkeypatch.setenv("OPENAI4S_LLM_REASONING_EFFORT", "high")
    cfg = LLMConfig(
        provider="chatgpt",
        api_key="sk-test",
        base_url="https://api.openai.com/v1",
        model="gpt-5.1",
        reasoning_effort="medium",
    )
    llm.chat([{"role": "user", "content": "hi"}], cfg)
    assert captured["payload"]["reasoning_effort"] == "medium"


def test_responses_payload_carries_the_session_effort(monkeypatch):
    from openai4s import llm

    captured: dict = {}

    def post_sse(url, payload, headers, timeout, on_event):
        captured.update(url=url, payload=payload)
        on_event({"type": "response.output_text.delta", "delta": "ok"})
        on_event({"type": "response.completed", "response": {"output": [], "usage": {}}})

    monkeypatch.setattr(llm.transport, "post_sse", post_sse)
    cfg = LLMConfig(
        provider="openai_responses",
        api_key="sk-test",
        base_url="https://api.openai.com/v1",
        model="gpt-5",
        reasoning_effort="high",
    )
    llm.chat([{"role": "user", "content": "hi"}], cfg)
    assert captured["payload"]["reasoning"] == {"effort": "high"}


def test_a_queued_item_keeps_the_level_it_was_admitted_under(api):
    runner, call = api
    profile = _profile(call, "GPT", "chatgpt", "gpt-5.1")
    frame = _session_pinned_to(runner, call, profile)
    row = runner.store.get_frame(frame)

    seen: list[str | None] = []

    def fake_run(*args, **kwargs):
        seen.append(kwargs.get("effort"))
        return {"status": "completed"}

    runner.run_message = fake_run  # type: ignore[assignment]
    first = runner.submit_message(frame, row["project_id"], "one", effort="high")
    second = runner.submit_message(frame, row["project_id"], "two", effort="low")
    assert first.done.wait(5)
    assert second.done.wait(5)
    # Accepted order is preserved; neither re-reads the frame's later level.
    assert first.effort == "high"
    assert second.effort == "low"
    assert seen == ["high", "low"]


@pytest.mark.parametrize("model", [
    "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra",
    "gpt-6-astra", "gpt-6-sol", "gpt-6-luna",
])
def test_documented_gpt6_api_models_advertise_the_three_supported_levels(model):
    for provider in ("chatgpt", "openai_responses"):
        assert llm_effort.capability(provider, model)["vendor_effort"] == {
            "low": "low", "medium": "medium", "high": "high",
        }
    assert llm_effort.supports_effort("chatgpt_plan", model)


@pytest.mark.parametrize("model", ["gpt-6.1-astra", "gpt-6.3-sol", "gpt-6.2-sol-custom", "unknown"])
def test_unknown_gpt6_variants_do_not_inherit_the_api_capability(model):
    assert not llm_effort.supports_effort("openai_responses", model)


def test_plan_offers_xhigh_and_filters_to_the_catalog_levels():
    offered = llm_effort.capability("chatgpt_plan", "gpt-5.6-sol")
    assert offered["supported"] is True
    assert offered["levels"] == ["low", "medium", "high", "xhigh"]
    assert offered["vendor_effort"] == {
        "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh",
    }

    rich = llm_effort.capability(
        "chatgpt_plan",
        "gpt-6.2-sol",
        catalog_levels=[
            {"effort": "low", "description": "Fast responses"},
            {"effort": "medium", "description": "Balanced"},
            {"effort": "high", "description": "Deep thinking"},
            {"effort": "xhigh", "description": "Extra high"},
            {"effort": "max", "description": "Maximum reasoning"},
            {"effort": "ultra", "description": "Ultra deep reasoning"},
        ],
        catalog_default="low",
    )
    assert rich["levels"] == ["low", "medium", "high", "xhigh", "max", "ultra"]
    assert rich["default"] == "low"
    assert rich["vendor_effort"]["ultra"] == "ultra"
    assert rich["descriptions"] == {
        "low": "Fast responses",
        "medium": "Balanced",
        "high": "Deep thinking",
        "xhigh": "Extra high",
        "max": "Maximum reasoning",
        "ultra": "Ultra deep reasoning",
    }

    luna = llm_effort.capability(
        "chatgpt_plan",
        "gpt-6-luna",
        catalog_levels=["low", "medium", "high", "xhigh", "max"],
        catalog_default="medium",
    )
    assert luna["levels"] == ["low", "medium", "high", "xhigh", "max"]
    assert luna["default"] == "medium"

    # A non-reasoning catalog model with no level metadata offers nothing.
    assert llm_effort.capability("chatgpt_plan", "test-plan-model")["supported"] is False
    # The documented API wires keep their historical three levels.
    assert llm_effort.capability("chatgpt", "gpt-5.1")["levels"] == [
        "low", "medium", "high",
    ]


def test_speed_capability_and_normalization():
    assert llm_effort.normalize_speed(None) is None
    assert llm_effort.normalize_speed("  ") is None
    assert llm_effort.normalize_speed("priority") == "fast"
    assert llm_effort.normalize_speed("fast") == "fast"
    assert llm_effort.normalize_speed("standard") == "standard"
    assert llm_effort.normalize_speed("default") == "standard"
    with pytest.raises(ValueError):
        llm_effort.normalize_speed("turbo")

    assert llm_effort.vendor_service_tier("fast") == "priority"
    assert llm_effort.vendor_service_tier("standard") is None
    assert llm_effort.supports_speed("chatgpt_plan", "gpt-5.6-sol")
    assert not llm_effort.supports_speed("chatgpt_plan", "test-plan-model")
    assert llm_effort.supports_speed(
        "chatgpt", "gpt-5.1", base_url="https://api.openai.com/v1"
    )
    assert not llm_effort.supports_speed(
        "chatgpt", "gpt-5.1", base_url="https://proxy.example/v1"
    )
    assert llm_effort.supports_speed("chatgpt_plan", "gpt-5.6-sol", catalog_tiers=["priority"])
    assert not llm_effort.supports_speed("chatgpt_plan", "gpt-5.6-sol", catalog_tiers=[])
    assert llm_effort.speed_capability(
        "chatgpt_plan",
        "gpt-5.6-sol",
        catalog_tiers=[
            {"id": "priority", "name": "Fast", "description": "2x speed, increased usage"}
        ],
    ) == {
        "supported": True,
        "levels": ["standard", "fast"],
        "default": "standard",
        "vendor_tier": {"fast": "priority"},
        "tier_name": "Fast",
        "tier_description": "2x speed, increased usage",
    }
    assert llm_effort.speed_capability("claude", "claude-sonnet-4-5")["supported"] is False


def test_plan_responses_payload_carries_explicit_effort_and_service_tier(monkeypatch, tmp_path):
    from openai4s.llm.providers import responses as responses_mod

    monkeypatch.setattr(
        responses_mod, "authorized_plan_model", lambda *_args, **_kwargs: "tok"
    )
    captured: dict = {}

    def stream(url, payload, headers, timeout, consume):
        captured.update(payload)
        consume({"type": "response.completed", "response": {"output": []}})

    cfg = LLMConfig(
        provider="chatgpt_plan",
        oauth_data_dir=tmp_path,
        model="gpt-5.6-sol",
        reasoning_effort="high",
        service_tier="priority",
    )
    responses_mod._chat_responses(
        [{"role": "user", "content": "hi"}],
        cfg,
        cfg.base_url,
        cfg.model,
        10,
        0,
        None,
        post_sse=stream,
    )
    assert captured["reasoning"] == {"effort": "high"}
    assert captured["service_tier"] == "priority"

    captured.clear()
    default_cfg = LLMConfig(
        provider="chatgpt_plan", oauth_data_dir=tmp_path, model="gpt-5.6-sol"
    )
    responses_mod._chat_responses(
        [{"role": "user", "content": "hi"}],
        default_cfg,
        default_cfg.base_url,
        default_cfg.model,
        10,
        0,
        None,
        post_sse=stream,
    )
    assert "reasoning" not in captured
    assert "service_tier" not in captured


def test_chat_completions_payload_carries_service_tier(monkeypatch):
    from openai4s import llm

    captured: dict = {}

    def post_json(url, payload, headers, timeout):
        captured.update(payload)
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {},
        }

    monkeypatch.setattr(llm.transport, "post_json", post_json)
    cfg = LLMConfig(
        provider="chatgpt",
        api_key="sk-test",
        base_url="https://api.openai.com/v1",
        model="gpt-5.1",
        service_tier="priority",
    )
    llm.chat([{"role": "user", "content": "hi"}], cfg)
    assert captured["service_tier"] == "priority"


def test_speed_and_effort_update_independently_on_the_session(api):
    runner, call = api
    profile = _profile(call, "GPT", "chatgpt", "gpt-5.1")
    frame = _session_pinned_to(runner, call, profile)

    speed = call("POST", f"/frames/{frame}/reasoning-effort", {"service_tier": "fast"})
    assert speed["code"] == 200, speed
    assert speed["body"]["service_tier"] == "fast"
    assert speed["body"]["speed"]["vendor_tier"]["fast"] == "priority"
    assert _effort(runner, frame) is None
    assert runner.store.get_frame(frame)["service_tier"] == "fast"

    # Setting the effort leaves the speed alone.
    level = call("POST", f"/frames/{frame}/reasoning-effort", {"level": "high"})
    assert level["body"]["reasoning_effort"] == "high"
    assert level["body"]["service_tier"] == "fast"
    assert runner.store.get_frame(frame)["service_tier"] == "fast"

    # Clearing the speed leaves the effort alone.
    cleared = call("POST", f"/frames/{frame}/reasoning-effort", {"service_tier": None})
    assert cleared["body"]["service_tier"] is None
    assert _effort(runner, frame) == "high"

    shown = call("GET", f"/frames/{frame}")
    assert shown["body"]["service_tier"] is None
    assert shown["body"]["reasoning_effort"] == "high"


def test_plan_catalog_profile_pinning_syncs_per_model_effort_through_ultra(api, monkeypatch):
    import json
    from types import SimpleNamespace

    from openai4s.llm import chatgpt_plan as plan_mod
    from openscidesk import chatgpt_plan_auth as auth_mod

    runner, call = api
    catalog = [
        {
            "slug": "gpt-6.2-sol",
            "display_name": "GPT-6.2 Sol",
            "default_reasoning_level": "low",
            "supported_reasoning_levels": [
                {"effort": "low", "description": "Fast"},
                {"effort": "medium", "description": "Balanced"},
                {"effort": "high", "description": "Deep"},
                {"effort": "xhigh", "description": "XHigh"},
                {"effort": "max", "description": "Max"},
                {"effort": "ultra", "description": "Ultra"},
            ],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed"}],
        },
        {
            "slug": "gpt-6-luna",
            "display_name": "GPT-6 Luna",
            "default_reasoning_level": "medium",
            "supported_reasoning_levels": [
                {"effort": "low", "description": "Fast"},
                {"effort": "medium", "description": "Balanced"},
                {"effort": "high", "description": "Deep"},
                {"effort": "xhigh", "description": "XHigh"},
                {"effort": "max", "description": "Max"},
            ],
            "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed"}],
        },
    ]
    catalog_reply = {
        "models": [
            {**item, "visibility": "list", "priority": idx + 1}
            for idx, item in enumerate(catalog)
        ]
    }
    monkeypatch.setattr(auth_mod, "plan_access_token", lambda *_a, **_k: "plan-tok")

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _):
            return json.dumps(catalog_reply).encode("utf-8")

    monkeypatch.setattr(
        plan_mod, "build_opener", lambda *_: SimpleNamespace(open=lambda *_a, **_k: Reply())
    )
    plan_mod.clear_plan_catalog()
    try:
        proj = call("POST", "/projects", {"title": "Plan effort project"})
        assert proj["code"] in (200, 201), proj
        created = call("POST", "/frames", {"project_id": proj["body"]["id"], "title": "Session"})
        assert created["code"] in (200, 201), created
        frame = created["body"]["id"]

        assert call("POST", f"/frames/{frame}/model-binding", {"model_id": "chatgpt_plan:gpt-6.2-sol"})["code"] == 200
        assert call("POST", f"/frames/{frame}/reasoning-effort", {"level": "ultra", "service_tier": "fast"})["code"] == 200
        assert _effort(runner, frame) == "ultra"
        assert runner.store.get_frame(frame)["service_tier"] == "fast"

        # Switching to gpt-6-luna (max only) clears unsupported `ultra` while preserving `fast`.
        assert call("POST", f"/frames/{frame}/model-binding", {"model_id": "chatgpt_plan:gpt-6-luna"})["code"] == 200
        assert _effort(runner, frame) is None
        assert runner.store.get_frame(frame)["service_tier"] == "fast"
        refused = call("POST", f"/frames/{frame}/reasoning-effort", {"level": "ultra"})
        assert refused["code"] == 409
        assert refused["body"]["code"] == "reasoning_effort_unsupported"
        assert call("POST", f"/frames/{frame}/reasoning-effort", {"level": "max"})["code"] == 200
        assert _effort(runner, frame) == "max"
    finally:
        plan_mod.clear_plan_catalog()


def test_invalid_or_unsupported_speed_is_refused(api):
    runner, call = api
    profile = _profile(call, "GPT", "chatgpt", "gpt-5.1")
    frame = _session_pinned_to(runner, call, profile)

    invalid = call("POST", f"/frames/{frame}/reasoning-effort", {"service_tier": "turbo"})
    assert invalid["code"] == 400, invalid
    assert invalid["body"]["code"] == "invalid_service_tier"
    assert runner.store.get_frame(frame)["service_tier"] is None

    claude = _profile(call, "C", "claude", "claude-sonnet-4-5", "sk-c")
    assert call("POST", f"/frames/{frame}/model-binding", {"model_id": claude})["code"] == 200
    unsupported = call(
        "POST", f"/frames/{frame}/reasoning-effort", {"service_tier": "fast"}
    )
    assert unsupported["code"] == 409, unsupported
    assert unsupported["body"]["code"] == "service_tier_unsupported"
    assert runner.store.get_frame(frame)["service_tier"] is None


def test_a_message_can_carry_an_explicit_speed_and_the_ticket_freezes_it(api):
    runner, call = api
    profile = _profile(call, "GPT", "chatgpt", "gpt-5.1")
    frame = _session_pinned_to(runner, call, profile)
    row = runner.store.get_frame(frame)

    seen: dict = {}

    def fake_run(*args, **kwargs):
        seen.update(kwargs)
        return {"status": "completed"}

    runner.run_message = fake_run  # type: ignore[assignment]
    job = runner.submit_message(
        frame, row["project_id"], "hello", service_tier="fast"
    )
    assert job.done.wait(5)
    assert job.service_tier == "fast"
    assert seen.get("service_tier") == "fast"
    assert runner.store.get_frame(frame)["service_tier"] == "fast"


@pytest.mark.parametrize("provider", ["chatgpt", "openai_responses"])
def test_gpt62_api_request_carries_effort_without_unsupported_sampling(monkeypatch, provider):
    from openai4s import llm
    captured = []
    def post_json(url, payload, headers, timeout):
        captured.append(payload)
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
    def post_sse(url, payload, headers, timeout, on_event):
        captured.append(payload)
        on_event({"type": "response.completed", "response": {"output": [], "usage": {}}})
    monkeypatch.setattr(llm.transport, "post_json", post_json)
    monkeypatch.setattr(llm.transport, "post_sse", post_sse)
    cfg = LLMConfig(provider=provider, model="gpt-6.2-sol", api_key="fixture-key", reasoning_effort="high")
    llm.chat([{"role": "user", "content": "hello"}], cfg)
    assert captured
    request = captured[-1]
    assert request.get("reasoning", {}).get("effort", request.get("reasoning_effort")) == "high"
    assert "temperature" not in request
