"""Regression tests for OpenSciDesk v0.6.3 Branch 7B (O13a/O13b agent fixes)."""

from __future__ import annotations

import errno
import json
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import openai4s.agent.delegation as delegation_mod
import openai4s.agent.runtime as runtime_mod
from openai4s.agent.actions import CodeCell, NativeToolBatch, NativeToolCall
from openai4s.agent.compaction import DEFAULT_LARGE_OUTPUT_CHARS, estimate_context
from openai4s.agent.delegation import (
    DelegationBudget,
    DelegationRunner,
    _Child,
    _spec_to_task,
)
from openai4s.agent.events import (
    ActionRouted,
    OutcomeProduced,
    ReplyReceived,
    RunFinished,
)
from openai4s.agent.ledger import (
    REDACTED,
    RuntimeActionLedger,
    _redact_free_text,
    restore_action_history,
)
from openai4s.agent.loop import Agent
from openai4s.agent.models import EngineResult, ExecutionOutcome, ModelReply, RunState
from openai4s.agent.progress_circuit import (
    NO_PROGRESS_STOP_REASON,
    PROGRESS_REASON_TOOL_ERROR,
    SIMILAR_ERROR_DISTINCT_CALL_THRESHOLD,
    SIMILAR_ERROR_THRESHOLD,
    ProgressCircuit,
    fingerprint_native_results,
    normalize_tool_error,
    reconstruct_progress_circuit,
)
from openai4s.agent.runtime import (
    OBSERVATION_TOTAL_BUDGET,
    CompactionPolicy,
    LocalActionExecutor,
    format_observation,
)
from openai4s.config import Config, LLMConfig
from openai4s.store import Store


def _fake_cfg(tmp_path) -> Config:
    return Config(
        data_dir=Path(tmp_path),
        context_window_tokens=100_000,
        compaction_trigger_ratio=0.75,
        max_turns=8,
        llm=LLMConfig(
            provider="openai",
            model="gpt-test",
            base_url="",
            api_key="",
            max_tokens=4096,
            temperature=0.0,
            timeout_s=30.0,
        ),
    )


def _runner(tmp_path, **kwargs) -> DelegationRunner:
    cfg = kwargs.pop("cfg", _fake_cfg(tmp_path))
    return DelegationRunner(cfg=cfg, **kwargs)


# ---------------------------------------------------------------------------
# O13a P1-1: KeyboardInterrupt / SystemExit propagation in delegation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exc_cls", [KeyboardInterrupt, SystemExit])
def test_sync_delegation_propagates_interrupt_without_retry(
    tmp_path, monkeypatch, exc_cls
):
    calls = 0

    class InterruptAgent:
        def __init__(self, **_kwargs):
            self.dispatcher = SimpleNamespace(
                set_child_execution_policy=lambda _p: None,
                on_step=None,
            )

        def run(self, _task):
            nonlocal calls
            calls += 1
            raise exc_cls("stop now")

        def interrupt_foreground(self):
            pass

        def current_kernel_generation_id(self):
            return None

    import openai4s.agent.loop as loop_mod

    monkeypatch.setattr(loop_mod, "Agent", InterruptAgent)
    runner = _runner(tmp_path)
    try:
        with pytest.raises(exc_cls):
            runner({"request": "analyze", "wait": True, "retries": 2})
        assert calls == 1
        children = runner.children()
        assert len(children) == 1
        assert children[0]["status"] == "stopped"
    finally:
        runner.close(cancel=True)


def test_collect_propagates_keyboard_interrupt_and_cancels_children(tmp_path):
    runner = _runner(tmp_path)
    try:
        child = _Child(
            "child-0-1",
            "worker",
            {"name": "worker"},
            depth=1,
            parent_child_id=None,
            parent_frame_id=None,
            store=None,
            budget=runner.budget,
            clock=time.time,
        )
        child.begin(4)
        fake_future = MagicMock(spec=Future)
        fake_future.done.return_value = False
        fake_future.result.side_effect = KeyboardInterrupt("ctrl-c")
        child.set_future(fake_future)
        with runner._tree.lock:
            runner._children[child.child_id] = child
            runner._tree.children[child.child_id] = child

        with pytest.raises(KeyboardInterrupt):
            runner.collect({"child_ids": [child.child_id], "timeout": 1.0})

        assert child.snapshot()["status"] == "stopped"
        assert child.completion.is_set()
    finally:
        runner.close(cancel=True)


