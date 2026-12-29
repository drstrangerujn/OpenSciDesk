"""The system clock may step back while a cell runs; the cell still finishes."""

from __future__ import annotations

import pytest

from openai4s.store import Store


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "openai4s.db")
    yield opened
    opened.close()


def _attempt(store):
    root = store.new_frame(kind="session", name="s")
    group = store.append_action_group(
        root_frame_id=root, branch_id=root, turn_id="t", kind="code"
    )
    attempt = store.allocate_execution_attempt(
        group_id=group["group_id"], producing_cell_id="c-1"
    )
    return attempt["attempt_id"], attempt["allocated_at"]


def test_a_cell_finishes_after_the_clock_stepped_back(store):
    attempt, allocated = _attempt(store)
    store._actions._clock_ms = lambda: allocated - 60_000
    store.mark_execution_attempt_started(attempt)
    store.mark_execution_attempt_response(attempt)
    store.mark_execution_attempt_capture(attempt)
    done = store.finish_execution_attempt(attempt, terminal_state="completed")
    assert done["terminal_state"] == "completed"
    assert done["finished_at"] >= done["capture_at"] >= done["started_at"] >= allocated


def test_the_clock_is_used_when_it_moves_forward(store):
    attempt, allocated = _attempt(store)
    store._actions._clock_ms = lambda: allocated + 5
    assert store.mark_execution_attempt_started(attempt)["started_at"] == allocated + 5


def test_a_time_given_by_the_caller_must_still_fit(store):
    attempt, allocated = _attempt(store)
    with pytest.raises(ValueError, match="cannot precede"):
        store.mark_execution_attempt_started(attempt, started_at=allocated - 1)
