"""Regression tests for POST /frames/{id}/revert/undo with unknown checkpoints."""

from __future__ import annotations

import pytest

from openai4s.config import Config, LLMConfig
from openai4s.server import gateway as gateway_mod
from openai4s.server.errors import GatewayError


class _Hub:
    def emitter(self, root_frame_id):
        del root_frame_id
        return lambda _event: None

    def broadcast(self, root_frame_id, event):
        del root_frame_id, event

    def has_subscriber(self, root_frame_id):
        del root_frame_id
        return False

    def drop_frame(self, root_frame_id):
        del root_frame_id


def _setup(tmp_path):
    config = Config(
        data_dir=tmp_path,
        llm=LLMConfig(provider="deepseek", api_key="test-key"),
    )
    hub = _Hub()
    runner = gateway_mod.SessionRunner(config, hub, start_idle_sweeper=False)
    frame_id = runner.store.new_frame(
        kind="turn", project_id="project-undo", status="ready"
    )
    handler_class = gateway_mod.make_handler(config, hub, runner)
    handler = object.__new__(handler_class)
    return runner, handler, frame_id


def _call_undo(handler, frame_id: str, body: dict):
    replies = []
    handler._query = lambda: {}
    handler._body = lambda: body
    handler._json = lambda value, code=200: replies.append((code, value))
    handler._api("POST", f"/frames/{frame_id}/revert/undo")
    return replies


def test_revert_undo_unknown_checkpoint_returns_404(tmp_path):
    runner, handler, frame_id = _setup(tmp_path)
    try:
        with pytest.raises(GatewayError) as exc_info:
            _call_undo(
                handler,
                frame_id,
                {"revert_checkpoint_id": "chk_does_not_exist"},
            )
        assert exc_info.value.code == 404
        assert exc_info.value.error_code == "not_found"
        assert "checkpoint not found" in exc_info.value.message
    finally:
        runner.close()


def test_revert_undo_other_sessions_checkpoint_returns_404(tmp_path):
    runner, handler, frame_id = _setup(tmp_path)
    try:
        other_frame = runner.store.new_frame(
            kind="turn", project_id="project-undo", status="ready"
        )
        other_cp = runner.session_domain.create_checkpoint(
            other_frame, reason="other-session"
        )
        with pytest.raises(GatewayError) as exc_info:
            _call_undo(
                handler,
                frame_id,
                {"revert_checkpoint_id": other_cp["checkpoint_id"]},
            )
        assert exc_info.value.code == 404
        assert exc_info.value.error_code == "not_found"
    finally:
        runner.close()


@pytest.mark.parametrize("bad_id", [None, "", 123, ["chk_x"], {"id": "chk_x"}])
def test_revert_undo_missing_or_non_string_checkpoint_id_returns_400(tmp_path, bad_id):
    runner, handler, frame_id = _setup(tmp_path)
    try:
        with pytest.raises(GatewayError) as exc_info:
            _call_undo(handler, frame_id, {"revert_checkpoint_id": bad_id})
        assert exc_info.value.code == 400
    finally:
        runner.close()
