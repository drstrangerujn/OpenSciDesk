"""Phase 2 contracts for structured cells and researcher profile context."""

from __future__ import annotations

import http.client
import json
import threading
from types import SimpleNamespace
from typing import get_args
from xml.etree import ElementTree

import pytest

from openai4s.agent.actions import (
    INCOMPLETE_CELL_NUDGE,
    Action,
    CodeCell,
    ExecuteCellAction,
    FinalizeAction,
    NativeToolBatch,
    NativeToolCall,
    route_action,
)
from openai4s.agent.events import ActionRouted, OutcomeProduced, ReplyReceived
from openai4s.agent.execute_cell import (
    execute_cell_schema,
    execute_cell_tool_spec,
    with_execute_cell,
)
from openai4s.agent.finalize import execution_evidence
from openai4s.agent.ledger import (
    RuntimeActionLedger,
    restore_action_history,
    restore_progress_circuit,
)
from openai4s.agent.models import ModelReply, RunState
from openai4s.agent.progress_circuit import ProgressCircuit
from openai4s.agent.runtime import LocalActionExecutor
from openai4s.config import Config
from openai4s.egress import EgressBoundaryUnavailable
from openai4s.server import gateway, local_auth
from openai4s.server.agent_run import WebActionExecutor, WebEventSink
from openai4s.store import Store
from openai4s.tools.osd_memory import (
    MemorySupersedeTool,
    MemoryWriteTool,
    execute_memory_host,
)
from openscidesk.migration.evidence_memory import EvidenceMemory
from openscidesk.prompt_synthesis import (
    build_session_context_addendum,
    build_turn_memory_context,
)


def _call(arguments, *, parse_error=None):
    return NativeToolCall(
        id="cell-call",
        wire_id="wire-cell-call",
        name="execute_cell",
        ordinal=0,
        raw_arguments=json.dumps(arguments),
        arguments=arguments,
        parse_error=parse_error,
    )


def _web_executor(dispatcher, **overrides):
    options = {
        "dispatcher": lambda: dispatcher,
        "apply_pending": lambda: pytest.fail("unexpected environment switch"),
        "execute_cell": lambda _cell: pytest.fail("unexpected cell execution"),
        "events": WebEventSink(lambda _event: None, "session", [], lambda _usage: None),
        "prose_nudge": "continue",
        "explore_nudge": "continue exploring",
    }
    return WebActionExecutor(**{**options, **overrides})


def _assert_tool_result(outcome, *, error):
    (message,) = outcome.history_messages
    assert message == {
        "role": "tool",
        "tool_call_id": "cell-call",
        "wire_id": "wire-cell-call",
        "name": "execute_cell",
        "content": message["content"],
        "is_error": error,
    }
    assert message["content"] in outcome.observation
    return message


def test_strict_execute_cell_spec_and_action_routing():
    assert set(get_args(Action)) == {
        CodeCell, NativeToolBatch, FinalizeAction, ExecuteCellAction
    }
    spec = execute_cell_tool_spec()
    assert spec.name == "execute_cell" and spec.strict is True
    assert spec.input_schema == execute_cell_schema() == {
        "type": "object",
        "properties": {
            "language": {"type": "string", "enum": ["python", "r"]},
            "code": {"type": "string", "minLength": 1},
        },
        "required": ["language", "code"],
        "additionalProperties": False,
    }
    assert with_execute_cell(iter(())) == (spec,)
    with pytest.raises(ValueError, match="engine-owned"):
        with_execute_cell(({"function": {"name": "execute_cell"}},))
    call = _call({"language": "python", "code": "print(42)"})
    assert route_action("```python\nprint(0)\n```", [call]) == ExecuteCellAction(call)
    assert isinstance(route_action("", [call, call]), NativeToolBatch)