def test_fanout_wait_propagates_keyboard_interrupt_and_stops_siblings(tmp_path):
    runner = _runner(tmp_path)
    try:
        gate = threading.Event()
        started = threading.Event()

        def slow_run(child):
            child.begin(2)
            started.set()
            gate.wait(timeout=2.0)
            return child.stopped_result()

        runner._run_with_retries = slow_run  # type: ignore[method-assign]
        orig_submit = runner._pool.submit
        futures_seen: list[Future] = []

        def tracked_submit(fn, *args, **kwargs):
            fut = orig_submit(fn, *args, **kwargs)
            if not futures_seen:
                wrapped = InterruptingFuture(fut)
                futures_seen.append(wrapped)  # type: ignore[arg-type]
                return wrapped
            futures_seen.append(fut)
            return fut

        runner._pool.submit = tracked_submit  # type: ignore[method-assign]

        def interrupt_first(*_args, **_kwargs):
            started.wait(timeout=1.0)
            raise KeyboardInterrupt("ctrl-c")

        class InterruptingFuture:
            def __init__(self, inner):
                self._inner = inner

            def result(self, timeout=None):
                return interrupt_first()

            def cancel(self):
                return self._inner.cancel()

            def done(self):
                return self._inner.done()

        try:
            with pytest.raises(KeyboardInterrupt):
                runner({"request": ["one", "two"], "wait": True})
        finally:
            gate.set()

        assert all(c["status"] == "stopped" for c in runner.children())
    finally:
        runner.close(cancel=True)


# ---------------------------------------------------------------------------
# O13a P1-2: _close_run cancels async children when run exits by exception
# ---------------------------------------------------------------------------


def test_close_run_cancels_children_when_exiting_with_exception():
    agent = Agent.__new__(Agent)
    agent.cancellation = None
    agent._r_kernel = None
    agent._foreground_lock = threading.Lock()
    agent._foreground_kernel = None
    agent._generation_recorder = None
    agent._recorder = None
    agent.dispatcher = SimpleNamespace(_delegate_fn=None, steer_fns={})
    calls: list[tuple[str, object]] = []

    class FakeRunner:
        def cancel_all(self, reason):
            calls.append(("cancel_all", reason))

        def close(self, *, cancel=False):
            calls.append(("close", cancel))

    runner = FakeRunner()
    agent._delegation_runner = runner
    agent.dispatcher._delegate_fn = runner

    agent._close_run(cancel_children=True)
    assert calls[0][0] == "cancel_all"
    assert calls[1] == ("close", True)
    assert agent._delegation_runner is None


def test_close_run_does_not_force_cancel_on_normal_exit():
    agent = Agent.__new__(Agent)
    agent.cancellation = None
    agent._r_kernel = None
    agent._foreground_lock = threading.Lock()
    agent._foreground_kernel = None
    agent._generation_recorder = None
    agent._recorder = None
    agent.dispatcher = SimpleNamespace(_delegate_fn=None, steer_fns={})
    calls: list[tuple[str, object]] = []

    class FakeRunner:
        def cancel_all(self, reason):
            calls.append(("cancel_all", reason))

        def close(self, *, cancel=False):
            calls.append(("close", cancel))

    runner = FakeRunner()
    agent._delegation_runner = runner
    agent.dispatcher._delegate_fn = runner

    agent._close_run(cancel_children=False)
    assert calls == [("close", False)]


# ---------------------------------------------------------------------------
# O13a P1-3: Store error during cancel_all / finish_done
# ---------------------------------------------------------------------------


def test_cancel_all_stops_all_children_and_signals_before_store_writes(tmp_path):
    events: list[str] = []

    class LockedBudget(DelegationBudget):
        def release(self, count: int = 1) -> None:
            raise RuntimeError("database is locked")

    class RecordingStore:
        def update_frame(self, frame_id, status):
            events.append(f"persist:{frame_id}:{status}")

    budget = LockedBudget(limit=10)
    store = RecordingStore()
    runner = _runner(tmp_path, budget=budget, store=store)
    try:
        children = []
        for idx in range(3):
            cid = budget.reserve(1, depth=0)[0]
            child = _Child(
                cid,
                f"c{idx}",
                {"name": f"c{idx}"},
                depth=1,
                parent_child_id=None,
                parent_frame_id="root",
                store=store,
                budget=budget,
                clock=time.time,
            )
            child.begin(4)
            child.set_frame(f"frame-{idx}")

            class FakeAgent:
                def __init__(self, i):
                    self._i = i

                def interrupt_foreground(self):
                    events.append(f"interrupt:{self._i}")

            child.attach_agent(FakeAgent(idx))
            runner._children[cid] = child
            runner._tree.children[cid] = child
            children.append(child)

        runner.cancel_all("stop all")

        for child in children:
            assert child.snapshot()["status"] == "stopped"
            assert child.completion.is_set()
        interrupt_indices = [i for i, e in enumerate(events) if e.startswith("interrupt:")]
        persist_indices = [i for i, e in enumerate(events) if e.startswith("persist:")]
        assert len(interrupt_indices) == 3
        assert len(persist_indices) == 3
        assert max(interrupt_indices) < min(persist_indices)
    finally:
        runner.close(cancel=True)


