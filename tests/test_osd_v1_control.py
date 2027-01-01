"""Tests for OpenSciDesk v1.0 control plane (O16 §2.1-2.6, §4.2-4.3)."""

from __future__ import annotations

import asyncio
import math
import pathlib
import sqlite3
import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from openscidesk.control.approvals import (
    ALWAYS_ASK_TRIGGERS,
    GRANTABLE_TRIGGERS,
    ActionChangedError,
    ApprovalError,
    ApprovalGate,
    action_hash,
)
from openscidesk.control.auto_mode import (
    AutoBudget,
    AutoMode,
    error_signature,
    guard,
    recover_on_boot,
)
from openscidesk.control.events import Code, ToolCall, UserMsg
from openscidesk.control.ledger import (
    append_item,
    build_compaction_item,
    code_sha256,
    compute_result_digest,
    delete_session,
    env_sha256,
    finish_run,
    latest_reported_values,
    put_blob,
    read_blob,
    read_items,
    record_reported_value,
    record_run_start,
    redact_run,
    session_evidence,
)
from openscidesk.control.subagents import (
    FORBIDDEN_SUBAGENT_TOOLS,
    NestingNotAllowedError,
    SubagentRunner,
)
from openscidesk.control.turns import (
    Finish,
    Stop,
    ToolNeedApproval,
    ToolOutcome,
    TurnBudget,
    TurnLoop,
    TurnOutcome,
    TurnRequest,
)
from openscidesk.runtime.ports import LlmEvent, LlmRequest, Price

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


class FakeTurnRunner:
    def __init__(self, outcomes: list[TurnOutcome] | None = None, fn=None) -> None:
        self.outcomes = list(outcomes or [])
        self.fn = fn
        self.requests: list[TurnRequest] = []

    async def run_turn(self, req: TurnRequest, budget) -> TurnOutcome:
        self.requests.append(req)
        if self.fn is not None:
            return await self.fn(req, budget)
        return self.outcomes.pop(0)


class FakeLlm:
    def __init__(
        self,
        rounds: list[list[LlmEvent]],
        *,
        price: Price | None = Price(1_000_000, 2_000_000, 100_000),
        delay_s: float = 0.0,
    ) -> None:
        self.rounds = list(rounds)
        self._price = price
        self.delay_s = delay_s
        self.calls = 0

    async def stream(self, req: LlmRequest) -> AsyncIterator[LlmEvent]:
        events = self.rounds[self.calls] if self.calls < len(self.rounds) else [
            LlmEvent(kind="text", text="done"),
            LlmEvent(kind="end", usage=(10, 5, 0), stop="end"),
        ]
        self.calls += 1
        for ev in events:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            yield ev

    async def json(self, req: LlmRequest, schema: Any) -> tuple[bytes, LlmEvent]:
        return b"{}", LlmEvent(kind="end", usage=(10, 5, 0), stop="end")

    def count(self, req: LlmRequest) -> int:
        return 100

    def price(self, model: str) -> Price | None:
        return self._price

    async def models(self, provider: str) -> list[str]:
        return ["fake-model"]


# ---------------------------------------------------------------------------
# FSM transitions (every row of O16 §2.1)
# ---------------------------------------------------------------------------


