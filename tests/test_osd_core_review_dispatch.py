"""Exercise the actual reviewer call and the outer repair admission."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from openai4s.agent.loop import review_cli_result
from openai4s.config import Config, LLMConfig, RoadmapFeatureFlags
from openai4s.server.auto_repair import AutoRepairService
from openai4s.server.completion_gate import CompletionGateService
from openai4s.server.evidence_snapshot import freeze_evidence_snapshot
from openai4s.server.scientific_review import ScientificReviewService
from openai4s.store import Store
from openscidesk.dual_slot.profiles import ModelSlotConfig

AUTHOR_URL = "https://author.example/v1"
OTHER_URL = "https://reviewer.example/v1"
AUTHOR_KEY = "test-author-credential"
REVIEWER_KEY = "test-reviewer-credential"
PROMPT = "Check whether the reported value supports the conclusion."
ANSWER = "The estimated value is 42, with substantial uncertainty."


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr("openscidesk.chatgpt_plan_auth.plan_access_token", lambda _: None)
    monkeypatch.setattr("openscidesk.chatgpt_plan_auth.plan_status", lambda _: {"status": "authorization_required"})
    cfg = Config(
        data_dir=tmp_path,
        llm=LLMConfig(
            provider="chatgpt", base_url=AUTHOR_URL, model="author", api_key=AUTHOR_KEY
        ),
        roadmap_features=RoadmapFeatureFlags(
            stage4_review_completion_gate=True, stage5_auto_repair=True
        ),
    )
    store = Store(tmp_path / "test.db")
    try:
        yield cfg, store
    finally:
        store.close()


def _add_profile(store, profile_id, base_url, model, key):
    store.set_model_profiles(
        [
            *store.list_model_profiles(),
            {
                "id": profile_id,
                "revision": 7,
                "provider": "chatgpt",
                "base_url": base_url,
                "model": model,
                "api_key": key,
            },
        ]
    )


def _review_call(calls):
    def chat(messages, cfg, *, max_tokens, **kwargs):
        calls.append((cfg, messages, max_tokens))
        return {
            "content": json.dumps({"verdict": "pass", "findings": []}),
            "usage": {"output_tokens": 10},
        }

    return chat


@pytest.mark.parametrize("binding", ["", "other", "actual", "missing"])
def test_scientific_review_dispatches_once_against_actual_author(runtime, binding):
    cfg, store = runtime
    _add_profile(store, "actual", AUTHOR_URL, "author", AUTHOR_KEY)
    _add_profile(store, "other", OTHER_URL, "reviewer-flash", REVIEWER_KEY)
    ModelSlotConfig(
        author_profile_id="other",
        reviewer_profile_id=binding,
        short_turn_min_tokens=512,
    ).save(store)
    calls = []
    service = ScientificReviewService(
        store=store, config=cfg, chat_call=_review_call(calls)
    )
    legacy = replace(cfg.llm, model="unrelated")
    result = service.evaluate(
        freeze_evidence_snapshot({"user_request": PROMPT, "candidate_answer": ANSWER}),
        result_review_mode="review_only",
        agent_cfg=cfg.llm,
        reviewer_cfg=legacy,
    )

    if binding == "missing":
        assert calls == []
        assert result["osd_review"]["reviewer_selection"] == "missing"
        return

    ((dispatch, messages, cap),) = calls
    expected = "actual" if binding == "actual" else "other"
    assert result["osd_review"]["effective_reviewer_profile_id"] == expected
    assert result["same_model_independent_session"] is (expected == "actual")
    assert dispatch.review_profile_id == expected
    assert dispatch.review_profile_revision == 7
    assert replace(dispatch, api_key="scoped-user-key").review_profile_revision == 7
    assert (dispatch.base_url, dispatch.api_key) == (
        (AUTHOR_URL, AUTHOR_KEY) if expected == "actual" else (OTHER_URL, REVIEWER_KEY)
    )
    assert len(messages) == 2 and 0 < cap <= 512


def test_cli_single_model_makes_separate_review_call(runtime):
    cfg, store = runtime
    ModelSlotConfig(short_turn_min_tokens=512).save(store)
    calls = []
    review = review_cli_result(
        PROMPT,
        {"final_message": ANSWER},
        cfg=cfg,
        store=store,
        root_frame_id=store.new_frame(kind="turn"),
        chat_call=_review_call(calls),
    )
    ((dispatch, messages, cap),) = calls
    assert (dispatch.model, dispatch.base_url, dispatch.api_key) == (
        cfg.llm.model,
        AUTHOR_URL,
        AUTHOR_KEY,
    )
    assert review["same_model_independent_session"] is True
    assert review["reviewer_selection"] == "automatic_same_identity"
    assert "same model" in review["user_truth"].lower()
    assert len(messages) == 2 and 0 < cap <= 512


@pytest.mark.parametrize(
    ("mode", "rounds"), [("review_only", 2), ("off", 2), ("auto_fix", 0)]
)
def test_outer_repair_respects_osd_policy(runtime, mode, rounds):
    cfg, store = runtime
    ModelSlotConfig(review_mode=mode, max_repair_rounds=rounds).save(store)
    initial = {
        "verdict": "issues",
        "findings": [{"severity": "high", "fingerprint": "mismatch"}],
        "snapshot": freeze_evidence_snapshot(
            {"user_request": PROMPT, "candidate_answer": ANSWER}
        ),
    }
    calls = []

    def repair(snapshot, findings):
        calls.append(snapshot)
        return {"changed": False}

    result = AutoRepairService(
        store=store, config=cfg, scientific_review=None, repair_fn=repair
    ).run(
        initial=initial,
        result_review_mode="auto_fix",
        agent_cfg=cfg.llm,
        reviewer_cfg=cfg.llm,
    )
    assert calls == []
    assert result == initial


def test_default_transport_uses_keyless_reviewer_without_author_key(
    runtime, monkeypatch
):
    cfg, store = runtime
    store.set_setting(
        "osd.model_profiles",
        json.dumps(
            [
                {
                    "id": "local",
                    "provider": "ollama_local",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "reviewer-local",
                }
            ]
        ),
    )
    ModelSlotConfig(reviewer_profile_id="local", short_turn_min_tokens=512).save(store)
    calls = []
    monkeypatch.setattr("openai4s.llm.chat", _review_call(calls))

    result = ScientificReviewService(store=store, config=cfg).evaluate(
        {"user_request": PROMPT, "candidate_answer": ANSWER},
        result_review_mode="review_only",
        agent_cfg=cfg.llm,
        reviewer_cfg=cfg.llm,
    )

    ((dispatch, messages, _),) = calls
    assert dispatch.base_url == "http://127.0.0.1:11434/v1"
    assert dispatch.api_key == ""
    assert AUTHOR_KEY not in json.dumps(messages)
    assert dispatch.review_profile_revision is None
    assert result["osd_review"]["effective_reviewer_profile_id"] == "local"


@pytest.mark.parametrize(
    ("mode", "rounds"), [("review_only", 2), ("off", 2), ("auto_fix", 0)]
)
def test_completion_gate_does_not_admit_disallowed_osd_repair(runtime, mode, rounds):
    cfg, store = runtime
    ModelSlotConfig(review_mode=mode, max_repair_rounds=rounds).save(store)
    root = store.new_frame(kind="turn")
    calls = []

    def repair(**kwargs):
        calls.append(kwargs)
        return kwargs["initial"]

    service = CompletionGateService(
        store=store,
        config=cfg,
        scientific_review=SimpleNamespace(
            shadow_after_turn=lambda **kwargs: {
                "verdict": "issues",
                "findings": [{"severity": "high"}],
            }
        ),
        auto_repair=SimpleNamespace(feature_enabled=True, run=repair),
    )
    result = service.gate_after_turn(
        root_frame_id=root,
        project_id="project-1",
        branch_id=root,
        turn_id="turn-1",
        execution_id="exec-1",
        user_request=PROMPT,
        candidate_answer=ANSWER,
        agent_cfg=cfg.llm,
        reviewer_cfg=cfg.llm,
        mode_override="auto_fix",
    )
    assert calls == []
    assert result["terminal"] == "completed_with_issues"


def test_web_shadow_carries_one_selected_profile_into_dispatch(runtime, monkeypatch):
    from openscidesk.dual_slot import profiles

    cfg, store = runtime
    _add_profile(store, "reviewer", OTHER_URL, "reviewer-flash", REVIEWER_KEY)
    slots = ModelSlotConfig(
        reviewer_profile_id="reviewer",
        short_turn_min_tokens=512,
    )
    slots.save(store)
    actual_resolver = profiles.resolve_reviewer_selection
    selections = []

    def resolve(*args, **kwargs):
        result = actual_resolver(*args, **kwargs)
        selections.append(result["profile_id"])
        replace(slots, reviewer_profile_id="missing").save(store)
        return result

    monkeypatch.setattr(profiles, "resolve_reviewer_selection", resolve)
    calls = []
    review = ScientificReviewService(
        store=store, config=cfg, chat_call=_review_call(calls),
        session_credential=lambda selected, frame: replace(selected, api_key="session-override")
    )
    store.create_project(name="p", project_id="project-1")
    root = store.new_frame(project_id="project-1")
    result = review.shadow_after_turn(
        root_frame_id=root,
        project_id="project-1",
        branch_id=root,
        turn_id="turn-1",
        execution_id="exec-1",
        user_request=PROMPT,
        candidate_answer=ANSWER,
        agent_cfg=cfg.llm,
        reviewer_cfg=cfg.llm,
        mode_override="auto_fix",
        gates_completion=True,
    )

    assert selections == ["reviewer"]
    ((dispatch, _, _),) = calls
    assert dispatch.review_profile_id == "reviewer"
    assert dispatch.review_profile_revision == 7
    assert dispatch.api_key == "session-override"
    assert result["reviewer"]["profile_id"] == "reviewer"
    assert result["reviewer"]["profile_revision"] == 7


def test_outer_repair_cannot_exceed_the_osd_round_limit(runtime):
    cfg, store = runtime
    ModelSlotConfig(max_repair_rounds=1).save(store)
    initial = {
        "verdict": "issues",
        "findings": [{"severity": "high", "fingerprint": "first"}],
        "snapshot": freeze_evidence_snapshot(
            {"user_request": PROMPT, "candidate_answer": ANSWER}
        ),
    }
    repairs = []

    def repair(snapshot, findings):
        repairs.append(snapshot["candidate_answer"])
        return {"changed": True, "candidate_answer": ANSWER + " Review note."}

    def evaluate(snapshot, **kwargs):
        return {
            "verdict": "issues",
            "findings": [{"severity": "high", "fingerprint": "remaining"}],
            "snapshot": snapshot,
        }

    result = AutoRepairService(
        store=store,
        config=cfg,
        scientific_review=SimpleNamespace(evaluate=evaluate),
        repair_fn=repair,
    ).run(
        initial=initial,
        result_review_mode="auto_fix",
        agent_cfg=cfg.llm,
        reviewer_cfg=cfg.llm,
    )

    assert repairs == [ANSWER]
    assert result["snapshot"]["candidate_answer"] == ANSWER + " Review note."


def test_automatic_selection_considers_configured_runtime_for_overridden_author(
    runtime,
):
    cfg, store = runtime
    ModelSlotConfig(short_turn_min_tokens=512).save(store)
    pinned = replace(
        cfg.llm, model="pinned-author", base_url=OTHER_URL, api_key=REVIEWER_KEY
    )
    calls = []
    result = ScientificReviewService(
        store=store, config=cfg, chat_call=_review_call(calls)
    ).evaluate(
        {"user_request": PROMPT, "candidate_answer": ANSWER},
        result_review_mode="review_only",
        agent_cfg=pinned,
        reviewer_cfg=pinned,
    )

    ((dispatch, _, _),) = calls
    assert (dispatch.model, dispatch.base_url, dispatch.api_key) == (
        cfg.llm.model,
        AUTHOR_URL,
        AUTHOR_KEY,
    )
    assert result["osd_review"]["reviewer_selection"] == "automatic"
    assert result["same_model_independent_session"] is False


def test_cli_off_records_policy_without_dispatch(runtime):
    cfg, store = runtime
    ModelSlotConfig(review_mode="off", short_turn_min_tokens=512).save(store)
    calls = []
    review = review_cli_result(
        PROMPT,
        {"final_message": ANSWER},
        cfg=cfg,
        store=store,
        root_frame_id=store.new_frame(kind="turn"),
        chat_call=_review_call(calls),
    )
    assert calls == []
    assert review["reviewer_selection"] == "off"
    assert review["same_model_independent_session"] is False
    assert review["terminal"] == "review_unavailable"


def test_fresh_product_uses_automatic_reviewer_before_first_slot_save(tmp_path, monkeypatch):
    from openai4s.server.reviews import osd_slots_configured
    from openscidesk.cli import _LAUNCH_DEFAULTS

    store = Store(tmp_path / "fresh.db")
    try:
        monkeypatch.delenv("OPENSCIDESK_REVIEW_SLOTS", raising=False)
        assert not osd_slots_configured(store)
        monkeypatch.setenv("OPENSCIDESK_REVIEW_SLOTS", _LAUNCH_DEFAULTS["OPENSCIDESK_REVIEW_SLOTS"])
        assert osd_slots_configured(store)
    finally:
        store.close()
