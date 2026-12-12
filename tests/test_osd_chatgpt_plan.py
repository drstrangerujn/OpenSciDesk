from types import SimpleNamespace

import pytest

from openai4s.config import LLMConfig, provider_env_api_key
from openai4s.llm.providers.responses import _chat_responses


def test_retired_provider_cannot_load_host_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI4S_LLM_API_KEY", "independent-key")
    folder = tmp_path / ".codex"
    folder.mkdir()
    (folder / "auth.json").write_text('{"tokens":{"access_token":"old-credential"}}')
    assert provider_env_api_key("codex_oauth") == ""
    cfg = LLMConfig(provider="codex_oauth", model="selected-model")
    assert cfg.provider == "chatgpt_plan"
    assert cfg.base_url == "https://api.openai.com/v1"
    assert cfg.api_key == ""


def test_responses_api_key_keeps_own_endpoint_and_token_cap():
    cfg = SimpleNamespace(
        provider="openai_responses", api_key="separate-key", timeout_s=3
    )

    def stream(url, payload, headers, timeout, consume):
        assert url == "https://gateway.example/v1/responses"
        assert headers["Authorization"] == "Bearer separate-key"
        assert payload["max_output_tokens"] == 123
        assert payload["tools"][0]["type"] == "function"
        consume({"type": "response.completed", "response": {"output": []}})

    _chat_responses(
        [{"role": "user", "content": "test"}],
        cfg,
        "https://gateway.example/v1",
        "key-model",
        123,
        0.2,
        None,
        post_sse=stream,
        tools=[
            {"name": "lookup", "description": "", "input_schema": {}, "strict": False}
        ],
    )


@pytest.fixture
def plan_service(monkeypatch):
    from openai4s.llm import chatgpt_plan as provider
    from openscidesk import chatgpt_plan_auth as auth

    seen = []
    session = {"token": "app-authorized-test-credential"}
    monkeypatch.setattr(auth, "plan_access_token", lambda _: session["token"])
    monkeypatch.setattr(
        auth,
        "plan_status",
        lambda _: {
            "status": "connected" if session["token"] else "authorization_required"
        },
    )

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _):
            return b'{"models":[{"slug":"test-plan-model","display_name":"Test Plan Model","visibility":"list"},{"slug":"hidden","display_name":"Hidden","visibility":"hidden"},{"slug":"test-plan-flash","display_name":"Test Flash","visibility":"list"}]}'

    def open_request(request, *, timeout):
        seen.append(
            (
                request.full_url,
                request.get_method(),
                request.get_header("Authorization"),
            )
        )
        return Reply()

    monkeypatch.setattr(
        provider, "build_opener", lambda *_: SimpleNamespace(open=open_request)
    )
    provider.clear_plan_catalog()
    yield session, seen
    provider.clear_plan_catalog()