def test_auto_mode_fsm_all_transitions() -> None:
    db = make_db()
    runner = FakeTurnRunner()
    auto = AutoMode(db, runner)

    # (new) -> running
    aid = auto.start(session_id="s1", goal="Test goal", done_when="Done")
    assert auto.row(aid)["state"] == "running"

    # running -> waiting (trigger name)
    assert auto.wait(aid, "file_delete")
    assert auto.row(aid)["state"] == "waiting"
    assert auto.row(aid)["reason"] == "file_delete"

    # waiting -> running (user decides)
    assert auto.answered(aid)
    assert auto.row(aid)["state"] == "running"

    # running -> paused (guard)
    assert auto.to(aid, "paused", "budget_steps")
    assert auto.row(aid)["state"] == "paused"
    assert auto.row(aid)["reason"] == "budget_steps"

    # Late answer MUST NOT restart a paused run!
    assert not auto.answered(aid)
    assert auto.row(aid)["state"] == "paused"

    # paused -> running (resume)
    assert auto.resume(aid)
    assert auto.row(aid)["state"] == "running"

    # running -> paused (user)
    assert auto.pause(aid)
    assert auto.row(aid)["state"] == "paused"
    assert auto.row(aid)["reason"] == "user"

    # paused -> running -> waiting -> paused (user)
    assert auto.resume(aid)
    assert auto.wait(aid, "question")
    assert auto.pause(aid)
    assert auto.row(aid)["state"] == "paused"
    assert auto.row(aid)["reason"] == "user"

    # paused -> running -> done (met / not_met / _with_findings)
    assert auto.resume(aid)
    assert auto.to(aid, "done", "met_with_findings")
    assert auto.row(aid)["state"] == "done"
    assert auto.row(aid)["ended_at"] is not None
    # Terminal state rejects further transitions.
    assert not auto.to(aid, "running")
    assert not auto.cancel(aid)

    # SQLite trigger rejects illegal state jumps directly (done->running, waiting->done).
    with pytest.raises(sqlite3.IntegrityError, match="illegal auto_run transition"):
        db.execute("UPDATE auto_run SET state = 'running', ended_at = NULL WHERE id = ?", (aid,))
    aid2 = auto.start(session_id="s1", goal="G2", done_when="D2")
    assert auto.wait(aid2, "network")
    with pytest.raises(sqlite3.IntegrityError, match="illegal auto_run transition"):
        db.execute("UPDATE auto_run SET state = 'done', ended_at = 2000 WHERE id = ?", (aid2,))

    # Cancel from waiting, paused, running
    assert auto.cancel(aid2)
    assert auto.row(aid2)["state"] == "cancelled"
    assert auto.row(aid2)["reason"] == "user"

    aid3 = auto.start(session_id="s1", goal="G3", done_when="D3")
    assert auto.pause(aid3)
    assert auto.cancel(aid3)
    assert auto.row(aid3)["state"] == "cancelled"

    aid4 = auto.start(session_id="s1", goal="G4", done_when="D4")
    assert auto.cancel(aid4)
    assert auto.row(aid4)["state"] == "cancelled"

    # Verify AutoState items were emitted atomically for transitions.
    items = read_items(db, "s1", limit=200)
    auto_states = [it.data for it in items if it.data.__struct_config__.tag == "auto_state"]
    assert any(st.old is None and st.new == "running" for st in auto_states)
    assert any(st.new == "done" and st.reason == "met_with_findings" for st in auto_states)


def test_auto_mode_requires_sandbox_consent_when_unenforced() -> None:
    db = make_db()
    auto = AutoMode(db, FakeTurnRunner(), isolation_level=lambda: "partial")
    with pytest.raises(Stop, match="sandbox_required"):
        auto.start(session_id="s1", goal="G", done_when="D")
    aid = auto.start(session_id="s1", goal="G", done_when="D", accept_no_sandbox=True)
    assert auto.row(aid)["state"] == "running"


def test_auto_mode_guards_and_error_signature() -> None:
    base = {
        "steps": 0,
        "max_steps": 20,
        "tokens": 0,
        "max_tokens": 1000,
        "active_ms": 0,
        "max_active_ms": 60_000,
        "max_spend_uusd": 1000,
        "spent_uusd": 0,
        "same_error": 0,
        "max_same_error": 3,
        "no_progress": 0,
        "max_no_progress": 3,
        "over_unverified": 0,
    }
    assert guard(base) is None
    assert guard({**base, "steps": 20}) == "budget_steps"
    assert guard({**base, "tokens": 1000}) == "budget_tokens"
    assert guard({**base, "active_ms": 60_000}) == "budget_time"
    assert guard({**base, "spent_uusd": 1000}) == "budget_spend"
    assert guard({**base, "max_spend_uusd": None, "spent_uusd": 9999}) is None
    assert guard({**base, "same_error": 3}) == "same_error"
    assert guard({**base, "no_progress": 3}) == "no_progress"
    assert guard({**base, "over_unverified": 2}) == "unverified_claims"

    # Volatile addresses, paths, and numbers normalize to the same signature.
    s1 = error_signature("FileNotFoundError", "No file /tmp/run1/data.csv at 0x7ff1 line 12")
    s2 = error_signature("FileNotFoundError", "No file /var/run2/other.csv at 0xdead line 99")
    assert s1 == s2


