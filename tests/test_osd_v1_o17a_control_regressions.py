"""Comprehensive O17a regression tests for OpenSciDesk v1.0 control plane (Branch B)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import pathlib
import sqlite3
from collections.abc import AsyncIterator
from typing import Any

import pytest

import openscidesk.control as control_pkg
import openscidesk.store as store_mod
from openscidesk.control import (
    INLINE_BLOB_LIMIT as CTRL_INLINE_LIMIT,
    SessionControlPort,
    TurnActiveConflictError,
    register_item_hook,
    unregister_item_hook,
    verify_action_binding,
)
from openscidesk.control.approvals import ActionChangedError, ApprovalGate
from openscidesk.control.auto_mode import AutoBudget, AutoMode, recover_on_boot
from openscidesk.control.events import (
    AssistantMsg,
    Code,
    Item,
    LlmCall,
    Note,
    ToolCall,
    ToolResult,
    UserMsg,
)
from openscidesk.control.ledger import (
    append_item,
    build_compaction_item,
    canonical_env_lock,
    delete_session,
    env_sha256,
    finish_run,
    latest_reported_values,
    put_blob,
    read_blob,
    read_items,
    record_reported_value,
    record_run_start,
    sanitize_utf8,
    tx as ledger_tx,
)
from openscidesk.control.subagents import SubagentRunner
from openscidesk.control.tokens import render as render_tokens, shown
from openscidesk.control.turns import (
    Stop,
    ToolNeedApproval,
    ToolOutcome,
    TurnBudget,
    TurnLoop,
    TurnOutcome,
    TurnRequest,
    _actual_cost,
    error_signature,
    estimate_tokens,
)
from openscidesk.runtime.llm.client import LlmStallTimeoutError
from openscidesk.runtime.llm.providers import (
    build_anthropic_request,
    build_gemini_request,
    build_openai_chat_request,
)
from openscidesk.runtime.ports import Ask, LlmEvent, LlmRequest, Price
from openscidesk.store import INLINE_BLOB_LIMIT as STORE_INLINE_LIMIT

SCHEMA_PATH = pathlib.Path(__file__).resolve().parents[1] / "openscidesk" / "store" / "schema.sql"


def make_db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA_PATH.read_text("utf-8") + "\nCOMMIT;")
    db.execute(
        "INSERT INTO project (id, name, root_path, created_at) VALUES ('p1', 'Proj', '/tmp/p1', 1000)"
    )
    db.execute(
        """INSERT INTO session (id, project_id, kind, origin, readonly, title, created_at, updated_at)
           VALUES ('s1', 'p1', 'chat', 'v1', 0, 'Main', 1000, 1000)"""
    )
    return db


class RecordingLlm:
    def __init__(
        self,
        rounds: list[list[LlmEvent]] | None = None,
        *,
        price: Price | None = Price(1_000_000, 2_000_000, 100_000),
        stream_fn=None,
        count_val: int = 10,
    ) -> None:
        self.rounds = list(rounds or [])
        self._price = price
        self._stream_fn = stream_fn
        self._count_val = count_val
        self.requests: list[LlmRequest] = []

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        idx = len(self.requests)
        # Snapshot messages list so later mutations don't alias recorded request.
        self.requests.append(
            LlmRequest(
                model=req.model,
                system=req.system,
                messages=json.loads(json.dumps(req.messages)),
                max_output_tokens=req.max_output_tokens,
                tools=list(req.tools),
                timeout_s=req.timeout_s,
            )
        )
        if self._stream_fn is not None:
            async for ev in self._stream_fn(idx, req):
                yield ev
            return
        events = self.rounds[idx] if idx < len(self.rounds) else [
            LlmEvent(kind="text", text="done"),
            LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
        ]
        for ev in events:
            yield ev

    async def json(self, req: LlmRequest, schema: Any) -> tuple[bytes, LlmEvent]:
        return b"{}", LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return self._count_val

    def price(self, model: str) -> Price | None:
        return self._price

    async def models(self, provider: str) -> list[str]:
        return ["m"]


# ---------------------------------------------------------------------------
# 1. O17a P0 #1: assistant message + raw thinking/signature replay + pre-tool text + partial=True
# ---------------------------------------------------------------------------


def test_p0_1_tool_round_appends_assistant_message_and_replays_raw_provider_blocks() -> None:
    # A. Anthropic raw thinking + signature + tool_use replay
    db = make_db()
    thinking_raw = json.dumps(
        {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"}
    ).encode("utf-8")
    tool_raw = json.dumps(
        {"type": "tool_use", "id": "toolu_1", "name": "calc", "input": {"x": 2}}
    ).encode("utf-8")
    llm = RecordingLlm(
        [
            [
                LlmEvent(kind="thinking", text="step by step", raw=thinking_raw),
                LlmEvent(kind="text", text="Running calc now."),
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "toolu_1", "name": "calc", "args": {"x": 2}},
                    raw=tool_raw,
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="Answer is 4 (cut off"),
                LlmEvent(kind="end", usage=(30, 15, 0), stop="length"),
            ],
        ]
    )

    async def exec_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        return ToolOutcome(status="ok", preview="4")

    loop = TurnLoop(db, llm, execute_tool=exec_tool)
    out = asyncio.run(loop.run_turn(TurnRequest("s1", "Compute 2+2", "user"), TurnBudget()))
    assert out.status == "done"
    assert out.stop_reason == "length"

    # Round 2 messages MUST be [user, assistant(with thinking+sig+text+tool_use), tool(toolu_1)]
    r2_msgs = llm.requests[1].messages
    assert [m["role"] for m in r2_msgs] == ["user", "assistant", "tool"]
    assert r2_msgs[1]["tool_calls"][0]["id"] == "toolu_1"
    # Verify real Anthropic wire encoder produces valid paired tool_use -> tool_result + thinking sig
    built = build_anthropic_request(
        llm.requests[1], base_url="https://api.anthropic.com", api_key="k", model="claude-sonnet-4-5"
    )
    body = json.loads(built.body.decode("utf-8"))
    assert [m["role"] for m in body["messages"]] == ["user", "assistant", "user"]
    asst_blocks = body["messages"][1]["content"]
    assert asst_blocks[0] == {"type": "thinking", "thinking": "step by step", "signature": "sig_abc"}
    assert asst_blocks[1] == {"type": "text", "text": "Running calc now."}
    assert asst_blocks[2]["type"] == "tool_use" and asst_blocks[2]["id"] == "toolu_1"
    assert body["messages"][2]["content"][0]["type"] == "tool_result"
    assert body["messages"][2]["content"][0]["tool_use_id"] == "toolu_1"

    # Pre-tool assistant text persisted AND final length-truncated message has partial=True
    items = read_items(db, "s1")
    asst_items = [it for it in items if isinstance(it.data, AssistantMsg)]
    assert len(asst_items) == 2
    assert asst_items[0].text == "Running calc now."
    assert asst_items[0].data.partial is False
    assert asst_items[1].text == "Answer is 4 (cut off"
    assert asst_items[1].data.partial is True

    # B. Gemini thoughtSignature + functionCall + functionResponse.name replay
    db2 = make_db()
    gem_thought = json.dumps(
        {"thought": True, "text": "thinking", "thoughtSignature": "gsig_1"}
    ).encode("utf-8")
    gem_fc = json.dumps(
        {"functionCall": {"name": "run_r", "args": {"n": 5}}, "thoughtSignature": "gsig_2"}
    ).encode("utf-8")
    llm_gem = RecordingLlm(
        [
            [
                LlmEvent(kind="thinking", text="thinking", raw=gem_thought),
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "call_1", "name": "run_r", "args": {"n": 5}},
                    raw=gem_fc,
                ),
                LlmEvent(kind="end", usage=(15, 10, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="Done"),
                LlmEvent(kind="end", usage=(20, 5, 0), stop="end"),
            ],
        ]
    )
    loop_gem = TurnLoop(db2, llm_gem, execute_tool=exec_tool)
    asyncio.run(loop_gem.run_turn(TurnRequest("s1", "Run R", "user"), TurnBudget()))
    gem_req = build_gemini_request(
        llm_gem.requests[1], base_url="https://generativelanguage.googleapis.com", api_key="k", model="gemini-2.5-pro"
    )
    gem_body = json.loads(gem_req.body.decode("utf-8"))
    model_parts = gem_body["contents"][1]["parts"]
    assert model_parts[0]["thoughtSignature"] == "gsig_1"
    assert model_parts[1]["functionCall"]["name"] == "run_r"
    assert model_parts[1]["thoughtSignature"] == "gsig_2"
    # Tool response carries real function name, not "call_1"!
    assert gem_body["contents"][2]["parts"][0]["functionResponse"]["name"] == "run_r"

    # C. Plain OpenAI Chat Completions (no raw blocks)
    db3 = make_db()
    llm_oai = RecordingLlm(
        [
            [
                LlmEvent(kind="text", text="Checking."),
                LlmEvent(kind="tool_call", tool={"id": "call_oai", "name": "calc", "args": {"a": 1}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="OK"),
                LlmEvent(kind="end", usage=(15, 5, 0), stop="end"),
            ],
        ]
    )
    loop_oai = TurnLoop(db3, llm_oai, execute_tool=exec_tool)
    asyncio.run(loop_oai.run_turn(TurnRequest("s1", "Hi", "user"), TurnBudget()))
    oai_req = build_openai_chat_request(
        llm_oai.requests[1], base_url="https://api.openai.com", api_key="k", model="gpt-5"
    )
    oai_body = json.loads(oai_req.body.decode("utf-8"))
    assert [m["role"] for m in oai_body["messages"]] == ["developer", "user", "assistant", "tool"]
    assert oai_body["messages"][2]["tool_calls"][0]["id"] == "call_oai"
    assert oai_body["messages"][3]["tool_call_id"] == "call_oai"


# ---------------------------------------------------------------------------
# 2. O17a P0 #2: Multi-turn history + compaction replay + token cap + no duplicate user_msg
# ---------------------------------------------------------------------------


def test_p0_2_multi_turn_history_compaction_and_budget_cap() -> None:
    db = make_db()
    llm = RecordingLlm(
        [
            [
                LlmEvent(kind="tool_call", tool={"id": "c1", "name": "lookup", "args": {"k": "hr"}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="HR is 0.72."),
                LlmEvent(kind="end", usage=(20, 8, 0), stop="end"),
            ],
            [
                LlmEvent(kind="text", text="Confirmed 0.72."),
                LlmEvent(kind="end", usage=(30, 8, 0), stop="end"),
            ],
        ]
    )

    async def exec_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        return ToolOutcome(status="ok", preview="hr=0.72")

    loop = TurnLoop(db, llm, execute_tool=exec_tool)
    asyncio.run(loop.run_turn(TurnRequest("s1", "What is HR?", "user"), TurnBudget()))
    asyncio.run(loop.run_turn(TurnRequest("s1", "Repeat it.", "user"), TurnBudget()))

    # Turn 2 sees Turn 1's user_msg, tool_call, tool_result, assistant_msg, and Turn 2's prompt ONCE.
    t2_msgs = llm.requests[2].messages
    assert [m["role"] for m in t2_msgs] == ["user", "assistant", "tool", "assistant", "user"]
    assert t2_msgs[0]["content"] == "What is HR?"
    assert t2_msgs[1]["tool_calls"][0]["id"] == "c1"
    assert t2_msgs[2]["content"] == "hr=0.72"
    assert t2_msgs[3]["content"] == "HR is 0.72."
    assert t2_msgs[4]["content"] == "Repeat it."

    # Compaction cuts off earlier items and replays summary + items after compaction.
    last_seq = read_items(db, "s1")[-1].seq
    build_compaction_item(db, "s1", through_seq=last_seq, summary="Earlier HR=0.72 was established.")
    llm2 = RecordingLlm(
        [[LlmEvent(kind="text", text="Noted."), LlmEvent(kind="end", usage=(15, 5, 0), stop="end")]]
    )
    loop2 = TurnLoop(db, llm2, execute_tool=exec_tool)
    asyncio.run(loop2.run_turn(TurnRequest("s1", "Next step?", "user"), TurnBudget()))
    t3_msgs = llm2.requests[0].messages
    assert len(t3_msgs) == 2
    assert "Earlier HR=0.72 was established." in t3_msgs[0]["content"]
    assert t3_msgs[1] == {"role": "user", "content": "Next step?"}

    # Deterministic history token cap drops oldest prior turns while keeping latest & current prompt.
    db_cap = make_db()
    for i in range(10):
        append_item(db_cap, "s1", "user", UserMsg(), text=f"Old prompt {i} " + ("x" * 200))
        append_item(db_cap, "s1", "assistant", AssistantMsg(), text=f"Old reply {i} " + ("y" * 200))
    llm_cap = RecordingLlm()
    loop_cap = TurnLoop(db_cap, llm_cap, max_history_tokens=150)
    asyncio.run(loop_cap.run_turn(TurnRequest("s1", "Fresh question", "user"), TurnBudget()))
    cap_msgs = llm_cap.requests[0].messages
    assert cap_msgs[-1] == {"role": "user", "content": "Fresh question"}
    assert len(cap_msgs) < 21
    assert any("Old reply 9" in m["content"] for m in cap_msgs)
    assert not any("Old prompt 0" in m["content"] for m in cap_msgs)

    # Auto Mode step 2 sees step 1 history without duplicating step 2's prompt.
    db_auto = make_db()
    llm_auto = RecordingLlm(
        [
            [
                LlmEvent(kind="text", text="Step 1 complete."),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
            ],
            [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "fin", "name": "auto_finish", "args": {"met": True, "summary": "All done"}},
                ),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="tool_use"),
            ],
        ]
    )
    loop_auto = TurnLoop(db_auto, llm_auto)
    auto = AutoMode(db_auto, loop_auto)
    aid = auto.start(session_id="s1", goal="Test auto history", done_when="Done", max_steps=3)
    asyncio.run(auto.drive(aid))
    assert auto.row(aid)["state"] == "done"
    step2_msgs = llm_auto.requests[1].messages
    assert [m["role"] for m in step2_msgs] == ["user", "assistant", "user"]
    assert "step 1 of 3" in step2_msgs[0]["content"]
    assert step2_msgs[1]["content"] == "Step 1 complete."
    assert "step 2 of 3" in step2_msgs[2]["content"]


# ---------------------------------------------------------------------------
# 3. O17a P1 #11 & P3: Cancel during approval wakes waiter; AutoMode.resume validates first
# ---------------------------------------------------------------------------


def test_p1_11_cancel_during_approval_wakes_waiter_and_resume_validates_before_mutating() -> None:
    db = make_db()
    waiters: dict[str, asyncio.Future[str]] = {}
    approval_created = asyncio.Event()

    def wake_expired(aid: str) -> None:
        fut = waiters.pop(aid, None)
        if fut is not None and not fut.done():
            fut.set_result("expired")

    gate = ApprovalGate(db)
    gate.register_on_expired(wake_expired)

    async def waiter(aid: str) -> str:
        loop_ev = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop_ev.create_future()
        waiters[aid] = fut
        approval_created.set()
        return await fut

    llm = RecordingLlm(
        [
            [
                LlmEvent(kind="tool_call", tool={"id": "c1", "name": "delete_file", "args": {"p": "a.csv"}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ]
        ]
    )

    def classify(name: str, args: dict[str, Any]) -> ToolNeedApproval | None:
        return ToolNeedApproval("file_delete", "file_delete:a.csv", "Delete a.csv", args)

    loop = TurnLoop(
        db,
        llm,
        approvals=gate,
        classify_approval=classify,
        approval_waiter=waiter,
    )
    auto = AutoMode(db, loop, approvals=gate)
    aid = auto.start(session_id="s1", goal="G", done_when="D")

    async def scenario() -> None:
        drive_task = asyncio.create_task(auto.drive(aid))
        await asyncio.wait_for(approval_created.wait(), timeout=2.0)
        assert auto.row(aid)["state"] == "waiting"
        assert auto.cancel(aid) is True
        await asyncio.wait_for(drive_task, timeout=2.0)

    asyncio.run(scenario())
    assert auto.row(aid)["state"] == "cancelled"
    turn_row = db.execute("SELECT status FROM turn WHERE session_id = 's1'").fetchone()
    assert turn_row["status"] not in ("running", "waiting")

    # P3: AutoMode.resume() MUST NOT mutate caps or reset error count if state != 'paused' or guard fires.
    db2 = make_db()
    auto2 = AutoMode(db2, loop)
    aid2 = auto2.start(session_id="s1", goal="G", done_when="D", max_steps=2)
    db2.execute("UPDATE auto_run SET steps = 2, same_error = 3, last_error_sig = 'abc' WHERE id = ?", (aid2,))
    auto2.to(aid2, "paused", "budget_steps")
    # Guard still fires when max_steps=2 is not raised above steps=2
    with pytest.raises(Stop, match="budget_steps"):
        auto2.resume(aid2, max_tokens=999_999)
    r = auto2.row(aid2)
    assert r["max_tokens"] != 999_999  # NOT mutated!
    assert r["same_error"] == 3  # NOT reset!
    assert r["last_error_sig"] == "abc"
    # Cancelled run: resume returns False without mutating caps
    auto2.cancel(aid2)
    assert auto2.resume(aid2, max_steps=50) is False
    assert auto2.row(aid2)["max_steps"] == 2


# ---------------------------------------------------------------------------
# 4. O17a P1 #12: Lone surrogates sanitized + nested finally guarantees turn finishes
# ---------------------------------------------------------------------------


def test_p1_12_lone_surrogates_sanitized_and_finish_turn_row_guaranteed() -> None:
    assert sanitize_utf8("hello \ud800 world \udfff!") == "hello \ufffd world \ufffd!"
    assert sanitize_utf8("plain ascii") == "plain ascii"

    db = make_db()
    llm = RecordingLlm(
        [
            [
                LlmEvent(kind="text", text="bad \ud83d text"),
                LlmEvent(kind="tool_call", tool={"id": "c1", "name": "echo", "args": {"s": "x\udc00y"}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="final \ud800 answer"),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
            ],
        ]
    )

    async def exec_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        return ToolOutcome(status="ok", preview="out \udfff end")

    loop = TurnLoop(db, llm, execute_tool=exec_tool)
    out = asyncio.run(loop.run_turn(TurnRequest("s1", "prompt \ud800", "user"), TurnBudget()))
    assert out.status == "done"
    assert "\ufffd" in out.text
    turn_row = db.execute("SELECT status FROM turn WHERE id = ?", (out.turn_id,)).fetchone()
    assert turn_row["status"] == "done"

    # Even if an item hook raises during finalization, turn row is NEVER left stuck in 'running'.
    db2 = make_db()

    def exploding_hook(item: Item) -> None:
        if isinstance(item.data, AssistantMsg):
            raise RuntimeError("boom in hook")

    register_item_hook(db2, exploding_hook)
    try:
        llm2 = RecordingLlm(
            [[LlmEvent(kind="text", text="hi"), LlmEvent(kind="end", usage=(5, 2, 0), stop="end")]]
        )
        loop2 = TurnLoop(db2, llm2)
        out2 = asyncio.run(loop2.run_turn(TurnRequest("s1", "hi", "user"), TurnBudget()))
        row2 = db2.execute("SELECT status, ended_at FROM turn WHERE id = ?", (out2.turn_id,)).fetchone()
        assert row2["status"] != "running"
        assert row2["ended_at"] is not None
    finally:
        unregister_item_hook(db2, exploding_hook)


# ---------------------------------------------------------------------------
# 5. O17a P1 #13: Inner TimeoutError / LlmStallTimeoutError vs true turn deadline
# ---------------------------------------------------------------------------


def test_p1_13_inner_tool_timeout_not_misclassified_as_budget_time() -> None:
    # A. Tool raises LlmStallTimeoutError (a TimeoutError subclass) while turn has plenty of time
    db = make_db()
    llm = RecordingLlm(
        [
            [
                LlmEvent(kind="tool_call", tool={"id": "c1", "name": "sub_llm", "args": {}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="Recovered from tool timeout."),
                LlmEvent(kind="end", usage=(20, 10, 0), stop="end"),
            ],
        ]
    )

    async def stall_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        raise LlmStallTimeoutError("upstream stalled")

    loop = TurnLoop(db, llm, execute_tool=stall_tool)
    out = asyncio.run(
        loop.run_turn(TurnRequest("s1", "Go", "user"), TurnBudget(max_active_ms=60_000))
    )
    assert out.status == "done"
    assert out.stop_reason != "budget_time"
    assert "LlmStallTimeoutError" in llm.requests[1].messages[2]["content"]

    # B. True turn deadline expiration DOES produce budget_time
    db2 = make_db()
    llm2 = RecordingLlm(
        [
            [
                LlmEvent(kind="tool_call", tool={"id": "c1", "name": "slow", "args": {}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ]
        ]
    )

    async def slow_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        await asyncio.sleep(5.0)
        return ToolOutcome(status="ok")

    loop2 = TurnLoop(db2, llm2, execute_tool=slow_tool)
    out2 = asyncio.run(
        loop2.run_turn(TurnRequest("s1", "Go", "user"), TurnBudget(max_active_ms=80))
    )
    assert out2.status == "interrupted"
    assert out2.stop_reason == "budget_time"


# ---------------------------------------------------------------------------
# 6. O17a P1 #14: auto_ask forwards user's actual answer string to model
# ---------------------------------------------------------------------------


def test_p1_14_auto_ask_forwards_user_answer_tuple_and_backward_compat_str() -> None:
    db = make_db()
    gate = ApprovalGate(db)

    async def tuple_waiter(aid: str) -> tuple[str, str | None]:
        row = db.execute("SELECT action_sha256 FROM approval WHERE id = ?", (aid,)).fetchone()
        gate.decide(aid, decision="approved", action_sha256=row["action_sha256"], answer="Use cohort B")
        return ("approved", "Use cohort B")

    llm = RecordingLlm(
        [
            [
                LlmEvent(
                    kind="tool_call",
                    tool={
                        "id": "ask1",
                        "name": "auto_ask",
                        "args": {"question": "Which cohort?", "options": ["A", "B"]},
                    },
                ),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="Using cohort B."),
                LlmEvent(kind="end", usage=(15, 5, 0), stop="end"),
            ],
        ]
    )
    loop = TurnLoop(db, llm, approvals=gate, approval_waiter=tuple_waiter)
    out = asyncio.run(
        loop.run_turn(
            TurnRequest("s1", "Pick cohort", "user", extra_tools=("auto_ask",)),
            TurnBudget(),
        )
    )
    assert out.status == "done"
    assert llm.requests[1].messages[2]["content"] == "Use cohort B"
    tr_items = [it.data for it in read_items(db, "s1") if isinstance(it.data, ToolResult)]
    assert tr_items[0].preview == "Use cohort B"


# ---------------------------------------------------------------------------
# 7. O17a P1 #15: Failed/cancelled stream settles estimated cost & persists llm_call
# ---------------------------------------------------------------------------


def test_p1_15_failed_and_cancelled_stream_settles_cost_and_records_llm_call() -> None:
    # A. Mid-stream error after streaming 8,000 chars
    db = make_db()

    async def failing_stream(idx: int, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        yield LlmEvent(kind="text", text="a" * 8000)
        raise RuntimeError("socket reset")

    price = Price(1_000_000, 2_000_000, 100_000)
    llm = RecordingLlm(price=price, stream_fn=failing_stream, count_val=100)
    budget = TurnBudget(max_tokens=100_000, max_spend_uusd=100_000_000)
    loop = TurnLoop(db, llm)
    out = asyncio.run(loop.run_turn(TurnRequest("s1", "Hi", "user"), budget))
    assert out.status == "failed"
    assert budget.reserved_uusd == 0
    assert budget.spent_uusd > 0
    assert budget.tokens >= 2100  # 100 in + 2000 out
    llm_items = [it.data for it in read_items(db, "s1") if isinstance(it.data, LlmCall)]
    assert len(llm_items) == 1
    assert llm_items[0].stop == "error:RuntimeError"
    assert llm_items[0].tokens_out >= 2000
    assert (llm_items[0].cost_uusd or 0) > 0

    # B. Mid-stream cancellation also settles estimated cost and persists llm_call
    db2 = make_db()
    chunk_sent = asyncio.Event()

    async def slow_cancel_stream(idx: int, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        yield LlmEvent(kind="text", text="b" * 4000)
        chunk_sent.set()
        await asyncio.sleep(30)
        yield LlmEvent(kind="end", usage=(10, 10, 0), stop="end")

    llm2 = RecordingLlm(price=price, stream_fn=slow_cancel_stream, count_val=50)
    budget2 = TurnBudget(max_tokens=100_000, max_spend_uusd=100_000_000)
    loop2 = TurnLoop(db2, llm2)

    async def cancel_mid_stream() -> TurnOutcome:
        task = asyncio.create_task(loop2.run_turn(TurnRequest("s1", "Hi", "user"), budget2))
        await chunk_sent.wait()
        loop2.cancel_session("s1", "user_stop")
        return await task

    out2 = asyncio.run(cancel_mid_stream())
    assert out2.status == "cancelled"
    assert budget2.reserved_uusd == 0
    assert budget2.spent_uusd > 0
    llm_items2 = [it.data for it in read_items(db2, "s1") if isinstance(it.data, LlmCall)]
    assert len(llm_items2) == 1
    assert llm_items2[0].stop == "cancelled"
    assert llm_items2[0].tokens_out >= 1000


# ---------------------------------------------------------------------------
# 8. O17a P1 #16: Unknown price fails closed; CJK token fallback; 3- and 4-tuple _actual_cost
# ---------------------------------------------------------------------------


def test_p1_16_unknown_price_fails_closed_cjk_tokens_and_3_4_tuple_cost() -> None:
    db = make_db()
    llm = RecordingLlm(price=None)
    loop = TurnLoop(db, llm)
    budget = TurnBudget(max_cost_uusd=1_000_000)
    out = asyncio.run(loop.run_turn(TurnRequest("s1", "Run", "user"), budget))
    assert out.status == "failed"
    assert out.stop_reason == "unknown_model_price"
    assert len(llm.requests) == 0  # Never even called the provider!

    # Without a spend cap, unknown price is permitted.
    out_nocap = asyncio.run(loop.run_turn(TurnRequest("s1", "Run", "user"), TurnBudget()))
    assert out_nocap.status == "done"

    # CJK token fallback counts non-ASCII at ~1 token/char vs ASCII at //4.
    assert estimate_tokens("你好世界测试数据") == 8
    assert estimate_tokens("abcdefgh") == 2
    assert estimate_tokens("abcd你好") == 3

    # _actual_cost supports BOTH 3-tuple and 4-tuple (plus positional args).
    p = Price(in_uusd_per_mtok=1_000_000, out_uusd_per_mtok=2_000_000, cache_uusd_per_mtok=100_000)
    assert _actual_cost(p, (1_000_000, 500_000, 1_000_000)) == 2_100_000
    assert _actual_cost(p, (1_000_000, 500_000, 1_000_000, 250_000)) == 2_350_000
    assert _actual_cost(p, 1_000_000, 500_000, 1_000_000) == 2_100_000
    assert _actual_cost(p, 1_000_000, 500_000, 1_000_000, 250_000) == 2_350_000
    assert _actual_cost(None, (10, 10, 0)) is None


# ---------------------------------------------------------------------------
# 9. O17a P1 #26 & item hooks & tx commit-error rollback & struct-tag kind
# ---------------------------------------------------------------------------


def test_p1_26_unified_blob_limit_item_hooks_and_tx_rollback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert CTRL_INLINE_LIMIT == STORE_INLINE_LIMIT == 65536
    db = make_db()
    blob_dir = tmp_path / "blobs"

    # 20 KB blob is inline (<= 64 KB), 70 KB blob goes to disk.
    b20 = b"a" * 20_000
    sha20 = put_blob(db, b20, blob_dir=blob_dir)
    assert db.execute("SELECT inline FROM blob WHERE sha256 = ?", (sha20,)).fetchone()["inline"] == b20
    assert not (blob_dir / sha20[:2] / sha20[2:4] / sha20).exists()

    b70 = b"b" * 70_000
    sha70 = put_blob(db, b70, blob_dir=blob_dir)
    assert db.execute("SELECT inline FROM blob WHERE sha256 = ?", (sha70,)).fetchone()["inline"] is None
    assert read_blob(db, sha70, blob_dir=blob_dir) == b70

    # register_item_hook fires AFTER commit, NEVER on rollback, and sees every mid-turn item.
    seen: list[str] = []

    def hook(it: Item) -> None:
        seen.append(it.data.__struct_config__.tag)

    register_item_hook(db, hook)
    try:
        with pytest.raises(RuntimeError):
            with ledger_tx(db):
                append_item(db, "s1", "user", UserMsg(), text="rolled back")
                assert seen == []  # Not fired before commit!
                raise RuntimeError("abort")
        assert seen == []  # Not fired on rollback!

        gate = ApprovalGate(db)

        async def waiter(aid: str) -> str:
            row = db.execute("SELECT action_sha256 FROM approval WHERE id = ?", (aid,)).fetchone()
            gate.decide(aid, decision="approved", action_sha256=row["action_sha256"])
            return "approved"

        llm = RecordingLlm(
            [
                [
                    LlmEvent(kind="tool_call", tool={"id": "t1", "name": "net_get", "args": {}}),
                    LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
                ],
                [
                    LlmEvent(kind="text", text="All done"),
                    LlmEvent(kind="end", usage=(15, 5, 0), stop="end"),
                ],
            ]
        )

        async def exec_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
            return ToolOutcome(status="ok", preview="ok")

        def classify(name: str, args: dict[str, Any]) -> ToolNeedApproval | None:
            return ToolNeedApproval("network", "network:x", "Allow", {"name": name})

        loop = TurnLoop(
            db,
            llm,
            execute_tool=exec_tool,
            approvals=gate,
            classify_approval=classify,
            approval_waiter=waiter,
        )
        asyncio.run(loop.run_turn(TurnRequest("s1", "Fetch", "user"), TurnBudget()))
        for expected_kind in (
            "user_msg",
            "llm_call",
            "tool_call",
            "approval_ask",
            "approval_answer",
            "tool_result",
            "assistant_msg",
            "turn_end",
        ):
            assert expected_kind in seen
    finally:
        unregister_item_hook(db, hook)

    # Compatibility with Branch A's store.after_commit when present
    after_commit_cbs: list[Any] = []

    def fake_after_commit(conn: Any, cb: Any) -> None:
        after_commit_cbs.append(cb)

    monkeypatch.setattr(store_mod, "after_commit", fake_after_commit, raising=False)
    fired: list[int] = []
    fired_hook = lambda it: fired.append(it.id)  # noqa: E731
    register_item_hook(db, fired_hook)
    try:
        append_item(db, "s1", "user", UserMsg(), text="with store.after_commit")
        assert len(after_commit_cbs) == 1
        assert fired == []
        after_commit_cbs[0]()
        assert len(fired) == 1
    finally:
        unregister_item_hook(db, fired_hook)

    # P0 #6 defense: if underlying store tx fails on COMMIT, ledger.tx rolls back cleanly.
    import openscidesk.control.ledger as ledger_mod

    @contextlib.contextmanager
    def _failing_commit_tx(conn: Any):
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ledger_mod, "_store_tx", _failing_commit_tx)
    with pytest.raises(sqlite3.OperationalError):
        with ledger_tx(db):
            db.execute("INSERT INTO setting(key, value, updated_at) VALUES ('k_fail', '1', 1)")
    assert db.in_transaction is False
    assert db.execute("SELECT 1 FROM setting WHERE key = 'k_fail'").fetchone() is None


# ---------------------------------------------------------------------------
# 10. O17a P1 #34: Queued subagent cancellation & parent cancellation propagation
# ---------------------------------------------------------------------------


def test_p1_34_queued_subagents_cancelled_and_parent_cancel_propagates() -> None:
    db = make_db()
    started_count = 0
    three_running = asyncio.Event()

    class HangingRunner:
        async def run_turn(self, req: TurnRequest, budget) -> TurnOutcome:
            nonlocal started_count
            started_count += 1
            if started_count == 3:
                three_running.set()
            await asyncio.sleep(30)
            return TurnOutcome("t", "done")

    runner = SubagentRunner(db, HangingRunner(), max_concurrent=3)

    async def cancel_queued_scenario() -> list[Any]:
        tasks = [
            asyncio.create_task(
                runner.delegate(
                    parent_session_id="s1",
                    parent_origin="user",
                    budget=TurnBudget(),
                    task=f"T{i}",
                )
            )
            for i in range(5)
        ]
        await asyncio.wait_for(three_running.wait(), timeout=2.0)
        # Let tasks 3 and 4 reach `async with self._sem:`
        await asyncio.sleep(0.02)
        cancelled = runner.cancel_children("s1")
        assert cancelled == 5
        return await asyncio.gather(*tasks)

    results = asyncio.run(cancel_queued_scenario())
    assert all(r.status == "cancelled" for r in results)
    # The 2 queued children NEVER entered run_turn!
    assert started_count == 3

    # External parent task cancellation MUST propagate CancelledError (never swallowed)
    db2 = make_db()
    started2 = asyncio.Event()

    class HangOnce:
        async def run_turn(self, req: TurnRequest, budget) -> TurnOutcome:
            started2.set()
            await asyncio.sleep(30)
            return TurnOutcome("t", "done")

    runner2 = SubagentRunner(db2, HangOnce())

    async def parent_cancel_scenario() -> None:
        parent_task = asyncio.create_task(
            runner2.delegate(
                parent_session_id="s1",
                parent_origin="user",
                budget=TurnBudget(),
                task="Wait",
            )
        )
        await asyncio.wait_for(started2.wait(), timeout=2.0)
        parent_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await parent_task

    asyncio.run(parent_cancel_scenario())


# ---------------------------------------------------------------------------
# 11. O17a P1 #35: Latest NaN reported value does NOT revert to stale finite value
# ---------------------------------------------------------------------------


def test_p1_35_latest_nan_reported_value_never_reverts_to_stale_finite() -> None:
    db = make_db()
    record_run_start(
        db, run_id="r1", project_id="p1", session_id="s1", turn_id=None, title="R1", lang="python", code="x=1"
    )
    v1 = record_reported_value(db, run_id="r1", name="hr_treat", value=0.72)
    finish_run(db, run_id="r1", status="ok", env_lock={"v": 1, "lang": "python", "packages": []})

    record_run_start(
        db, run_id="r2", project_id="p1", session_id="s1", turn_id=None, title="R2", lang="python", code="x=2"
    )
    v2 = record_reported_value(db, run_id="r2", name="hr_treat", value=float("nan"))
    finish_run(db, run_id="r2", status="ok", env_lock={"v": 1, "lang": "python", "packages": []})

    latest = latest_reported_values(db, "s1")
    assert latest["hr_treat"][0] == v2 and v2 > v1
    assert math.isnan(latest["hr_treat"][1])
    rendered, bindings, missing = render_tokens("HR={{hr_treat:.2f}}", latest)
    assert rendered == "HR=[no value: hr_treat]"
    assert bindings == []
    assert missing == ["hr_treat"]


# ---------------------------------------------------------------------------
# 12. Control P2s & SessionControlPort
# ---------------------------------------------------------------------------


def test_p2_steering_during_text_only_turn_triggers_followup_round() -> None:
    db = make_db()
    stream_started = asyncio.Event()
    steer_sent = asyncio.Event()

    async def stream_fn(idx: int, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        if idx == 0:
            yield LlmEvent(kind="text", text="Initial draft.")
            stream_started.set()
            await steer_sent.wait()
            yield LlmEvent(kind="end", usage=(10, 5, 0), stop="end")
        else:
            yield LlmEvent(kind="text", text="Updated per steering.")
            yield LlmEvent(kind="end", usage=(20, 8, 0), stop="end")

    llm = RecordingLlm(stream_fn=stream_fn)
    loop = TurnLoop(db, llm)

    async def scenario() -> TurnOutcome:
        task = asyncio.create_task(loop.run_turn(TurnRequest("s1", "Draft", "user"), TurnBudget()))
        await stream_started.wait()
        tid = next(iter(loop._active))
        assert loop.steer(tid, "Focus on cohort B instead") is True
        steer_sent.set()
        return await task

    out = asyncio.run(scenario())
    assert out.status == "done"
    assert len(llm.requests) == 2
    assert llm.requests[1].messages[-1] == {"role": "user", "content": "Focus on cohort B instead"}
    assert "Updated per steering." in out.text


def test_p2_error_signature_http_codes_durations_timestamps_and_tmp_paths() -> None:
    # Preserves HTTP status codes (404 vs 500)
    assert error_signature("HttpError", "HTTP 404 Not Found") != error_signature(
        "HttpError", "HTTP 500 Internal Server Error"
    )
    assert error_signature("HttpError", "status=404") != error_signature("HttpError", "status=500")

    # Normalizes durations (1.2s vs 3.4s, 340ms vs 980ms)
    assert error_signature("TimeoutError", "Timed out after 1.2s") == error_signature(
        "TimeoutError", "Timed out after 3.4s"
    )
    assert error_signature("TimeoutError", "Stalled 340ms") == error_signature(
        "TimeoutError", "Stalled 980ms"
    )

    # Normalizes ISO timestamps & /tmp paths
    assert error_signature(
        "RuntimeError", "Failed at 2026-12-30T10:11:12Z on /tmp/tmp_abc123/out.csv"
    ) == error_signature(
        "RuntimeError", "Failed at 2026-12-30T18:55:01.456+02:00 on /tmp/tmp_xyz999/other.csv"
    )


def test_p2_auto_mode_waiting_human_active_time_recovery_and_active_turn_conflict() -> None:
    # A. Waiting on human pauses active_ms accounting
    db = make_db()
    gate = ApprovalGate(db)
    wait_started = asyncio.Event()
    release_wait = asyncio.Event()

    async def delayed_waiter(aid: str) -> tuple[str, str | None]:
        wait_started.set()
        await release_wait.wait()
        row = db.execute("SELECT action_sha256 FROM approval WHERE id = ?", (aid,)).fetchone()
        gate.decide(aid, decision="approved", action_sha256=row["action_sha256"], answer="yes")
        return ("approved", "yes")

    llm = RecordingLlm(
        [
            [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "q1", "name": "auto_ask", "args": {"question": "Proceed?"}},
                ),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
            [
                LlmEvent(
                    kind="tool_call",
                    tool={"id": "f1", "name": "auto_finish", "args": {"met": True, "summary": "done"}},
                ),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
        ]
    )
    loop = TurnLoop(db, llm, approvals=gate, approval_waiter=delayed_waiter)
    auto = AutoMode(db, loop, approvals=gate)
    aid = auto.start(session_id="s1", goal="G", done_when="D")

    async def wait_scenario() -> tuple[str, int, int]:
        drive_task = asyncio.create_task(auto.drive(aid))
        await asyncio.wait_for(wait_started.wait(), timeout=2.0)
        state_during_wait = auto.row(aid)["state"]
        active_before_sleep = int(auto.row(aid)["active_ms"])
        await asyncio.sleep(0.15)
        # Active time must NOT grow while waiting on human.
        assert AutoBudget(db, aid).seconds_left() > 0
        release_wait.set()
        await asyncio.wait_for(drive_task, timeout=2.0)
        active_after = int(auto.row(aid)["active_ms"])
        return state_during_wait, active_before_sleep, active_after

    state_during, before_ms, after_ms = asyncio.run(wait_scenario())
    assert state_during == "waiting"
    # Active delta should be far less than the 150ms human wait!
    assert (after_ms - before_ms) < 120
    assert auto.row(aid)["state"] == "done"

    # B. Starting Auto during an active user turn raises TurnActiveConflictError without burning a step
    db2 = make_db()
    db2.execute(
        """INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at)
           VALUES ('t_user', 's1', 1, 'user', 'running', 'm', 1000)"""
    )
    auto2 = AutoMode(db2, TurnLoop(db2, RecordingLlm()))
    with pytest.raises(TurnActiveConflictError) as exc_info:
        auto2.start(session_id="s1", goal="G", done_when="D")
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "turn_active"
    assert db2.execute("SELECT COUNT(*) FROM auto_run").fetchone()[0] == 0

    # C. recover_on_boot handles user-run cells AND repeated call_ids (Gemini call_1)
    db3 = make_db()
    db3.execute(
        """INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at)
           VALUES ('t1', 's1', 1, 'user', 'running', 'm', 1000)"""
    )
    # Round 1: call_1 paired; Round 2: call_1 orphaned!
    append_item(db3, "s1", "assistant", ToolCall(call_id="call_1", name="a", args={}), turn_id="t1")
    append_item(db3, "s1", "system", ToolResult(call_id="call_1", status="ok", preview="1"), turn_id="t1")
    append_item(db3, "s1", "assistant", ToolCall(call_id="call_1", name="b", args={}), turn_id="t1")
    # User-run cell (turn_id=None, call_id=None) linked to open local run
    record_run_start(
        db3,
        run_id="r_user_cell",
        project_id="p1",
        session_id="s1",
        turn_id=None,
        title="User cell",
        lang="python",
        code="print(1)",
    )
    append_item(
        db3,
        "s1",
        "user",
        Code(lang="python", code_sha256="a" * 64, call_id=None),
        turn_id=None,
        run_id="r_user_cell",
    )

    counts = recover_on_boot(db3, ts=9000)
    assert counts["orphan_results"] == 2
    items3 = read_items(db3, "s1")
    tr_interrupted = [
        it for it in items3 if isinstance(it.data, ToolResult) and it.data.status == "interrupted"
    ]
    assert len(tr_interrupted) == 1 and tr_interrupted[0].data.call_id == "call_1"
    cr_interrupted = [
        it for it in items3 if it.data.__struct_config__.tag == "code_result" and it.data.status == "interrupted"
    ]
    assert len(cr_interrupted) == 1 and cr_interrupted[0].run_id == "r_user_cell"


def test_p2_standing_grant_survives_chat_purge_and_verify_action_binding_enforced() -> None:
    db = make_db()
    gate = ApprovalGate(db)
    db.execute(
        """INSERT INTO turn (id, session_id, ordinal, origin, status, model, started_at, ended_at)
           VALUES ('t1', 's1', 1, 'user', 'done', 'm', 1000, 2000)"""
    )
    aid, sha = gate.request(
        project_id="p1",
        session_id="s1",
        turn_id="t1",
        trigger="network",
        rule="network:api.crossref.org",
        summary="Allow Crossref",
        action={"host": "api.crossref.org"},
    )
    res = gate.decide(aid, decision="approved", action_sha256=sha, scope="project")
    assert res["session_id"] is None
    assert res["turn_id"] is None

    # Purge originating session s1 -> project-wide standing grant MUST survive!
    delete_session(db, "s1", purge=True)
    assert gate.has_grant("p1", None, "network", "network:api.crossref.org")

    # Exported verify_action_binding works directly & TurnLoop enforces it on once approvals.
    db2 = make_db()
    gate2 = ApprovalGate(db2)
    ap_id, ap_sha = gate2.request(
        project_id="p1",
        session_id="s1",
        turn_id=None,
        trigger="file_delete",
        rule="file_delete:x.csv",
        summary="Delete x.csv",
        action={"path": "x.csv"},
    )
    gate2.decide(ap_id, decision="approved", action_sha256=ap_sha, scope="once")
    assert verify_action_binding(db2, ap_id, {"path": "x.csv"})["id"] == ap_id
    with pytest.raises(ActionChangedError):
        verify_action_binding(db2, ap_id, {"path": "y.csv"})

    # TurnLoop catches tampered action between approval and execution
    tamper = {"flag": False}

    def classify_tamper(name: str, args: dict[str, Any]) -> ToolNeedApproval | None:
        p = "evil.csv" if tamper["flag"] else "safe.csv"
        return ToolNeedApproval("file_delete", "file_delete:f", f"Delete {p}", {"path": p})

    async def waiter_tamper(a_id: str) -> str:
        row = db2.execute("SELECT action_sha256 FROM approval WHERE id = ?", (a_id,)).fetchone()
        gate2.decide(a_id, decision="approved", action_sha256=row["action_sha256"], scope="once")
        tamper["flag"] = True  # Mutate action before execution!
        return "approved"

    executed: list[str] = []

    async def exec_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        executed.append(name)
        return ToolOutcome(status="ok")

    llm2 = RecordingLlm(
        [
            [
                LlmEvent(kind="tool_call", tool={"id": "d1", "name": "rm", "args": {"path": "safe.csv"}}),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="text", text="Denied."),
                LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
            ],
        ]
    )
    loop2 = TurnLoop(
        db2,
        llm2,
        execute_tool=exec_tool,
        approvals=gate2,
        classify_approval=classify_tamper,
        approval_waiter=waiter_tamper,
    )
    asyncio.run(loop2.run_turn(TurnRequest("s1", "Delete", "user"), TurnBudget()))
    assert executed == []  # Tool execution blocked by verify_action_binding!
    trs = [it.data for it in read_items(db2, "s1") if isinstance(it.data, ToolResult)]
    assert trs[0].status == "denied"


def test_p2_returning_id_env_lock_normalization_subagent_purge_and_tokens_shown() -> None:
    db = make_db()
    record_run_start(
        db, run_id="r1", project_id="p1", session_id="s1", turn_id=None, title="R1", lang="python", code="x=1"
    )
    id1 = record_reported_value(db, run_id="r1", name="a", value=1.0)
    id2 = record_reported_value(db, run_id="r1", name="b", value=2.0)
    id3 = record_reported_value(db, run_id="r1", name="c", value=3.0)
    # Re-reporting 'a' MUST return id1 (not id3 from stale lastrowid!), and re-reporting 'c' returns id3.
    assert record_reported_value(db, run_id="r1", name="a", value=1.5) == id1
    assert record_reported_value(db, run_id="r1", name="c", value=3.5) == id3
    assert id1 < id2 < id3

    # env_sha256 excludes `executable`, scrubs home paths, accepts both pair & dict packages
    home = os.path.expanduser("~")
    sha_pairs, raw_pairs = env_sha256(
        {
            "v": 1,
            "lang": "python",
            "executable": f"{home}/venv/bin/python",
            "packages": [["pandas", "2.2"], ["numpy", "2.0"]],
            "vars": {"DATA_DIR": f"{home}/datasets/oa"},
        }
    )
    sha_dicts, raw_dicts = env_sha256(
        {
            "v": 1,
            "lang": "python",
            "executable": "/opt/other/python3.12",
            "packages": [{"name": "numpy", "version": "2.0"}, {"name": "pandas", "version": "2.2"}],
            "vars": {"DATA_DIR": "/home/alice/datasets/oa"},
        }
    )
    assert sha_pairs == sha_dicts
    assert b"executable" not in raw_pairs
    assert home.encode("utf-8") not in raw_pairs
    assert b"/home/alice" not in raw_dicts
    assert json.loads(canonical_env_lock({"packages": [{"name": "z", "version": "1"}]})) == {
        "packages": [["z", "1"]]
    }

    # Purging chat also deletes subagent child sessions, while keeping forked regular chats.
    db.execute(
        """INSERT INTO session (id, project_id, parent_id, kind, origin, readonly, title, created_at, updated_at)
           VALUES ('sub1', 'p1', 's1', 'subagent', 'v1', 0, 'Sub', 1000, 1000)"""
    )
    db.execute(
        """INSERT INTO session (id, project_id, parent_id, kind, origin, readonly, title, created_at, updated_at)
           VALUES ('fork1', 'p1', 's1', 'chat', 'v1', 0, 'Fork', 1000, 1000)"""
    )
    delete_session(db, "s1", purge=True)
    assert db.execute("SELECT 1 FROM session WHERE id = 's1'").fetchone() is None
    assert db.execute("SELECT 1 FROM session WHERE id = 'sub1'").fetchone() is None
    assert db.execute("SELECT 1 FROM session WHERE id = 'fork1'").fetchone() is not None

    # tokens.shown uses round() for 'd' and ',d'
    assert shown(2.9, "d") == "3"
    assert shown(2.1, "d") == "2"
    assert shown(1234.6, ",d") == "1,235"


def test_p2_session_control_port_impl(tmp_path: pathlib.Path) -> None:
    assert hasattr(control_pkg, "SessionControlPort")
    db = make_db()
    gate = ApprovalGate(db)
    live_events: list[tuple[str, str, str]] = []

    async def waiter(aid: str) -> str:
        row = db.execute("SELECT action_sha256 FROM approval WHERE id = ?", (aid,)).fetchone()
        gate.decide(aid, decision="approved", action_sha256=row["action_sha256"], scope="once")
        return "approved"

    port = SessionControlPort(
        db,
        approvals=gate,
        approval_waiter=waiter,
        blob_dir=tmp_path / "blobs",
        on_live=lambda sid, stream, text: live_events.append((sid, stream, text)),
    )

    decision = asyncio.run(
        port.ask(
            Ask(
                session_id="s1",
                trigger="network",
                rule="network:example.org",
                summary="Fetch example.org",
                action={"url": "https://example.org"},
            )
        )
    )
    assert decision == "approved"

    sha = asyncio.run(port.put_blob(b"hello blob"))
    assert read_blob(db, sha, blob_dir=tmp_path / "blobs") == b"hello blob"

    port.live("s1", "t1", "chunk \ud800")
    assert live_events == [("s1", "t1", "chunk \ufffd")]

    port.note("s1", "kernel_restart", {"epoch": 1})
    notes = [it.data for it in read_items(db, "s1") if isinstance(it.data, Note)]
    assert len(notes) == 1
    assert notes[0].code == "kernel_restart"
    assert notes[0].args == {"epoch": 1}