def test_finish_done_sets_completion_even_when_budget_release_raises():
    class LockedBudget(DelegationBudget):
        def release(self, count: int = 1) -> None:
            raise RuntimeError("database is locked")

    budget = LockedBudget(limit=5)
    child = _Child(
        "child-0-1",
        "worker",
        {"name": "worker"},
        depth=1,
        parent_child_id=None,
        parent_frame_id=None,
        store=None,
        budget=budget,
        clock=time.time,
    )
    child.begin(4)

    assert child.finish_done({"child_id": child.child_id, "output": {"ok": True}}) is True
    assert child.completion.is_set()
    assert child.snapshot()["status"] == "done"


# ---------------------------------------------------------------------------
# O13a P1-4: output_schema and require_artifacts included in child prompt
# ---------------------------------------------------------------------------


def test_spec_to_task_includes_output_schema_and_required_artifacts():
    schema = {
        "type": "object",
        "properties": {"n": {"type": "integer"}},
        "required": ["n"],
    }
    task = _spec_to_task(
        {
            "request": "compute count",
            "output_schema": schema,
            "require_artifacts": ["summary.csv", "plots/*.png"],
        }
    )
    assert "compute count" in task
    assert "Required output schema" in task
    assert '"required"' in task
    assert '"n"' in task
    assert "Required artifacts" in task
    assert "summary.csv" in task
    assert "plots/*.png" in task


# ---------------------------------------------------------------------------
# O13a P1-5: Post-run exception settles child and preserves sibling results
# ---------------------------------------------------------------------------


def test_post_run_publish_error_settles_child_and_preserves_sibling(
    tmp_path, monkeypatch
):
    class SimpleAgent:
        def __init__(self, **_kwargs):
            self.dispatcher = SimpleNamespace(
                set_child_execution_policy=lambda _p: None,
                on_step=None,
            )

        def run(self, task):
            return {
                "stop_reason": "submitted",
                "submitted_output": {"output": {"task": task}, "completion_bullets": []},
                "final_message": "ok",
                "turns": 1,
            }

        def current_kernel_generation_id(self):
            return None

    import openai4s.agent.loop as loop_mod

    monkeypatch.setattr(loop_mod, "Agent", SimpleAgent)
    runner = _runner(tmp_path)
    try:
        orig_publish = runner._publish_scratch

        def maybe_enospc(child, scratch, child_frame_id):
            if child.spec.get("name") == "boom":
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_publish(child, scratch, child_frame_id)

        runner._publish_scratch = maybe_enospc  # type: ignore[method-assign]
        results = runner(
            {
                "request": [
                    {"name": "boom", "task": "fail publish"},
                    {"name": "ok", "task": "succeed"},
                ],
                "wait": True,
            }
        )
        by_name = {item["name"]: item for item in results}
        assert by_name["boom"]["task_status"] == "failed"
        assert "No space left on device" in by_name["boom"]["error"]
        assert by_name["ok"]["task_status"] == "completed"
        assert runner.budget.usage()["active"] == 0
        statuses = {c["name"]: c["status"] for c in runner.children()}
        assert statuses == {"boom": "failed", "ok": "done"}
    finally:
        runner.close(cancel=True)


# ---------------------------------------------------------------------------
# O13b F1: LocalActionExecutor checks cancelled for native & legacy batches
# ---------------------------------------------------------------------------