def test_auto_mode_drive_guards_finish_and_resume_409() -> None:
    db = make_db()
    # 1. Identical-error breaker pauses after 3 consecutive matching errors.
    sig = error_signature("ValueError", "bad input 1")
    runner = FakeTurnRunner(
        [
            TurnOutcome("t1", "done", errors=(sig,), evidence=frozenset({"e1"})),
            TurnOutcome("t2", "done", errors=(sig,), evidence=frozenset({"e2"})),
            TurnOutcome("t3", "done", errors=(sig,), evidence=frozenset({"e3"})),
        ]
    )
    auto = AutoMode(db, runner)
    aid = auto.start(session_id="s1", goal="G", done_when="D", max_steps=10)
    asyncio.run(auto.drive(aid))
    assert auto.row(aid)["state"] == "paused"
    assert auto.row(aid)["reason"] == "same_error"

    # Resume resets breakers and continues to auto_finish(met=True).
    runner.outcomes.append(
        TurnOutcome(
            "t4",
            "done",
            evidence=frozenset({"e4"}),
            finish=Finish(met=True, summary="All good", open_findings=0),
        )
    )
    assert auto.resume(aid)
    asyncio.run(auto.drive(aid))
    assert auto.row(aid)["state"] == "done"
    assert auto.row(aid)["reason"] == "met"

    # 2. Budget steps stop refuses resume until cap is raised.
    runner2 = FakeTurnRunner([TurnOutcome("t5", "done", evidence=frozenset({"x"}))])
    auto2 = AutoMode(db, runner2)
    aid2 = auto2.start(session_id="s1", goal="G2", done_when="D2", max_steps=1)
    asyncio.run(auto2.drive(aid2))
    assert auto2.row(aid2)["state"] == "paused"
    assert auto2.row(aid2)["reason"] == "budget_steps"
    with pytest.raises(Stop, match="budget_steps"):
        auto2.resume(aid2)
    assert auto2.resume(aid2, max_steps=3)
    assert auto2.row(aid2)["state"] == "running"
    auto2.cancel(aid2)

    # 3. Unverified claims breaker fires on 2nd consecutive step over max_unverified.
    runner3 = FakeTurnRunner(
        [
            TurnOutcome("u1", "done", evidence=frozenset({"a"}), unverified=("c1", "c2")),
            TurnOutcome("u2", "done", evidence=frozenset({"b"}), unverified=("c3", "c4")),
        ]
    )
    auto3 = AutoMode(db, runner3)
    aid3 = auto3.start(session_id="s1", goal="G3", done_when="D3", max_unverified=1)
    asyncio.run(auto3.drive(aid3))
    assert auto3.row(aid3)["state"] == "paused"
    assert auto3.row(aid3)["reason"] == "unverified_claims"
    auto3.cancel(aid3)

    # 4. Internal exception pauses with internal_error:<Type>.
    async def boom(req, budget):
        raise RuntimeError("kaboom")

    auto4 = AutoMode(db, FakeTurnRunner(fn=boom))
    aid4 = auto4.start(session_id="s1", goal="G4", done_when="D4")
    with pytest.raises(RuntimeError, match="kaboom"):
        asyncio.run(auto4.drive(aid4))
    assert auto4.row(aid4)["state"] == "paused"
    assert auto4.row(aid4)["reason"] == "internal_error:RuntimeError"


