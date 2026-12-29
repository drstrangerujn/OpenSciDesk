"""A child whose folder cannot be prepared has failed; it is not still running."""

from __future__ import annotations

import time

import pytest

from openai4s.agent import delegation
from openai4s.config import Config, LLMConfig
from openai4s.store import Store


@pytest.fixture
def store(tmp_path):
    opened = Store(tmp_path / "openai4s.db")
    yield opened
    opened.close()


def _runner(tmp_path, store, events, **options):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cfg = Config(data_dir=tmp_path, llm=LLMConfig(api_key="k"))
    return delegation.DelegationRunner(
        cfg,
        parent_frame_id=store.new_frame(kind="session", name="s"),
        store=store,
        event_sink=events.append,
        workspace=workspace,
        **options,
    )


def _wait_until_settled(runner):
    (child,) = runner._children.values()
    deadline = time.monotonic() + 10
    while not child.future.done() and time.monotonic() < deadline:
        time.sleep(0.01)
    return child


def _full_disk(*args, **kwargs):
    raise OSError(28, "No space left on device")


def test_a_folder_that_cannot_be_prepared_fails_the_child(tmp_path, store, monkeypatch):
    monkeypatch.setattr(delegation, "prepare_child_scratch", _full_disk)
    events = []
    runner = _runner(tmp_path, store, events, private_scratch=True)
    runner({"request": "count the rows", "wait": False})
    child = _wait_until_settled(runner)
    assert child.snapshot()["status"] == "failed"
    assert "No space left" in child.snapshot()["error"]
    assert delegation._ACTIVE_DELEGATION.get() is None
    (result,) = runner.collect({})
    assert result["task_status"] == "failed"


def test_hooks_that_cannot_be_built_fail_the_child(tmp_path, store):
    events = []
    runner = _runner(tmp_path, store, events, cell_hooks_factory=_full_disk)
    result = runner({"request": "count the rows"})
    if isinstance(result, list):
        (result,) = result
    assert result["task_status"] == "failed"
    assert "No space left" in result["error"]