def test_plan_stream_namespaces_tools_and_replays_full_history(tmp_path, plan_service):
    from openai4s.llm.client import chat

    cfg = LLMConfig(
        provider="chatgpt_plan", oauth_data_dir=tmp_path, model="test-plan-model"
    )
    stream_bodies = []
    function_call = {
        "type": "function_call",
        "namespace": "openscidesk",
        "name": "lookup",
        "call_id": "call_func",
        "arguments": '{"term":"alpha"}',
    }
    custom_call = {
        "type": "custom_tool_call",
        "namespace": "openscidesk",
        "name": "submit",
        "call_id": "call_custom",
        "input": "plain text",
    }

    def stream(url, payload, headers, timeout, consume):
        assert url == "https://api.openai.com/v1/responses"
        assert headers["Authorization"] == "Bearer app-authorized-test-credential"
        assert "ChatGPT-Account-Id" not in headers
        assert payload["model"] == "test-plan-model"
        assert payload["instructions"] == "Be brief"
        assert payload["store"] is False and payload["stream"] is True
        assert not payload.keys() & {
            "background",
            "conversation",
            "max_output_tokens",
            "max_tool_calls",
            "metadata",
            "moderation",
            "multi_agent",
            "prompt",
            "prompt_cache_retention",
            "safety_identifier",
            "temperature",
            "top_logprobs",
            "top_p",
            "truncation",
            "user",
            "previous_response_id",
        }
        (namespace,) = payload["tools"]
        assert namespace["type"] == "namespace" and namespace["name"] == "openscidesk"
        assert [tool["type"] for tool in namespace["tools"]] == ["function", "custom"]
        stream_bodies.append(payload)
        if len(stream_bodies) == 1:
            consume(
                {
                    "type": "response.completed",
                    "response": {"output": [function_call, custom_call]},
                }
            )
        else:
            assert payload["input"][1:] == [
                function_call,
                custom_call,
                {
                    "type": "function_call_output",
                    "call_id": "call_func",
                    "output": "found",
                },
                {
                    "type": "custom_tool_call_output",
                    "call_id": "call_custom",
                    "output": "saved",
                },
            ]
            consume({"type": "response.output_text.delta", "delta": "finished"})
            consume({"type": "response.completed", "response": {"output": []}})

    def no_json(*args, **kwargs):
        pytest.fail("plan request must stream")

    declarations = [
        {"name": "lookup", "type": "function", "parameters": {"type": "object"}},
        {"name": "submit", "type": "custom", "format": {"type": "text"}},
    ]
    messages = [
        {"role": "system", "content": "Be brief"},
        {"role": "user", "content": "start"},
    ]
    first = chat(
        messages,
        cfg,
        max_tokens=123,
        temperature=0.3,
        tools=declarations,
        post_json=no_json,
        post_sse=stream,
    )
    assert [call["arguments"] for call in first["tool_calls"]] == [
        {"term": "alpha"},
        {"input": "plain text"},
    ]
    messages.extend(
        [
            first["assistant_message"],
            {"role": "tool", "tool_call_id": "call_func", "content": "found"},
            {"role": "tool", "tool_call_id": "call_custom", "content": "saved"},
        ]
    )
    second = chat(
        messages,
        cfg,
        max_tokens=123,
        temperature=0.3,
        tools=declarations,
        post_json=no_json,
        post_sse=stream,
    )
    assert second["content"] == "finished"
    assert plan_service[1] == [
        (
            "https://api.openai.com/v1/models",
            "GET",
            "Bearer app-authorized-test-credential",
        )
    ]


@pytest.mark.parametrize(
    "model,team,has_token,state",
    [
        ("test-plan-model", False, False, "login_required"),
        ("hidden", False, True, "model_unavailable"),
        ("test-plan-model", True, True, "team_disabled"),
    ],
)
def test_plan_refuses_without_making_an_inference_request(
    tmp_path,
    plan_service,
    model,
    team,
    has_token,
    state,
):
    from openai4s.llm.chatgpt_plan import PlanAccessError

    session, requests = plan_service
    if not has_token:
        session["token"] = ""
    cfg = LLMConfig(
        provider="chatgpt_plan",
        oauth_data_dir=tmp_path,
        api_key="independent-key",
        model=model,
        plan_team_mode=team,
    )

    def blocked(*args):
        pytest.fail("unavailable plan must never send inference")

    with pytest.raises(PlanAccessError) as exc:
        _chat_responses(
            [{"role": "user", "content": "test"}],
            cfg,
            cfg.base_url,
            model,
            123,
            0.2,
            None,
            post_sse=blocked,
        )
    assert exc.value.state == state
    if team or not has_token:
        assert not requests