def test_auto_budget_atomic_spend_cap() -> None:
    db = make_db()
    auto = AutoMode(db, FakeTurnRunner())
    # $1.00 cap = 1_000_000 micro-USD
    aid = auto.start(session_id="s1", goal="Cap", done_when="Done", max_spend_uusd=1_000_000)
    budget = AutoBudget(db, aid)
    budget.reserve(400_000, 100)
    budget.reserve(400_000, 100)
    with pytest.raises(Stop, match="budget_spend"):
        budget.reserve(300_000, 100)
    budget.settle(400_000, 350_000, 50)
    budget.settle(400_000, 350_000, 50)
    row = auto.row(aid)
    assert row["spent_uusd"] == 700_000
    assert row["reserved_uusd"] == 0
    budget.reserve(260_000, 100)
    budget.settle(260_000, 260_000, 10)
    assert auto.row(aid)["spent_uusd"] == 960_000


# ---------------------------------------------------------------------------
# Approvals (O16 §2.4)
# ---------------------------------------------------------------------------


def test_approvals_hash_binding_and_scopes() -> None:
    db = make_db()
    gate = ApprovalGate(db)

    # Exact argument hash binding: tampered action triggers HTTP 409 action_changed.
    action = {"path": "data/cohort.csv", "op": "delete"}
    aid, digest = gate.request(
        project_id="p1",
        session_id="s1",
        turn_id=None,
        trigger="file_delete",
        rule="file_delete:data/cohort.csv",
        summary="Delete data/cohort.csv",
        action=action,
    )
    tampered = action_hash({"path": "data/other.csv", "op": "delete"})
    with pytest.raises(ActionChangedError) as exc_info:
        gate.decide(aid, decision="approved", action_sha256=tampered)
    assert exc_info.value.code == "action_changed"
    assert exc_info.value.status_code == 409
    assert gate.list_approvals(status="pending")[0]["id"] == aid

    # Standing grant rejected on always-ask triggers.
    for trig in ALWAYS_ASK_TRIGGERS:
        ap_id, ap_sha = gate.request(
            project_id="p1",
            session_id="s1",
            turn_id=None,
            trigger=trig,
            rule=f"{trig}:r",
            summary=f"Need {trig}",
            action={"t": trig},
        )
        with pytest.raises(ApprovalError) as err:
            gate.decide(ap_id, decision="approved", action_sha256=ap_sha, scope="project")
        assert err.value.code == "scope_not_allowed"
        gate.decide(ap_id, decision="approved", action_sha256=ap_sha, scope="once")
        assert not gate.has_grant("p1", "s1", trig, f"{trig}:r")

    # Approve original file_delete with exact hash, then verify execution binding.
    gate.decide(aid, decision="approved", action_sha256=digest)
    gate.verify_action_binding(aid, action)
    with pytest.raises(ActionChangedError):
        gate.verify_action_binding(aid, {"path": "data/other.csv", "op": "delete"})

    # Standing grants work for network/install/tool; scope='project' sets session_id=NULL.
    for trig in GRANTABLE_TRIGGERS:
        ap_id, ap_sha = gate.request(
            project_id="p1",
            session_id="s1",
            turn_id=None,
            trigger=trig,
            rule=f"{trig}:example",
            summary=f"Allow {trig}",
            action={"t": trig},
        )
        res = gate.decide(ap_id, decision="approved", action_sha256=ap_sha, scope="project")
        assert res["session_id"] is None
        assert res["scope"] == "project"
        assert gate.has_grant("p1", "s1", trig, f"{trig}:example")
        assert gate.has_grant("p1", None, trig, f"{trig}:example")
        assert not gate.requires_approval(
            project_id="p1", session_id="s1", trigger=trig, rule=f"{trig}:example"
        )
        assert gate.revoke_grant(ap_id)
        assert not gate.has_grant("p1", "s1", trig, f"{trig}:example")


