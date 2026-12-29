"""An internal repair round that did not finish leaves no open instruction."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openai4s.server import gateway
from openscidesk.review import turn_loop

_PROMPT = "Repair these findings now."
_ASKED = {"role": "user", "content": "Compare the groups"}


def _repair(monkeypatch, tmp_path, outcome, reply):
    """Run one repair round whose model loop answers ``reply`` then ``outcome``."""

    state = SimpleNamespace(
        messages=[_ASKED, {"role": "assistant", "content": "p = 0.03"}],
        dispatcher=SimpleNamespace(last_output=None),
        last_engine_completion=None,
        last_model_prose="",
        resolved_completion=None,
        active_action_ledger=None,
        guardian_blocked_reason="",
        branch_id="b",
        cancel=threading.Event(),
    )

    def loop(st, _emit, _visible):
        # The engine hands back a list of its own.
        st.messages = [dict(message) for message in st.messages] + reply
        if isinstance(outcome, Exception):
            raise outcome
        if outcome == "cancelled":
            st.cancel.set()
        return outcome

    runner = SimpleNamespace(
        _loop=loop,
        active_workspace_for=lambda _root: tmp_path,
        cfg=None,
        store=None,
        converging_reviewer_fn=None,
    )
    monkeypatch.setattr(
        turn_loop,
        "run_converging_turn_review",
        lambda **ports: ports["run_repair_round"](1, 5, _PROMPT, []),
    )
    result = gateway.SessionRunner._run_converging_turn_review(
        runner,
        st=state,
        emit=lambda _e: None,
        turn_emit=lambda _e: None,
        root_frame_id="r",
        project_id="p",
        turn_id="t",
        action_ledger=None,
        user_text="Compare the groups",
        review_user_request="",
        assistant_visible=[],
        artifact_versions_before={},
        capture_observation_cursor=0,
        cell_count_before=0,
        step_count_before=0,
    )
    return result, state.messages


@pytest.mark.parametrize("outcome", [RuntimeError("503"), "max_turns", "cancelled"])
def test_a_round_that_stopped_leaves_no_instruction(
    monkeypatch, tmp_path, outcome
) -> None:
    result, messages = _repair(monkeypatch, tmp_path, outcome, [])
    assert not result["ok"]
    assert [m["content"] for m in messages] == ["Compare the groups", "p = 0.03"]

    partial = [{"role": "assistant", "content": "I started to"}]
    _, messages = _repair(monkeypatch, tmp_path, outcome, partial)
    assert _PROMPT not in [m["content"] for m in messages]
    assert messages[-1] == partial[0]
    # The two answers stay apart, as every provider requires.
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]


def test_a_finished_round_keeps_its_instruction(monkeypatch, tmp_path) -> None:
    done = [{"role": "assistant", "content": "p = 0.04"}]
    result, messages = _repair(monkeypatch, tmp_path, "submitted", done)
    assert result["ok"]
    assert messages[-2]["content"] == _PROMPT