@pytest.mark.parametrize(
    ("language", "code", "completion"),
    [
        ("python", "print(42)", None),
        ("r", "print(42)", None),
        ("python", "host.submit_output(42)", {"output": 42}),
    ],
)
def test_web_structured_cell_uses_normal_execution_path(language, code, completion):
    calls = []
    dispatcher = SimpleNamespace(last_output=None)

    def execute(cell):
        calls.append(("execute", cell))
        return {"result": {"stdout": "42\n"}, "executed": True}

    def revalidate():
        calls.append("revalidate")
        dispatcher.last_output = completion

    dispatcher.revalidate_pending_completion = revalidate
    executor = _web_executor(
        dispatcher,
        admit_cell=lambda cell: calls.append(("admit", cell)),
        apply_pending=lambda: calls.append("pending"),
        execute_cell=execute,
    )
    state = RunState([])
    action = ExecuteCellAction(_call({"language": language, "code": code}))
    outcome = executor.execute(action, ModelReply(content=""), state)
    cell = CodeCell(language, code)
    assert calls == [("admit", cell), "pending", ("execute", cell), "revalidate"]
    assert execution_evidence(state.metadata)["cells"] == 1
    assert "stdout:\n42" in _assert_tool_result(outcome, error=False)["content"]
    assert outcome.completion == completion


@pytest.mark.parametrize(
    ("arguments", "parse_error"),
    [
        (None, "invalid tool JSON"),
        (["python", "print(1)"], None),
        ({"language": "julia", "code": "1"}, None),
        ({"language": "python", "code": ""}, None),
        ({"language": "python", "code": 42}, None),
        ({"language": "python"}, None),
        ({"language": "python", "code": "1", "extra": True}, None),
    ],
)
def test_invalid_structured_cell_closes_call(arguments, parse_error):
    action = ExecuteCellAction(_call(arguments, parse_error=parse_error))
    outcome = _web_executor(SimpleNamespace()).execute(
        action, ModelReply(content=""), RunState([])
    )
    assert _assert_tool_result(outcome, error=True)["content"].startswith(
        "[Tool error] execute_cell:"
    )


@pytest.mark.parametrize(
    ("options", "reason", "message"),
    [
        ({"plan_mode": True}, "plan", "code execution is disabled in plan mode"),
        ({"cancelled": lambda: True}, "cancelled", "cancelled before execution"),
    ],
)
def test_web_structured_cell_refusal_closes_call(options, reason, message):
    action = ExecuteCellAction(_call({"language": "python", "code": "print(42)"}))
    outcome = _web_executor(SimpleNamespace(), **options).execute(
        action, ModelReply(content=""), RunState([])
    )
    assert outcome.stop_reason == reason
    assert message in _assert_tool_result(outcome, error=True)["content"]


def test_local_structured_cell_executes_and_respects_egress_admission():
    calls = []

    def execute(source, *, origin):
        calls.append((source, origin))
        return {"stdout": "42", "stderr": "example warning"}

    executor = LocalActionExecutor(
        SimpleNamespace(execute=execute),
        SimpleNamespace(last_output=None),
        lambda _source, _history: None,
        lambda _source: pytest.fail("unexpected R cell"),
        tool_catalog=SimpleNamespace(specs_for=lambda _messages: ()),
    )
    assert "execute_cell" in {tool.name for tool in executor.policy_tools([])}
    call = _call({"language": "python", "code": "print(42)"})
    action, reply = ExecuteCellAction(call), ModelReply(tool_calls=(call,))
    outcome = executor.execute(action, reply, RunState([]))
    message = _assert_tool_result(outcome, error=False)
    assert "stdout:\n42" in message["content"]
    assert "stderr:\nexample warning" in message["content"]

    def refuse(_cell):
        raise EgressBoundaryUnavailable({"reason": "sandbox not proven"})

    executor.admit_cell = refuse
    outcome = executor.execute(action, reply, RunState([]))
    assert outcome.stop_reason == "egress_boundary_unavailable"
    assert "sandbox not proven" in _assert_tool_result(outcome, error=True)["content"]
    assert calls == [("print(42)", "agent")]