# ---------------------------------------------------------------------------
# Ledger & Crash recovery (O16 §2.1-2.2, §4.2-4.3)
# ---------------------------------------------------------------------------


def test_ledger_hashing_blobs_redaction_and_survival(tmp_path: pathlib.Path) -> None:
    db = make_db()
    blob_dir = tmp_path / "blobs"

    # Canonical env hash excludes volatile keys and sorts packages.
    s1, _ = env_sha256(
        {"v": 1, "lang": "python", "packages": [["pandas", "2.2"], ["numpy", "2.0"]], "host": "a", "user": "u1"}
    )
    s2, _ = env_sha256(
        {"v": 1, "lang": "python", "packages": [["numpy", "2.0"], ["pandas", "2.2"]], "host": "b", "user": "u2"}
    )
    assert s1 == s2

    # Large blob (>64 KB) goes to disk, inline blob (<=64 KB) stays in SQLite.
    mid = b"m" * 20_000
    mid_sha = put_blob(db, mid, blob_dir=blob_dir)
    assert read_blob(db, mid_sha, blob_dir=blob_dir) == mid
    mid_row = db.execute("SELECT inline FROM blob WHERE sha256 = ?", (mid_sha,)).fetchone()
    assert mid_row["inline"] == mid

    big = b"x" * 70_000
    big_sha = put_blob(db, big, blob_dir=blob_dir)
    assert read_blob(db, big_sha, blob_dir=blob_dir) == big
    row = db.execute("SELECT inline FROM blob WHERE sha256 = ?", (big_sha,)).fetchone()
    assert row["inline"] is None

    # Full run lifecycle + reported value + NaN handling + result_digest.
    no1 = record_run_start(
        db,
        run_id="r1",
        project_id="p1",
        session_id="s1",
        turn_id=None,
        title="Fit Cox",
        lang="python",
        code="secret = 'MY_SECRET_TOKEN'\nprint(0.72)\n",
        env_lock={"v": 1, "lang": "python", "packages": [["numpy", "2.0"]]},
    )
    assert no1 == 1
    record_reported_value(db, run_id="r1", name="hr_treat", value=0.72, n=214)
    record_reported_value(db, run_id="r1", name="bad_val", value=float("nan"))
    digest = finish_run(db, run_id="r1", status="ok", output_bytes=b"MY_SECRET_TOKEN 0.72\n")
    expected_digest = compute_result_digest(
        "ok",
        put_blob(db, b"MY_SECRET_TOKEN 0.72\n"),
        [("hr_treat", repr(0.72)), ("bad_val", repr(float("nan")))],
    )
    assert digest == expected_digest
    latest = latest_reported_values(db, "s1")
    assert latest["hr_treat"][1] == pytest.approx(0.72)
    assert "bad_val" in latest and math.isnan(latest["bad_val"][1])

    # Redaction replaces secret in code & output blobs and obeys run_frozen trigger.
    redact_run(db, "r1", secret="MY_SECRET_TOKEN", blob_dir=blob_dir)
    r_row = db.execute("SELECT code_sha256, output_sha256, redacted_at FROM run WHERE id = 'r1'").fetchone()
    assert r_row["redacted_at"] is not None
    assert b"MY_SECRET_TOKEN" not in read_blob(db, r_row["code_sha256"], blob_dir=blob_dir)
    assert b"MY_SECRET_TOKEN" not in read_blob(db, r_row["output_sha256"], blob_dir=blob_dir)

    # Non-destructive compaction preserves earlier items.
    append_item(db, "s1", "user", UserMsg(), text="hello")
    comp = build_compaction_item(db, "s1", through_seq=1, summary="summary", keep_run_ids=["r1"])
    assert comp.seq == 2
    assert len(read_items(db, "s1")) == 2

    # Deleting/purging chat preserves ledger runs by default (session_id -> NULL).
    delete_session(db, "s1", purge=True, purge_ledger=False)
    assert db.execute("SELECT session_id FROM run WHERE id = 'r1'").fetchone()["session_id"] is None
    assert code_sha256("a") != code_sha256("b")