def test_legacy_bindings_keep_ids_and_use_catalog_for_author_reviewer_and_aside(
    tmp_path,
    monkeypatch,
    plan_service,
):
    from openai4s.config import Config
    from openai4s.llm.resolve import resolve_llm_config
    from openai4s.server.reviews import resolve_osd_review
    from openai4s.store import Store
    from openscidesk.aside.routes import _profile_completion
    from openscidesk.dual_slot.profiles import ModelSlotConfig
    from openscidesk.dual_slot.routes import load_profiles
    from openscidesk.dual_slot import profiles as profile_module

    cfg = Config(data_dir=tmp_path)
    store = Store(cfg.db_path)
    session, _ = plan_service
    app_token = session["token"]
    session["token"] = ""
    store.set_setting("llm_provider", "codex_oauth")
    store.set_setting("llm_base_url", "https://chatgpt.com/backend-api/codex")
    store.set_setting("llm_model", "test-plan-model")
    author_id, reviewer_id = (
        "codex_oauth:test-plan-model",
        "codex_oauth:test-plan-flash",
    )
    ModelSlotConfig(author_profile_id=author_id, reviewer_profile_id=reviewer_id).save(
        store
    )
    profiles = load_profiles(store, cfg)
    assert (
        profiles[author_id].public()["availability_reason"]
        == "reauthorization_required"
    )
    assert not profiles[reviewer_id].available
    live = resolve_llm_config(cfg.llm, store)
    assert (live.provider, live.base_url, live.api_key) == (
        "chatgpt_plan",
        "https://api.openai.com/v1",
        "",
    )
    assert resolve_osd_review(store, live, config=cfg, mode="auto_fix").config is None

    session["token"] = app_token
    profiles = load_profiles(store, cfg)
    assert profiles[author_id].public()["display_name"] == "Test Plan Model"
    assert profiles[reviewer_id].available
    review = resolve_osd_review(store, live, config=cfg, mode="auto_fix")
    assert review.config.model == "test-plan-flash"
    assert review.config.provider == "chatgpt_plan"
    assert review.config.oauth_data_dir == tmp_path
    assert review.config.api_key == ""

    def complete(messages, runtime, **kwargs):
        assert runtime.model == "test-plan-flash"
        assert runtime.oauth_data_dir == tmp_path
        assert runtime.provider == "chatgpt_plan"
        return {"content": "Aside"}

    monkeypatch.setattr(profile_module, "chat", complete)
    aside = _profile_completion(cfg, store)
    assert aside([{"role": "user", "content": "test"}], tools=[])["content"] == "Aside"


def test_plan_catalog_status_and_disconnect_leave_legacy_binding_pinned(
    tmp_path,
    monkeypatch,
    plan_service,
):
    from openai4s.config import Config
    from openai4s.llm import provider_specs
    from openai4s.server.errors import GatewayError
    from openai4s.server.gateway import SessionRunner
    from openai4s.server.model_profiles import ModelProfileService
    from openai4s.store import Store
    from openscidesk import chatgpt_plan_auth
    from openscidesk.dual_slot.routes import handle

    cfg = Config(data_dir=tmp_path)
    store = Store(cfg.db_path)
    service = ModelProfileService(store, cfg, providers=provider_specs)
    legacy = {
        "id": "legacy-plan",
        "name": "Saved plan",
        "provider": "codex_oauth",
        "model": "test-plan-model",
        "base_url": "https://chatgpt.com/backend-api/codex",
    }
    service._seal_revision(legacy, now_ms=1000)
    store.mutate_model_profiles(lambda profiles: profiles.append(legacy))
    observed = []
    handler = SimpleNamespace(
        _body=lambda: {}, _json=lambda body, code: observed.append((code, body))
    )
    handler._team_identity = SimpleNamespace(is_admin=False)
    with pytest.raises(GatewayError) as denied:
        handle(handler, "GET", "/chatgpt-plan", {}, cfg, store, None)
    assert denied.value.code == 403

    handler._team_identity = SimpleNamespace(is_admin=True)
    assert handle(handler, "GET", "/chatgpt-plan", {}, cfg, store, None)
    assert observed.pop() == (
        200,
        {
            "ok": True,
            "state": "ready",
            "available": True,
            "account_id": None,
            "models": [
                {"slug": "test-plan-model", "display_name": "Test Plan Model"},
                {"slug": "test-plan-flash", "display_name": "Test Flash"},
            ],
        },
    )
    service.activate(legacy["id"])
    assert store.get_setting("llm_provider") == "chatgpt_plan"
    assert store.get_setting("llm_base_url") == "https://api.openai.com/v1"

    runner = object.__new__(SessionRunner)
    runner.store, runner.cfg = store, cfg
    pinned = SimpleNamespace(
        root_frame_id="legacy-session",
        frozen_model_binding=(legacy["id"], legacy["revision"]),
        model="unrelated-api-model",
    )
    runtime = runner._llm_cfg(pinned)
    assert runtime.model == legacy["model"]
    assert runtime.provider == "chatgpt_plan"
    assert runtime.oauth_data_dir == tmp_path
    assert not runtime.api_key

    def disconnect(_):
        plan_service[0]["token"] = ""
        return {"revocation_confirmed": False}

    monkeypatch.setattr(chatgpt_plan_auth, "disconnect_plan", disconnect)
    assert handle(handler, "POST", "/chatgpt-plan/disconnect", {}, cfg, store, None)
    assert observed.pop()[1]["revocation_confirmed"] is False
    assert store.get_setting("active_model_profile") == legacy["id"]
    with pytest.raises(GatewayError) as needs_login:
        runner._llm_cfg(pinned)
    assert needs_login.value.error_code == "chatgpt_plan_reauthorization_required"
    assert service.readiness(legacy)["state"] == "reauthorization_required"
    assert service.models_payload(legacy["id"])["default_plan_unavailable"] is True
    for action in ("/codex-auth/login", "/codex-auth/use-host", "/codex-auth/logout"):
        assert not handle(handler, "POST", action, {}, cfg, store, None)


