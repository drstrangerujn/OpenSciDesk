"""An unreachable citation service must not cancel the review of an answer."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openai4s.server.auto_repair import AutoRepairService
from openai4s.store import Store
from openscidesk.dual_slot.profiles import ModelProfile, ModelSlotConfig
from openscidesk.review import async_review, deterministic_gates, turn_loop
from openscidesk.review.async_review import (
    AsyncReviewCoordinator,
    partition_review_findings,
)
from openscidesk.review.bridge import run_osd_turn_review
from openscidesk.review.deterministic_gates import run_deterministic_gates
from openscidesk.review.fast_auditor import run_review_and_repair_loop

ANSWER = "The effect was replicated (doi:10.1000/first3) in later work (doi:10.1000/other3)."


def offline(kind, identifier):
    raise TimeoutError("timed out")


@pytest.fixture
def no_network(monkeypatch):
    monkeypatch.setattr(deterministic_gates, "_default_resolver", lambda: offline)


class Reviewer:
    def __init__(self, findings=()):
        self.calls = 0
        self.findings = list(findings)

    def __call__(self, profile, messages, *, max_tokens):
        self.calls += 1
        verdict = "fail" if self.findings else "pass"
        return {
            "content": json.dumps({"verdict": verdict, "findings": self.findings}),
            "usage": {"output_tokens": 50},
        }


def in_turn(tmp_path, reviewer, answer=ANSWER):
    store = Store(tmp_path / "s.db")
    repairs = []

    def repair(*args):
        repairs.append(args)
        return {"ok": False, "stop_reason": "test"}

    result = turn_loop.run_converging_turn_review(
        cfg=SimpleNamespace(data_dir=None),
        store=store,
        root_frame_id="f1",
        turn_id="t1",
        user_request="Summarise the replication studies and cite them.",
        language="en",
        workspace=None,
        get_candidate=lambda: (answer, [], 0),
        run_repair_round=repair,
        emit=lambda event: None,
        cancel_check=lambda: False,
        author_tokens_fn=lambda: 8000,
        reviewer_fn=reviewer,
    )
    return result, repairs


def test_in_turn_review_runs_and_no_repair_is_asked_for(tmp_path, no_network):
    reviewer = Reviewer()
    result, repairs = in_turn(tmp_path, reviewer)
    assert reviewer.calls == 1
    assert repairs == []
    assert result["actionable"] == []
    assert [f["category"] for f in result["needs_user_input"]] == ["citation_unverified"] * 2
    # Unverified references are never presented as a clean pass.
    assert result["stop_reason"] == "needs_user_input"
    assert result["status"] == "completed_with_issues"


def test_background_review_runs_as_well(tmp_path, no_network):
    reviewer = Reviewer()
    coordinator = AsyncReviewCoordinator.__new__(AsyncReviewCoordinator)
    coordinator.store = Store(tmp_path / "s.db")
    coordinator.cfg = SimpleNamespace(data_dir=None)
    coordinator.reviewer_fn = None
    status, findings, _ = coordinator._run_l0_and_l2(
        user_request="Cite the studies.",
        candidate_answer=ANSWER,
        workspace=None,
        artifacts=[],
        tier=async_review.classify_review_tier("q", ANSWER, force_tier="T1"),
        author_tokens=8000,
        reviewer_fn=reviewer,
    )
    assert reviewer.calls == 1
    assert status == "completed_with_issues"
    assert {f["category"] for f in findings} == {"citation_unverified"}


def test_a_real_defect_is_still_repaired_before_the_review(tmp_path, monkeypatch):
    monkeypatch.setattr(
        deterministic_gates, "_default_resolver", lambda: lambda k, i: {"exists": False}
    )
    reviewer = Reviewer()
    result, repairs = in_turn(tmp_path, reviewer)
    assert reviewer.calls == 0
    assert len(repairs) == 1
    assert {f["category"] for f in result["actionable"]} == {"nonexistent_citation"}


def test_unverified_citation_goes_to_the_user_not_the_author_model():
    receipt = run_deterministic_gates(ANSWER, citation_resolver=offline)
    assert receipt["passed"] is False
    actionable, for_user = partition_review_findings(receipt["findings"])
    assert actionable == []
    assert len(for_user) == 2


def test_timeouts_are_not_waited_for_once_per_reference(monkeypatch):
    clock = [0.0]
    calls = []

    def hanging(kind, identifier):
        calls.append(identifier)
        clock[0] += 30.0
        raise TimeoutError

    monkeypatch.setattr(deterministic_gates.time, "monotonic", lambda: clock[0])
    text = "\n".join(f"doi:10.1000/ref{i}x" for i in range(60))
    receipt = run_deterministic_gates(text, citation_resolver=hanging)
    assert len(calls) == 2
    assert clock[0] == 60.0  # 1800 s when every reference waits.
    assert [c["status"] for c in receipt["citation_checks"]] == ["citation_unverified"] * 60


def test_slow_but_working_lookups_are_all_made(monkeypatch):
    clock = [0.0]

    def slow(kind, identifier):
        clock[0] += 30.0
        return {"exists": True, "is_retracted": False}

    monkeypatch.setattr(deterministic_gates.time, "monotonic", lambda: clock[0])
    text = "\n".join(f"doi:10.1000/ref{i}x" for i in range(20))
    assert run_deterministic_gates(text, citation_resolver=slow)["passed"] is True


def profile(name):
    return ModelProfile(id=name, provider="openai", base_url="http://x.invalid", model=name)


def on_request(path, reviewer, repair, resolver):
    prompt = "Summarise the replication studies and cite them."
    common = {
        "author_profile": profile("author"),
        "reviewer_profile": profile("reviewer"),
        "author_tokens": 8000,
        "reviewer_fn": reviewer,
        "repair_fn": repair,
        "citation_resolver": resolver,
    }
    if path == "loop":
        return run_review_and_repair_loop(prompt, ANSWER, **common)
    return run_osd_turn_review(
        {"user_request": prompt, "candidate_answer": ANSWER},
        slots=ModelSlotConfig(),
        persist=False,
        **common,
    )


@pytest.mark.parametrize("path", ["loop", "turn"])
def test_review_on_request_runs_and_repairs_only_what_can_be_repaired(path):
    repairs = []

    def repair(text, findings):
        repairs.append([f["category"] for f in findings])
        return ""

    clean = Reviewer()
    result = on_request(path, clean, repair, offline)
    assert (clean.calls, repairs) == (1, [])
    assert (result["status"], result["stop_reason"]) == (
        "completed_with_issues",
        "review_only",
    )
    assert {f["category"] for f in result["findings"]} == {"citation_unverified"}

    strict = Reviewer()
    result = on_request(path, strict, repair, lambda k, i: {"exists": False})
    assert strict.calls == 0
    assert repairs == [["nonexistent_citation"] * 2]


def test_core_repair_loop_leaves_unverified_references_alone():
    asked = []

    def repair(snapshot, material):
        asked.append([item["category"] for item in material])
        return {"changed": False}

    service = AutoRepairService(
        store=None,
        config=SimpleNamespace(roadmap_features=SimpleNamespace(stage5_auto_repair=True)),
        scientific_review=None,
        repair_fn=repair,
    )

    def run(*categories):
        findings = [{"severity": "high", "category": c, "fingerprint": c} for c in categories]
        return service.run(
            initial={"verdict": "issues", "findings": findings, "snapshot": {}},
            result_review_mode="auto_fix",
            agent_cfg=None,
            reviewer_cfg=None,
        )

    assert run("citation_unverified")["verdict"] == "issues"
    assert asked == []
    run("citation_unverified", "row_count_mismatch")
    assert asked == [["row_count_mismatch"]]