def test_recover_on_boot_pairs_orphans_and_marks_interrupted() -> None:
    db = make_db()
    auto = AutoMode(db, FakeTurnRunner())
    aid = auto.start(session_id="s1", goal="Recover", done_when="Done")
    db.execute(
        "UPDATE auto_run SET reserved_uusd = 250000, spent_uusd = 100000 WHERE id = ?", (aid,)
    )
    db.execute(
        """INSERT INTO turn (id, session_id, ordinal, origin, auto_run_id, step_no, status, model, started_at)
           VALUES ('t1', 's1', 1, 'auto', ?, 1, 'running', 'm', 1000)""",
        (aid,),
    )
    append_item(db, "s1", "assistant", ToolCall(call_id="c1", name="run", args={}), turn_id="t1")
    append_item(db, "s1", "assistant", Code(lang="python", code_sha256="a" * 64, call_id="c2"), turn_id="t1")
    record_run_start(
        db,
        run_id="r_open",
        project_id="p1",
        session_id="s1",
        turn_id="t1",
        title="Running",
        lang="python",
        code="x = 1",
    )
    gate = ApprovalGate(db)
    gate.request(
        project_id="p1",
        session_id="s1",
        turn_id="t1",
        trigger="network",
        rule="network:example.org",
        summary="Fetch",
        action={"url": "https://example.org"},
    )
    db.execute(
        """INSERT INTO review (id, session_id, turn_id, subject_sha256, cause, gate_status, gates, llm_status, created_at)
           VALUES ('rv1', 's1', 't1', 's', 'auto', 'pass', '[]', 'running', 1000)"""
    )

    counts = recover_on_boot(db, ts=5000)
    assert counts["orphan_results"] == 2
    assert counts["auto_runs"] == 1
    assert counts["runs"] == 1
    assert counts["approvals"] == 1
    assert counts["reviews"] == 1
    assert counts["turns"] == 1

    ar = auto.row(aid)
    assert ar["state"] == "paused"
    assert ar["reason"] == "recovered"
    assert ar["spent_uusd"] == 350_000
    assert ar["reserved_uusd"] == 0
    assert db.execute("SELECT status FROM turn WHERE id = 't1'").fetchone()["status"] == "interrupted"
    assert db.execute("SELECT status FROM run WHERE id = 'r_open'").fetchone()["status"] == "lost"
    assert db.execute("SELECT status FROM approval").fetchone()["status"] == "expired"
    assert db.execute("SELECT llm_status FROM review WHERE id = 'rv1'").fetchone()["llm_status"] == "error"

    items = read_items(db, "s1")
    results = [it.data for it in items if it.data.__struct_config__.tag in ("tool_result", "code_result")]
    assert {r.call_id: r.status for r in results} == {"c1": "interrupted", "c2": "interrupted"}


# ---------------------------------------------------------------------------
# Turn loop (O16 §2.5)
# ---------------------------------------------------------------------------


