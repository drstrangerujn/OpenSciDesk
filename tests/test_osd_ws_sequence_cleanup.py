"""Deleting sessions must free their event counters, and only theirs."""

from __future__ import annotations

from openai4s.server.gateway import WSHub


def test_a_deleted_session_leaves_no_counter_behind() -> None:
    hub = WSHub()
    for index in range(50):
        hub.broadcast(f"f-{index}", {"type": "text_chunk", "chunk": "a"})
    hub.broadcast("f-kept", {"type": "text_chunk", "chunk": "a"})
    for index in range(50):
        hub.drop_frame(f"f-{index}")

    assert set(hub._seq) == {"f-kept"}
    # The counter of a session that still exists goes on, never back.
    hub.broadcast("f-kept", {"type": "text_chunk", "chunk": "b"})
    assert hub._seq["f-kept"] == 2


def test_an_old_cursor_for_a_deleted_session_is_answered_with_a_gap() -> None:
    hub = WSHub()
    for _ in range(3):
        hub.broadcast("f-1", {"type": "text_chunk", "chunk": "a"})
    hub.drop_frame("f-1")

    assert hub._cursor_is_stale_locked("f-1", 3, hub.epoch) is True
    assert hub._cursor_is_stale_locked("f-1", 0, hub.epoch) is False