def test_local_executor_stops_native_and_legacy_batches_on_cancel():
    cancelled = False
    dispatched: list[str] = []

    def dispatcher(name, args):
        nonlocal cancelled
        item = args[0] if isinstance(args, list) and args else args
        path = item.get("path") if isinstance(item, dict) else str(item)
        dispatched.append(f"{name}:{path}")
        cancelled = True
        return f"wrote {path}"

    executor = LocalActionExecutor(
        kernel=None,
        dispatcher=dispatcher,
        pre_exec_gate=lambda *_: None,
        execute_r=lambda *_: {},
        cancelled=lambda: cancelled,
    )

    calls = tuple(
        NativeToolCall(
            id=f"c{i}",
            wire_id=f"w{i}",
            name="write_file",
            ordinal=i,
            raw_arguments=json.dumps({"path": f"f{i}.txt", "content": "hi"}),
            arguments={"path": f"f{i}.txt", "content": "hi"},
        )
        for i in range(4)
    )
    outcome = executor.execute(
        NativeToolBatch(calls),
        ModelReply(tool_calls=calls),
        RunState([]),
    )
    assert dispatched == ["write_file:f0.txt"]
    assert len(outcome.history_messages) == 4
    assert any("cancelled" in str(m.get("content", "")).lower() for m in outcome.history_messages[1:])

    cancelled = False
    dispatched.clear()
    legacy_text = "\n".join(
        "```tool\n"
        + json.dumps(
            {
                "name": "write_file",
                "arguments": {"path": f"l{i}.txt", "content": "x"},
            }
        )
        + "\n```"
        for i in range(4)
    )
    legacy_outcome = executor.execute(
        None,
        ModelReply(content=legacy_text),
        RunState([]),
    )
    assert dispatched == ["write_file:l0.txt"]
    assert "cancelled" in str(legacy_outcome.observation).lower()


# ---------------------------------------------------------------------------
# O13b F2: ProgressCircuit error threshold & HTTP status preservation
# ---------------------------------------------------------------------------


def test_progress_circuit_same_error_distinct_vs_identical_calls():
    circuit = ProgressCircuit()
    call_a = SimpleNamespace(name="edit_file", arguments={"path": "a.py"}, parse_error=None)
    call_b = SimpleNamespace(name="edit_file", arguments={"path": "b.py"}, parse_error=None)
    call_c = SimpleNamespace(name="edit_file", arguments={"path": "c.py"}, parse_error=None)
    call_d = SimpleNamespace(name="edit_file", arguments={"path": "d.py"}, parse_error=None)
    err = [{"name": "edit_file", "is_error": True, "content": "edit_file: old_string not found"}]

    circuit.observe_native_batch((call_a,), err)
    circuit.observe_native_batch((call_b,), err)
    assert not circuit.tripped
    circuit.observe_native_batch((call_c,), err)
    assert not circuit.tripped
    assert SIMILAR_ERROR_DISTINCT_CALL_THRESHOLD == 4
    circuit.observe_native_batch((call_d,), err)
    assert circuit.tripped
    assert circuit.trip_reason == PROGRESS_REASON_TOOL_ERROR

    same_circuit = ProgressCircuit()
    assert SIMILAR_ERROR_THRESHOLD == 2
    same_circuit.observe_native_batch((call_a,), err)
    same_circuit.observe_native_batch((call_a,), err)
    assert same_circuit.tripped
    assert same_circuit.trip_reason == PROGRESS_REASON_TOOL_ERROR


def test_normalize_tool_error_preserves_http_status_codes():
    assert normalize_tool_error("status 404") != normalize_tool_error("status 500")
    assert normalize_tool_error("HTTP 404 Not Found") != normalize_tool_error(
        "HTTP 500 Internal Server Error"
    )
    assert normalize_tool_error("HTTP 404 for /items/12") == normalize_tool_error(
        "HTTP 404 for /items/99"
    )


# ---------------------------------------------------------------------------
# O13b F3: Compaction breaker retry capped below context window
# ---------------------------------------------------------------------------