def test_models_and_profiles_expose_full_ordered_plan_catalog_without_duplicates(
    tmp_path,
    monkeypatch,
):
    import json

    from openai4s.config import Config
    from openai4s.llm import chatgpt_plan as provider, provider_specs
    from openai4s.server.model_profiles import ModelProfileService
    from openai4s.store import Store
    from openscidesk import chatgpt_plan_auth as auth

    catalog_reply = {
        "models": [
            {
                "slug": "gpt-6-luna",
                "display_name": "GPT-6 Luna",
                "visibility": "list",
                "priority": 8,
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "Quick"},
                    {"effort": "medium", "description": "Balanced"},
                    {"effort": "max", "description": "Maximum"},
                ],
                "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed"}],
            },
            {
                "slug": "hidden-model",
                "display_name": "Hidden",
                "visibility": "hide",
                "priority": 2,
            },
            {
                "slug": "gpt-6.2-sol",
                "display_name": "GPT-6.2 Sol",
                "visibility": "list",
                "priority": 1,
                "default_reasoning_level": "low",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "Quick"},
                    {"effort": "medium", "description": "Balanced"},
                    {"effort": "high", "description": "Deep"},
                    {"effort": "xhigh", "description": "Extra high"},
                    {"effort": "max", "description": "Maximum"},
                    {"effort": "ultra", "description": "Deepest"},
                ],
                "service_tiers": [{"id": "priority", "name": "Fast", "description": "2x speed"}],
            },
        ]
    }
    monkeypatch.setattr(auth, "plan_access_token", lambda *_a, **_k: "plan-tok")

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, _):
            return json.dumps(catalog_reply).encode("utf-8")

    monkeypatch.setattr(
        provider, "build_opener", lambda *_: SimpleNamespace(open=lambda *_a, **_k: Reply())
    )
    provider.clear_plan_catalog()
    try:
        cfg = Config(data_dir=tmp_path)
        store = Store(cfg.db_path)
        store.set_setting("llm_provider", "chatgpt_plan")
        store.set_setting("llm_model", "gpt-6.2-sol")
        store.set_setting("llm_base_url", "https://api.openai.com/v1")
        service = ModelProfileService(store, cfg, providers=provider_specs)
        # Seed a legacy DB row for the same slug plus one custom OpenAI-compat row.
        store.mutate_model_profiles(
            lambda rows: rows.extend([
                {
                    "id": "mp-legacy-sol",
                    "name": "ChatGPT 订阅 · gpt-6.2-sol",
                    "provider": "chatgpt_plan",
                    "model": "gpt-6.2-sol",
                    "base_url": "https://api.openai.com/v1",
                    "revision": 1,
                },
                {
                    "id": "mp-cc",
                    "name": "Relay Provider · glm",
                    "provider": "chatgpt",
                    "model": "glm",
                    "base_url": "https://api.example.test/provider/v1",
                    "api_key": "k",
                    "revision": 1,
                },
            ])
        )
        store.set_setting("active_model_profile", "mp-legacy-sol")

        models_body = service.models_payload("gpt-6.2-sol")
        entries = models_body["models"]["default"]
        ids = [item["id"] for item in entries]
        assert ids == ["chatgpt_plan:gpt-6.2-sol", "chatgpt_plan:gpt-6-luna", "mp-cc"]
        assert "live" not in ids
        assert "mp-legacy-sol" not in ids
        assert models_body["default_model_id"] == "chatgpt_plan:gpt-6.2-sol"
        sol_entry, luna_entry = entries[0], entries[1]
        assert sol_entry["effort"]["levels"] == ["low", "medium", "high", "xhigh", "max", "ultra"]
        assert sol_entry["effort"]["default"] == "low"
        assert sol_entry["effort"]["descriptions"]["ultra"] == "Deepest"
        assert sol_entry["speed"]["tier_name"] == "Fast"
        assert luna_entry["effort"]["levels"] == ["low", "medium", "max"]

        profiles_body, err = service.profiles_payload()
        assert err is None
        profile_ids = [row["id"] for row in profiles_body["profiles"]]
        assert profile_ids == ["chatgpt_plan:gpt-6.2-sol", "chatgpt_plan:gpt-6-luna", "mp-cc"]
        assert profiles_body["profiles"][0]["managed_by_plan"] is True
        assert profiles_body["active_id"] == "chatgpt_plan:gpt-6.2-sol"

        service.activate("chatgpt_plan:gpt-6-luna")
        assert store.get_setting("llm_model") == "gpt-6-luna"
        assert store.get_setting("active_model_profile") == "chatgpt_plan:gpt-6-luna"
    finally:
        provider.clear_plan_catalog()