def test_turn_loop_cancel_pairs_tool_calls_and_settles_budget() -> None:
    db = make_db()
    llm = FakeLlm(
        [
            [
                LlmEvent(kind="text", text="starting"),
                LlmEvent(kind="tool_call", tool={"id": "c1", "name": "slow", "args": {}}),
                LlmEvent(kind="tool_call", tool={"id": "c2", "name": "slow", "args": {}}),
                LlmEvent(kind="end", usage=(100, 20, 0), stop="tool_use"),
            ]
        ]
    )

    started = asyncio.Event()

    async def slow_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        started.set()
        await asyncio.sleep(30)
        return ToolOutcome(status="ok", preview="never")

    loop = TurnLoop(db, llm, execute_tool=slow_tool)
    budget = TurnBudget(max_tokens=100_000, max_spend_uusd=100_000_000)

    async def scenario() -> TurnOutcome:
        task = asyncio.create_task(
            loop.run_turn(TurnRequest("s1", "Go", "user"), budget)
        )
        await started.wait()
        t0 = time.monotonic()
        assert loop.cancel_session("s1", "user_stop") == 1
        out = await task
        assert (time.monotonic() - t0) < 2.0
        return out

    out = asyncio.run(scenario())
    assert out.status == "cancelled"
    assert budget.reserved_uusd == 0
    assert budget.tokens == 120

    items = read_items(db, "s1")
    calls = [it.data.call_id for it in items if it.data.__struct_config__.tag == "tool_call"]
    results = [it.data for it in items if it.data.__struct_config__.tag == "tool_result"]
    assert sorted(calls) == sorted(r.call_id for r in results)
    assert all(r.status == "interrupted" for r in results)


def test_turn_loop_batch_approvals_and_auto_finish_3_attempts() -> None:
    db = make_db()
    gate = ApprovalGate(db)
    order: list[str] = []

    async def waiter(aid: str) -> str:
        order.append(f"wait:{aid}")
        row = db.execute("SELECT action_sha256 FROM approval WHERE id = ?", (aid,)).fetchone()
        gate.decide(aid, decision="approved", action_sha256=row["action_sha256"])
        return "approved"

    async def exec_tool(name: str, args: dict[str, Any], timeout_s: float) -> ToolOutcome:
        order.append(f"exec:{name}")
        return ToolOutcome(status="ok", preview=f"ran {name}")

    def classify(name: str, args: dict[str, Any]) -> ToolNeedApproval | None:
        if name.startswith("net_"):
            return ToolNeedApproval("network", f"network:{name}", f"Call {name}", {"name": name})
        return None

    llm = FakeLlm(
        [
            [
                LlmEvent(kind="tool_call", tool={"id": "a1", "name": "net_a", "args": {}}),
                LlmEvent(kind="tool_call", tool={"id": "a2", "name": "net_b", "args": {}}),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="tool_call", tool={"id": "f1", "name": "auto_finish", "args": {"met": True, "summary": "s"}}),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="tool_call", tool={"id": "f2", "name": "auto_finish", "args": {"met": True, "summary": "s"}}),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ],
            [
                LlmEvent(kind="tool_call", tool={"id": "f3", "name": "auto_finish", "args": {"met": True, "summary": "s"}}),
                LlmEvent(kind="end", usage=(10, 10, 0), stop="tool_use"),
            ],
        ]
    )

    async def review_fn(summary: str) -> list[str]:
        return ["G3: unverified claim"]

    loop = TurnLoop(
        db,
        llm,
        execute_tool=exec_tool,
        approvals=gate,
        classify_approval=classify,
        approval_waiter=waiter,
        review_fn=review_fn,
    )
    out = asyncio.run(
        loop.run_turn(
            TurnRequest("s1", "Run", "user", extra_tools=("auto_finish",)),
            TurnBudget(),
        )
    )
    # BOTH approvals waited before ANY tool executed.
    assert order[0].startswith("wait:") and order[1].startswith("wait:")
    assert order[2:] == ["exec:net_a", "exec:net_b"]
    # 3rd auto_finish accepted with open_findings counted.
    assert out.finish == Finish(met=True, summary="s", open_findings=1)
    assert out.status == "done"


# ---------------------------------------------------------------------------
# Subagents (O16 §2.6)
# ---------------------------------------------------------------------------