def test_compaction_breaker_reopens_at_window_cap_and_cooldown(monkeypatch, tmp_path):
    calls: list[int] = []

    def boom(messages, cfg, **kwargs):
        del messages, cfg, kwargs
        calls.append(1)
        raise RuntimeError("summarizer down")

    monkeypatch.setattr(runtime_mod, "compact", boom)
    cfg = _fake_cfg(tmp_path)
    cfg.context_window_tokens = 10_000
    cfg.compaction_trigger_ratio = 0.75
    policy = CompactionPolicy(
        cfg,
        context_budget_provider=lambda _state: 10_000,
    )

    def make_msgs(target_tokens: int) -> list[dict]:
        msgs: list[dict] = []
        chunk = "a" * 1_000
        while estimate_context(msgs).total < target_tokens:
            msgs.append({"role": "user", "content": chunk})
        return msgs

    state = RunState(make_msgs(7_600))
    policy.prepare(state)
    policy.prepare(state)
    assert len(calls) == 2
    assert policy.circuit_open is True

    # Below 0.9 * 10,000 = 9,000: stays skipped.
    state.messages = make_msgs(8_200)
    policy.prepare(state)
    assert len(calls) == 2

    # At 9,100 (< 10,000 window, well below 1.5 * 7,600 = 11,400): reopens!
    state.messages = make_msgs(9_100)
    policy.prepare(state)
    assert len(calls) == 3

    # Also verify cooldown reopens even when already above the 90% window cap.
    state.turn = 1
    policy.prepare(state)
    assert policy.circuit_open is True
    assert len(calls) == 4
    state.turn = 2
    policy.prepare(state)
    assert len(calls) == 4
    state.turn = 1 + policy.circuit_retry_cooldown_turns
    policy.prepare(state)
    assert len(calls) == 5


# ---------------------------------------------------------------------------
# O13b F4: Strip volatile usage footer / cell id & track failing fenced cells
# ---------------------------------------------------------------------------


def test_fingerprint_ignores_usage_footer_and_cell_id():
    r1 = [
        {
            "name": "execute_cell",
            "is_error": True,
            "content": "[Observation]\n[cell id: cell-111]\nERROR:\nZeroDivisionError\n[usage wall=0.1s cpu=0.1s rss=10kb]",
        }
    ]
    r2 = [
        {
            "name": "execute_cell",
            "is_error": True,
            "content": "[Observation]\n[cell id: cell-222]\nERROR:\nZeroDivisionError\n[usage wall=0.9s cpu=0.4s rss=99kb]",
        }
    ]
    assert fingerprint_native_results(r1) == fingerprint_native_results(r2)


def test_failing_fenced_code_cell_trips_circuit_live_and_rebuilt():
    circuit = ProgressCircuit()
    cell = CodeCell(language="python", code="1 / 0")
    out1 = ExecutionOutcome(
        ({"role": "user", "content": "[Observation]\nERROR:\nZeroDivisionError\n[usage wall=0.1s cpu=0.1s rss=10kb]"},),
        observation="[Observation]\nERROR:\nZeroDivisionError\n[usage wall=0.1s cpu=0.1s rss=10kb]",
        is_error=True,
    )
    out2 = ExecutionOutcome(
        ({"role": "user", "content": "[Observation]\nERROR:\nZeroDivisionError\n[usage wall=0.5s cpu=0.2s rss=20kb]"},),
        observation="[Observation]\nERROR:\nZeroDivisionError\n[usage wall=0.5s cpu=0.2s rss=20kb]",
        is_error=True,
    )
    circuit.observe_execution(cell, out1)
    assert not circuit.tripped
    circuit.observe_execution(cell, out2)
    assert circuit.tripped
    assert circuit.trip_reason == PROGRESS_REASON_TOOL_ERROR

    groups = [
        {"kind": "user"},
        {
            "kind": "code",
            "events": [
                {"type": "proposed", "canonical_arguments": {"language": "python", "code": "1 / 0"}},
                {"type": "observation", "result": {"observation": out1.observation, "is_error": True}},
            ],
        },
        {
            "kind": "code",
            "events": [
                {"type": "proposed", "canonical_arguments": {"language": "python", "code": "1 / 0"}},
                {"type": "observation", "result": {"observation": out2.observation, "is_error": True}},
            ],
        },
    ]
    rebuilt = reconstruct_progress_circuit(groups)
    assert rebuilt.tripped
    assert rebuilt.trip_reason == PROGRESS_REASON_TOOL_ERROR


# ---------------------------------------------------------------------------
# O13b F5: Consistent ledger secret redaction with boundary/numeric guards
# ---------------------------------------------------------------------------