def test_plan_rejects_nonofficial_endpoint_before_catalog_or_inference(
    tmp_path,
    plan_service,
):
    from openai4s.llm.models import LLMError

    cfg = LLMConfig(
        provider="chatgpt_plan",
        oauth_data_dir=tmp_path,
        base_url="https://untrusted.example/v1",
        model="test-plan-model",
    )

    def refused(*args):
        pytest.fail("alternate endpoint must not receive the plan credential")

    with pytest.raises(LLMError, match="official Responses endpoint"):
        _chat_responses(
            [],
            cfg,
            cfg.base_url,
            cfg.model,
            10,
            0,
            None,
            post_sse=refused,
        )
    assert not plan_service[1]


def test_plan_catalog_failure_and_interrupted_stream_are_refusals(
    tmp_path, plan_service, monkeypatch
):
    from urllib.error import URLError

    from openai4s.llm import chatgpt_plan
    from openai4s.llm.models import LLMError

    cfg = LLMConfig(
        provider="chatgpt_plan", oauth_data_dir=tmp_path, model="test-plan-model"
    )

    def stream(url, payload, headers, timeout, consume):
        consume({"type": "response.output_text.delta", "delta": "partial"})

    with pytest.raises(LLMError, match="before response.completed"):
        _chat_responses([], cfg, cfg.base_url, cfg.model, 10, 0, None, post_sse=stream)

    def unavailable(_):
        raise URLError("test upstream failure")

    chatgpt_plan.clear_plan_catalog()
    monkeypatch.setattr(chatgpt_plan, "_fetch_catalog", unavailable)
    with pytest.raises(chatgpt_plan.PlanAccessError) as exc:
        _chat_responses([], cfg, cfg.base_url, cfg.model, 10, 0, None, post_sse=stream)
    assert exc.value.state == "catalog_unavailable"