def test_execution_ledger_reopens_with_balanced_tool_history_and_progress(tmp_path):
    path = tmp_path / "openai4s.db"
    store = Store(path)
    ledger = RuntimeActionLedger(store, "session", "turn")
    ledger.append_user("Run the cell")
    call = _call({"language": "python", "code": "print(missing)"})
    action, reply = ExecuteCellAction(call), ModelReply(tool_calls=(call,))
    executor = _web_executor(
        SimpleNamespace(last_output=None),
        apply_pending=lambda: None,
        execute_cell=lambda _cell: {"error": "NameError: missing"},
    )
    circuit = ProgressCircuit()
    for turn in range(3):
        ledger.emit(ReplyReceived(reply, turn))
        ledger.emit(ActionRouted(action, turn))
        circuit.observe_routed_action(action, reply)
        outcome = executor.execute(action, reply, RunState([]))
        circuit.observe_execution(action, outcome)
        ledger.emit(OutcomeProduced(outcome, turn))
    assert circuit.tripped
    assert circuit.empty_reply_streak == 0
    groups = store.list_action_groups("session")
    assert [group["kind"] for group in groups] == ["user", *["native_tools"] * 3]
    assert groups[1]["events"][0]["resource_keys"] == ["kernel:python"]
    store.close()

    reopened = Store(path)
    try:
        history = restore_action_history(reopened, "session")
        assert [message["role"] for message in history] == ["user", *["assistant", "tool"] * 3]
        for assistant, result in zip(history[1::2], history[2::2]):
            assert assistant["tool_calls"][0]["id"] == result["tool_call_id"] == call.id
            assert result == outcome.history_messages[0]
        assert restore_progress_circuit(reopened, "session").trip_reason == circuit.trip_reason
    finally:
        reopened.close()

    circuit = ProgressCircuit(error_streak=2, same_action_streak=2)
    success = _web_executor(
        SimpleNamespace(last_output=None),
        apply_pending=lambda: None,
        execute_cell=lambda _cell: {"stdout": "42"},
    ).execute(action, reply, RunState([]))
    circuit.observe_execution(action, success)
    assert circuit.error_streak == circuit.same_action_streak == 0


def test_web_structured_cell_reports_artifacts_and_budget_refusal():
    call = _call({"language": "r", "code": "x <- 42"})
    action, reply = ExecuteCellAction(call), ModelReply(tool_calls=(call,))
    result = {
        "result": {"stdout": "saved"},
        "saved": [{"filename": "values.csv", "version_id": "v1"}],
        "executed": True,
    }
    executor = _web_executor(
        SimpleNamespace(last_output=None),
        apply_pending=lambda: None,
        execute_cell=lambda _cell: result,
    )
    outcome = executor.execute(action, reply, RunState([]))
    assert "values.csv (version v1)" in _assert_tool_result(outcome, error=False)["content"]
    result = {"result": "", "executed": False, "error": "Cell budget reached"}
    state = RunState([])
    outcome = executor.execute(action, reply, state)
    assert "Cell budget reached" in _assert_tool_result(outcome, error=True)["content"]
    assert execution_evidence(state.metadata)["cells"] == 0


def test_context_archive_stays_in_store_and_out_of_files_panel(tmp_path):
    cfg = Config(host="127.0.0.1", port=0, data_dir=tmp_path)
    with gateway.build_app_server(cfg) as server:
        runner = server.runner
        frame = runner.store.new_frame(kind="turn", project_id="default", status="ready")
        state = SimpleNamespace(root_frame_id=frame, project_id="default", workspace=tmp_path)
        legacy = runner._archive_context_output(state, "old output", {}, {"sha256": "c" * 64})
        runner.store.set_priority(legacy["artifact_id"], 0)
        # The startup sweep is run-once now: simulate the pre-marker state of
        # a database whose legacy rows still need the boot-time priority fix,
        # so the next boot performs the repair instead of skipping it.
        gateway.get_store(cfg.db_path).set_setting(
            "schema.migrations",
            json.dumps(
                {
                    "version": 1,
                    "steps": {"context_archive_priority": False, "secret_migration": True},
                }
            ),
        )
    with gateway.build_app_server(cfg) as server:
        runner = server.runner
        archive = runner._archive_context_output(state, "full output", {}, {"sha256": "a" * 64})
        visible = tmp_path / "analysis.csv"
        visible.write_text("value\n42\n")
        runner.store.save_artifact(
            path=str(visible), filename=visible.name, content_type="text/csv",
            size_bytes=visible.stat().st_size, checksum="b" * 64, frame_id=frame,
            root_frame_id=frame, project_id="default",
        )
        stored = runner.store.list_artifacts({"root_frame_id": frame})
        priorities = {row["artifact_id"]: row["priority"] for row in stored}
        for entry in (legacy, archive):
            assert priorities[entry["artifact_id"]] == -1
            assert runner.store.version_meta(entry["version_id"]) is not None

        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            headers = {"X-OpenAI4S-Token": local_auth.load_or_mint(tmp_path)}
            for path in (f"/frames/{frame}/artifacts", "/projects/default/artifacts"):
                conn.request("GET", "/api/v1" + path, headers=headers)
                response = conn.getresponse()
                assert response.status == 200
                assert [row["filename"] for row in json.load(response)] == [visible.name]
            conn.request("GET", "/api/v1/projects/default/artifact-index", headers=headers)
            response = conn.getresponse()
            assert response.status == 200
            assert [row["filename"] for row in json.load(response)["artifacts"]] == [visible.name]
        finally:
            conn.close()
            server.shutdown()
            thread.join()