def test_subagents_max3_concurrency_shared_budget_no_nesting_and_cap() -> None:
    db = make_db()
    active = 0
    peak = 0
    seen_budgets: list[Any] = []
    seen_extra: list[tuple[str, ...]] = []
    seen_policies: list[str] = []

    async def fake_run(req: TurnRequest, budget) -> TurnOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        seen_budgets.append(budget)
        seen_extra.append(req.extra_tools)
        seen_policies.append(req.approval_policy)
        await asyncio.sleep(0.03)
        active -= 1
        return TurnOutcome(
            turn_id="sub_t",
            status="done",
            text="A" * 12_000,
            run_ids=("r1",),
            artifact_ids=("av1",),
        )

    runner = SubagentRunner(db, FakeTurnRunner(fn=fake_run))
    parent_budget = TurnBudget(max_tokens=50_000)

    async def run_all():
        return await asyncio.gather(
            *[
                runner.delegate(
                    parent_session_id="s1",
                    parent_origin="auto",
                    budget=parent_budget,
                    task=f"Task {i}",
                    extra_tools=("delegate", "auto_finish", "auto_ask", "search"),
                )
                for i in range(6)
            ]
        )

    results = asyncio.run(run_all())
    assert peak == 3
    assert all(b is parent_budget for b in seen_budgets)
    assert all(not (set(e) & FORBIDDEN_SUBAGENT_TOOLS) for e in seen_extra)
    assert all("search" in e for e in seen_extra)
    assert all(p == "deny_and_report" for p in seen_policies)
    assert all(r.truncated and len(r.summary) <= 8020 for r in results)
    assert all(r.run_ids == ("r1",) and r.artifact_ids == ("av1",) for r in results)

    # Zero nesting: both parent_origin='subagent' and child session kind='subagent' rejected.
    with pytest.raises(NestingNotAllowedError):
        asyncio.run(
            runner.delegate(
                parent_session_id="s1",
                parent_origin="subagent",
                budget=parent_budget,
                task="Nested",
            )
        )
    child_id = results[0].child_session_id
    with pytest.raises(NestingNotAllowedError):
        asyncio.run(
            runner.delegate(
                parent_session_id=child_id,
                parent_origin="auto",
                budget=parent_budget,
                task="Nested via session",
            )
        )


def test_subagent_failed_child_not_retried_and_parent_cancel() -> None:
    db = make_db()
    calls = 0

    async def fail_once(req: TurnRequest, budget) -> TurnOutcome:
        nonlocal calls
        calls += 1
        return TurnOutcome("t_f", "failed", stop_reason="boom")

    runner = SubagentRunner(db, FakeTurnRunner(fn=fail_once))
    res = asyncio.run(
        runner.delegate(
            parent_session_id="s1",
            parent_origin="user",
            budget=TurnBudget(),
            task="Fail cleanly",
        )
    )
    assert calls == 1
    assert res.status == "error"
    assert res.error == "boom"

    started = asyncio.Event()

    async def hang(req: TurnRequest, budget) -> TurnOutcome:
        started.set()
        await asyncio.sleep(30)
        return TurnOutcome("t_h", "done")

    runner2 = SubagentRunner(db, FakeTurnRunner(fn=hang))

    async def cancel_scenario():
        task = asyncio.create_task(
            runner2.delegate(
                parent_session_id="s1",
                parent_origin="user",
                budget=TurnBudget(),
                task="Hang",
            )
        )
        await started.wait()
        assert runner2.cancel_children("s1") == 1
        return await task

    cres = asyncio.run(cancel_scenario())
    assert cres.status == "cancelled"


def test_session_evidence_rebuild() -> None:
    db = make_db()
    append_item(
        db,
        "s1",
        "system",
        UserMsg(),
        text="hello",
    )
    record_run_start(
        db,
        run_id="r_ev",
        project_id="p1",
        session_id="s1",
        turn_id=None,
        title="Ev",
        lang="python",
        code="x = 1",
        env_lock={"v": 1, "lang": "python", "packages": []},
    )
    record_reported_value(db, run_id="r_ev", name="auc", value=0.91)
    finish_run(db, run_id="r_ev", status="ok", output_bytes=b"0.91")
    ev = session_evidence(db, "s1")
    assert "auc=0.91" in ev
    assert any(k.startswith("run:") for k in ev)