def test_fast_model_detection_plan_only_quota_and_reviewer_low_effort(tmp_path, monkeypatch):
    import json

    monkeypatch.delenv("OPENAI4S_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI4S_DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI4S_LLM_PROVIDER", "chatgpt")

    from openai4s.config import Config
    from openai4s.llm import chatgpt_plan as plan_mod, provider_specs
    from openai4s.server.model_profiles import ModelProfileService
    from openai4s.store import Store
    from openscidesk import chatgpt_plan_auth as auth_mod
    from openscidesk.dual_slot.profiles import (
        ModelSlotConfig,
        _is_fast_model,
        effective_max_repair_rounds,
        is_chatgpt_plan_only,
        resolve_reviewer_selection,
    )
    from openscidesk.dual_slot.routes import handle, load_profiles

    for fast_name in ("gpt-6-luna", "gpt-5-mini", "gpt-5-nano", "gpt-spark"):
        assert _is_fast_model(fast_name) is True
    assert _is_fast_model("gpt-6.2-sol") is False

    catalog_reply = {
        "models": [
            {
                "slug": "gpt-6.2-sol",
                "display_name": "GPT-6.2 Sol",
                "visibility": "list",
                "priority": 1,
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "Fast"},
                    {"effort": "medium", "description": "Balanced"},
                    {"effort": "high", "description": "Deep"},
                ],
            },
            {
                "slug": "gpt-6-luna",
                "display_name": "GPT-6 Luna",
                "visibility": "list",
                "priority": 2,
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low", "description": "Fast"},
                    {"effort": "medium", "description": "Balanced"},
                ],
            },
            {
                "slug": "gpt-fixed-mini",
                "display_name": "GPT Fixed Mini",
                "visibility": "list",
                "priority": 3,
                "supported_reasoning_levels": [],
            },
        ]
    }
    monkeypatch.setattr(auth_mod, "plan_access_token", lambda *_a, **_k: "plan-tok")
    monkeypatch.setattr(
        auth_mod,
        "plan_status",
        lambda *_a, **_k: {"status": "connected", "available": True, "account_id": "account-1"},
    )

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
        cfg = Config(data_dir=tmp_path)
        store = Store(cfg.db_path)
        ModelProfileService(store, cfg, providers=provider_specs)
        profiles = load_profiles(store, cfg)
        assert is_chatgpt_plan_only(profiles) is True
        slots = ModelSlotConfig.load(store, cfg.data_dir)
        assert effective_max_repair_rounds(slots, profiles, explicit_slots=False) == 2
        assert effective_max_repair_rounds(slots, profiles, explicit_slots=True) == 5

        author = profiles["chatgpt_plan:gpt-6.2-sol"]
        resolved = resolve_reviewer_selection(slots, profiles, author_profile=author)
        assert resolved["selection"] == "automatic"
        assert resolved["profile"].model == "gpt-6-luna"

        sent_payloads = []

        def capture_sse(url, payload, headers, timeout, consume):
            sent_payloads.append(payload)
            consume({"type": "response.output_text.delta", "delta": "ok"})
            consume({"type": "response.completed", "response": {"output": []}})

        reviewer_cfg = LLMConfig(
            provider="chatgpt_plan",
            oauth_data_dir=tmp_path,
            model="gpt-6-luna",
            review_profile_id="chatgpt_plan:gpt-6-luna",
        )
        _chat_responses(
            [{"role": "user", "content": "audit"}],
            reviewer_cfg,
            reviewer_cfg.base_url,
            reviewer_cfg.model,
            256,
            0,
            None,
            post_sse=capture_sse,
        )
        assert sent_payloads[-1]["reasoning"] == {"effort": "low"}

        # Models without supported_reasoning_levels omit reasoning.effort cleanly.
        fixed_cfg = LLMConfig(
            provider="chatgpt_plan",
            oauth_data_dir=tmp_path,
            model="gpt-fixed-mini",
            review_profile_id="chatgpt_plan:gpt-fixed-mini",
        )
        _chat_responses(
            [{"role": "user", "content": "audit"}],
            fixed_cfg,
            fixed_cfg.base_url,
            fixed_cfg.model,
            256,
            0,
            None,
            post_sse=capture_sse,
        )
        assert "reasoning" not in sent_payloads[-1]

        # Test web-login routes + auto-activation of top plan model.
        monkeypatch.setattr(
            auth_mod,
            "start_web_login",
            lambda *_a, **_k: {
                "attempt_id": "att-xyz",
                "mode": "loopback",
                "state": "pending",
                "start_url": "http://127.0.0.1:41234/start/tok",
                "authorization_url": "https://auth.openai.com/api/accounts/authorize?x=1",
                "redirect_uri": "http://127.0.0.1:41234/auth/callback",
                "expires_in": 300,
            },
        )
        monkeypatch.setattr(
            auth_mod,
            "complete_web_login",
            lambda *_a, **_k: {"available": True, "status": "connected"},
        )
        observed = []
        handler = SimpleNamespace(
            _body=lambda: {"mode": "loopback"},
            _json=lambda body, code: observed.append((code, body)),
            _team_identity=SimpleNamespace(is_admin=True),
        )
        assert handle(handler, "POST", "/chatgpt-plan/login/start", {}, cfg, store, None)
        assert observed.pop()[1]["attempt_id"] == "att-xyz"

        handler._body = lambda: {
            "attempt_id": "att-xyz",
            "callback_url": "http://127.0.0.1:41234/auth/callback?code=c&state=s",
        }
        assert handle(handler, "POST", "/chatgpt-plan/login/complete", {}, cfg, store, None)
        code, body = observed.pop()
        assert code == 200
        assert body["activated_profile_id"] == "chatgpt_plan:gpt-6.2-sol"
        assert store.get_setting("active_model_profile") == "chatgpt_plan:gpt-6.2-sol"

        assert handle(handler, "GET", "/slots", {}, cfg, store, None)
        _, slots_body = observed.pop()
        assert slots_body["plan_only"] is True
        assert slots_body["effective_max_repair_rounds"] == 2
        assert slots_body["effective_reviewer_profile_id"] == "chatgpt_plan:gpt-6-luna"
    finally:
        plan_mod.clear_plan_catalog()