def test_malformed_fence_nudge_points_to_complete_cell_or_tool():
    reply = ModelReply(content="```python\nprint('not closed')")
    assert route_action(reply.content) is None
    outcome = _web_executor(SimpleNamespace()).execute(None, reply, RunState([]))
    assert outcome.observation == INCOMPLETE_CELL_NUDGE
    for phrase in ("NOTHING", "smaller, complete", "execute_cell"):
        assert phrase in INCOMPLETE_CELL_NUDGE


@pytest.mark.parametrize("tool", [MemoryWriteTool(), MemorySupersedeTool()])
def test_agent_memory_tools_refuse_profile_scope(tool):
    assert "profile" not in tool.parameters["properties"]["scope"]["enum"]
    with pytest.raises(ValueError, match="profile memories require explicit user confirmation"):
        tool.execute(None, {"scope": " Profile "})


def test_host_cannot_supersede_profile_by_omitting_its_scope(tmp_path):
    memory = EvidenceMemory(tmp_path)
    profile = memory.add_memory("A confirmed preference", "stated", scope="profile")
    with pytest.raises(ValueError, match="profile memories require explicit user confirmation"):
        execute_memory_host(
            MemorySupersedeTool.host_method,
            {"old_id": profile["id"], "new_body": "changed", "evidence_tier": "stated"},
            data_dir=tmp_path,
        )
    assert [row["id"] for row in memory.list_memories(scope="profile")] == [profile["id"]]


def test_profile_slot_is_active_escaped_bounded_and_outside_cached_prefix(tmp_path):
    settings = {}
    args = {
        "cfg": SimpleNamespace(data_dir=tmp_path),
        "store": SimpleNamespace(
            get_setting=settings.get,
            get_project=lambda _id: {"description": "A <project> summary"},
        ),
        "project_id": "study",
        "user_query": "calibration",
    }
    prefix = build_session_context_addendum(**args, include_turn_memory=False)
    memory = EvidenceMemory(tmp_path)
    stale = memory.add_memory("retired profile", "stated", scope="profile")
    memory.supersede_memory(stale["id"], "calibration <private> & confirmed", "stated")
    memory.add_memory("calibration protocol", "observed", scope="project", project_id="study")
    prompt = build_turn_memory_context(**args, max_chars=300)
    context = ElementTree.fromstring(f"<context>{prompt}</context>")
    assert "calibration <private> & confirmed" in context.find("researcher_profile").text
    assert "retired profile" not in prompt
    assert "calibration protocol" in context.find("memory_recall").text
    assert "private" not in context.find("memory_recall").text
    assert build_session_context_addendum(**args, include_turn_memory=False) == prefix
    for budget in range(100):
        bounded = build_turn_memory_context(**args, max_chars=budget)
        assert len(bounded) <= budget
        ElementTree.fromstring(f"<context>{bounded}</context>")
    settings["memory_enabled"] = "off"
    assert build_turn_memory_context(**args) == ""