def test_ledger_redacts_code_and_wire_state_without_corrupting_normal_code(tmp_path):
    dummy_val = "demo-" + "val-" + "alpha"
    code = (
        f'api_key = "{dummy_val}"\n'
        "max_token = 512\n"
        "token = 64\n"
        'if token == "stop":\n'
        "    pass\n"
    )
    redacted_text = _redact_free_text(code, frozenset())
    assert dummy_val not in redacted_text
    assert f'api_key = "{REDACTED}"' in redacted_text
    assert "max_token = 512" in redacted_text
    assert "token = 64" in redacted_text
    assert 'token == "stop"' in redacted_text

    store = Store(tmp_path / "ledger.db")
    try:
        ledger = RuntimeActionLedger(store, "root-1", "turn-1")
        ledger.append_user({"role": "user", "content": "run snippet"})
        reply = ModelReply(
            content=code,
            wire_state={"blocks": [{"type": "text", "text": f'password = "{dummy_val}"'}]},
        )
        ledger.emit(ReplyReceived(reply, 0))
        ledger.emit(ActionRouted(CodeCell(language="python", code=code), 0))
        ledger.emit(
            OutcomeProduced(
                ExecutionOutcome(
                    ({"role": "user", "content": "[Observation]\nok"},),
                    observation="[Observation]\nok",
                ),
                0,
            )
        )
        groups = store.list_action_groups("root-1")
        code_group = groups[1]
        serialized = repr(code_group)
        assert dummy_val not in serialized
        assert "max_token = 512" in code_group["events"][0]["canonical_arguments"]["code"]
        assert 'token == "stop"' in code_group["events"][0]["canonical_arguments"]["code"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# O13b F6: Positional batch matching for duplicate tool_call_id
# ---------------------------------------------------------------------------


def test_ledger_preserves_duplicate_tool_call_ids_positionally(tmp_path):
    store = Store(tmp_path / "dup.db")
    try:
        ledger = RuntimeActionLedger(store, "root-dup", "turn-dup")
        ledger.append_user({"role": "user", "content": "run two"})
        call0 = NativeToolCall(
            id="dup-id",
            wire_id="dup-id",
            name="read_file",
            ordinal=0,
            raw_arguments='{"path":"a"}',
            arguments={"path": "a"},
        )
        call1 = NativeToolCall(
            id="dup-id",
            wire_id="dup-id",
            name="read_file",
            ordinal=1,
            raw_arguments='{"path":"b"}',
            arguments={"path": "b"},
        )
        reply = ModelReply(tool_calls=(call0, call1))
        ledger.emit(ReplyReceived(reply, 0))
        ledger.emit(ActionRouted(NativeToolBatch((call0, call1)), 0))
        ledger.emit(
            OutcomeProduced(
                ExecutionOutcome(
                    (
                        {
                            "role": "tool",
                            "tool_call_id": "dup-id",
                            "wire_id": "dup-id",
                            "name": "read_file",
                            "content": "FIRST",
                            "is_error": False,
                        },
                        {
                            "role": "tool",
                            "tool_call_id": "dup-id",
                            "wire_id": "dup-id",
                            "name": "read_file",
                            "content": "SECOND",
                            "is_error": False,
                        },
                    )
                ),
                0,
            )
        )
        ledger.emit(RunFinished(EngineResult((), None, "submitted", 1, reply)))

        restored = restore_action_history(store, "root-dup")
        tool_contents = [m["content"] for m in restored if m.get("role") == "tool"]
        assert tool_contents == ["FIRST", "SECOND"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# O13b F7: Single total observation budget < 16,384, error first & bounded
# ---------------------------------------------------------------------------


def test_format_observation_noisy_failing_cell_stays_under_limit_with_error_first(
    tmp_path,
):
    obs = format_observation(
        {
            "stdout": "S" * 20_000,
            "stderr": "E" * 20_000,
            "error": "ValueError: critical failure\n",
            "cwd": str(tmp_path),
        }
    )
    assert len(obs) < DEFAULT_LARGE_OUTPUT_CHARS
    assert len(obs) <= OBSERVATION_TOTAL_BUDGET
    assert obs.index("ERROR:") < obs.index("stderr:") < obs.index("stdout:")
    assert "ValueError: critical failure" in obs


def test_format_observation_bounds_massive_error(tmp_path):
    obs = format_observation(
        {
            "error": ("traceback frame\n" * 60_000) + "FinalBoomError: end marker",
            "cwd": str(tmp_path),
        }
    )
    assert len(obs) < DEFAULT_LARGE_OUTPUT_CHARS
    assert len(obs) <= OBSERVATION_TOTAL_BUDGET
    assert "FinalBoomError: end marker" in obs
    assert "characters omitted" in obs
