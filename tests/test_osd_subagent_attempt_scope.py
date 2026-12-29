"""Sub-agents of one session never show up in, or change, another session."""

from __future__ import annotations

import pytest

from openai4s.store import Store

LEASE = {"owner_instance_id": "owner", "runner_instance_id": "runner"}


@pytest.fixture
def ledger(tmp_path):
    store = Store(tmp_path / "s.db")
    yield store._delegations
    store.close()


def _spawn(ledger, root):
    ledger.restore(root_frame_id=root, budget_limit=10, **LEASE)
    return ledger.reserve(
        root_frame_id=root,
        count=1,
        depth=1,
        parent_child_id=None,
        parent_action_group_id=f"group-{root}",
        native_call_id="call-1",
        request_sha256="0" * 64,
        payload={"task": root},
        **LEASE,
    )


def _finish(ledger, root, child_id, filename):
    ledger.persist_child(
        root_frame_id=root,
        child={
            "child_id": child_id,
            "status": "done",
            "created_at": 1.0,
            "result": {"output": "ok"},
            "artifact_refs": [{"artifact_id": "a", "filename": filename}],
        },
        **LEASE,
    )


def _state(ledger, root, child_id):
    request = ledger.request_for_child(root_frame_id=root, child_id=child_id)
    return request["latest_attempt"]["state"]


def _files(ledger, root):
    (child,) = ledger.project(root)["children"]
    return [ref["filename"] for ref in child["artifact_refs"]]


def test_a_finished_child_leaves_the_other_session_alone(ledger):
    first, second = _spawn(ledger, "A"), _spawn(ledger, "B")
    (child,) = first["child_ids"]
    assert second["child_ids"] == [child]  # the same name in both sessions

    _finish(ledger, "A", child, "from_a.csv")

    assert (_files(ledger, "A"), _files(ledger, "B")) == (["from_a.csv"], [])
    assert _state(ledger, "A", child) == "done"
    assert _state(ledger, "B", child) == "pending"
    (shown,) = ledger.project("B")["children"]
    assert shown["attempt_id"] == second["attempt_id"]

    _finish(ledger, "B", child, "from_b.csv")
    assert (_files(ledger, "A"), _files(ledger, "B")) == (
        ["from_a.csv"],
        ["from_b.csv"],
    )


def test_resuming_one_session_does_not_stop_the_other(ledger):
    (child,) = _spawn(ledger, "A")["child_ids"]
    _spawn(ledger, "B")
    ledger.restore(
        root_frame_id="A",
        owner_instance_id="owner",
        runner_instance_id="after-restart",
        budget_limit=10,
    )
    assert _state(ledger, "A", child) == "stopped"
    assert _state(ledger, "B", child) == "pending"
