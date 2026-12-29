"""Waiting for a silent background job is not a stuck loop, and a look at a job
has to say whether it is still running."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openai4s.agent.progress_circuit import ProgressCircuit
from openai4s.tools.background import PeekBackgroundExecTool
from openai4s.tools.delegation import CollectChildrenTool
from openai4s.tools.registry import format_tool_result


def _job(**changes):
    return {
        "exec_id": "exec-1",
        "status": "running",
        "done": False,
        "stdout": "",
        "interrupted": False,
        "error": None,
        "started_at": 1,
        "ended_at": None,
        "persistent": False,
        **changes,
    }


def _polls_until_stopped(tool, answer, limit=40):
    circuit = ProgressCircuit()
    call = SimpleNamespace(
        name=tool.name, arguments={"exec_id": "exec-1"}, parse_error=None
    )
    result = {"content": format_tool_result(tool, answer), "is_error": False}
    for number in range(1, limit + 1):
        circuit.observe_native_batch([call], [result])
        if circuit.tripped:
            return number
    return None


@pytest.mark.parametrize("stdout", ["", "epoch 1 {loss: 0.3}\n"])
def test_a_quiet_running_job_can_be_polled_as_long_as_a_remote_one(stdout):
    assert _polls_until_stopped(PeekBackgroundExecTool(), _job(stdout=stdout)) == 15


def test_children_that_are_still_working_can_be_polled():
    children = [
        {"child_id": "child-1", "status": "done", "output": {"answer": 1}},
        {"child_id": "child-2", "status": "running"},
    ]
    assert _polls_until_stopped(CollectChildrenTool(), children) == 15


def test_looking_again_at_a_finished_job_still_stops_after_three():
    done = _job(status="done", done=True, stdout='{"status": "running"}\n')
    assert _polls_until_stopped(PeekBackgroundExecTool(), done) == 3


def test_a_finished_job_with_output_says_that_it_finished():
    text = format_tool_result(
        PeekBackgroundExecTool(), _job(status="done", done=True, stdout="AUC 0.81\n")
    )
    state, output = text.split("\n", 1)[1].split("\n[stdout]\n")
    assert json.loads(state)["status"] == "done"
    assert json.loads(state)["done"] is True
    assert output == "AUC 0.81\n"


def test_the_newest_lines_of_a_long_output_are_shown():
    tool = PeekBackgroundExecTool()
    lines = "".join(f"step {n}\n" for n in range(20_000))
    text = format_tool_result(tool, _job(stdout=lines))
    assert len(text) <= tool.output_limit
    assert text.endswith("step 19999\n")
    assert '"status": "running"' in text
