"""Branch history stays readable and cheap when every message has a checkpoint."""

import pytest

from openai4s.storage.branch_projection import count_cursor, project_branch_records
from openai4s.store import Store


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "store.db")
    yield opened
    opened.close()


def _session(store, messages):
    """A session as the gateway writes it: a checkpoint after every message."""
    root = store.new_frame(name="long", project_id="default")
    for index in range(messages):
        _say(store, root, f"m{index}")
    return root


def _say(store, root, content):
    message = store.add_message(
        root_frame_id=root, branch_id=root, role="user", content=content, frame_id=root
    )
    return store.create_session_checkpoint(
        root_frame_id=root,
        branch_id=root,
        reason="cursor_message",
        workspace_tree_id=None,
        message_cursor=store.message_count(root),
        recovery_recipe={"steps": ["x" * 200]},
        metadata={"cursor_checkpoint": True},
        source_kind="message",
        source_id=message["message_id"],
        internal=True,
    )


def _contents(messages):
    return [message["content"] for message in messages]


def test_history_longer_than_the_recursion_limit_is_readable(store):
    root = _session(store, 1200)

    messages = store.list_branch_messages(root, limit=None)

    assert _contents(messages) == [f"m{index}" for index in range(1200)]


def test_walk_does_not_decode_captured_state(store, monkeypatch):
    root = _session(store, 20)
    snapshots = type(store._session_snapshots)

    def refuse(cls, row):
        raise AssertionError("a history walk decoded a whole checkpoint")

    monkeypatch.setattr(snapshots, "_decode_checkpoint", classmethod(refuse))

    assert len(store.list_branch_messages(root, limit=None)) == 20


def test_revert_hides_the_abandoned_tail_and_keeps_later_rows(store):
    root = _session(store, 3)
    target = store.get_session_branch(root)["head_checkpoint_id"]
    undo = _say(store, root, "abandoned")
    store.create_session_checkpoint(
        root_frame_id=root,
        branch_id=root,
        reason="revert",
        workspace_tree_id=None,
        message_cursor=3,
        metadata={
            "reverted_to": target,
            "undo_checkpoint_id": undo["checkpoint_id"],
        },
    )
    _say(store, root, "after")

    shown = _contents(store.list_branch_messages(root, limit=None))

    assert shown == ["m0", "m1", "m2", "after"]


class _Graph:
    """A store that predates the link reader."""

    def __init__(self, checkpoints, head):
        self.checkpoints = checkpoints
        self.head = head

    def get_session_branch(self, branch_id):
        return {"root_frame_id": "R", "head_checkpoint_id": self.head}

    def get_session_checkpoint(self, checkpoint_id):
        return self.checkpoints.get(checkpoint_id)


def _project(graph, rows):
    return project_branch_records(
        graph,
        "R",
        "R",
        list_local=lambda selected: rows,
        record_position=lambda row: row["seq"],
        cursor_key="message_cursor",
        normalize_cursor=count_cursor,
    )


def _checkpoint(cursor, parent=None):
    return {
        "root_frame_id": "R",
        "branch_id": "R",
        "parent_checkpoint_id": parent,
        "message_cursor": cursor,
        "metadata": {},
    }


def test_positions_out_of_order_keep_their_stored_order():
    rows = [{"seq": 2}, {"seq": 0}, {"seq": 1}, {"seq": 3}]
    graph = _Graph({"a": _checkpoint(1), "b": _checkpoint(3, "a")}, "b")

    assert _project(graph, rows) == [{"seq": 0}, {"seq": 2}, {"seq": 1}, {"seq": 3}]


def test_damaged_chains_are_still_refused():
    loop = {"a": _checkpoint(1, "b"), "b": _checkpoint(2, "a")}
    with pytest.raises(ValueError, match="contains a cycle"):
        _project(_Graph(loop, "b"), [])

    with pytest.raises(ValueError, match="checkpoint parent is unavailable"):
        _project(_Graph({"b": _checkpoint(2, "gone")}, "b"), [])
