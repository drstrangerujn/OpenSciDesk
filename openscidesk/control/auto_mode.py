"""openscidesk/control/auto_mode.py - Lean Native Research Auto Mode (O16 §2.1-2.3).

Drives ``turns.py`` directly; never calls a model, tool, or kernel itself.
"""

from __future__ import annotations

import json
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from openscidesk.store import DbConnection, DbRow

from openscidesk.control.approvals import ApprovalGate
from openscidesk.control.events import AutoState, CodeResult, ToolResult, TurnEnd
from openscidesk.control.ledger import (
    append_item,
    now_ms,
    session_evidence,
    tx,
)
from openscidesk.control.turns import (
    Budget,
    Finish,
    Stop,
    TurnOutcome,
    TurnRequest,
    TurnRunner,
    error_signature,
)
from openscidesk.runtime.ports import (
    EFFORT_LEVELS,
    SPEED_TIERS,
    EffortLevel,
    SpeedTier,
)

__all__ = [
    "AutoBudget",
    "AutoMode",
    "Budget",
    "DEFAULT_MAX_ACTIVE_MS",
    "DEFAULT_MAX_NO_PROGRESS",
    "DEFAULT_MAX_SAME_ERROR",
    "DEFAULT_MAX_SPEND_UUSD",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_MAX_TOKENS",
    "DEFAULT_MAX_UNVERIFIED",
    "Finish",
    "ORPHANS",
    "RECOVER",
    "Stop",
    "TICK",
    "TurnActiveConflictError",
    "TurnOutcome",
    "TurnRequest",
    "TurnRunner",
    "error_signature",
    "guard",
    "recover_on_boot",
    "step_prompt",
]


class TurnActiveConflictError(Stop):
    """Raised when starting or driving Auto Mode while another turn is active in the session."""

    def __init__(self, session_id: str, active_turn_id: str) -> None:
        self.session_id = session_id
        self.active_turn_id = active_turn_id
        self.code = "turn_active"
        self.status_code = 409
        super().__init__("turn_active")

DEFAULT_MAX_STEPS = 20
MAX_STEPS_LIMIT = 100
DEFAULT_MAX_TOKENS = 1_500_000
DEFAULT_MAX_ACTIVE_MS = 120 * 60_000
DEFAULT_MAX_SPEND_UUSD = 5_000_000
DEFAULT_MAX_SAME_ERROR = 3
DEFAULT_MAX_NO_PROGRESS = 3
DEFAULT_MAX_UNVERIFIED = 3

_CAP_KEYS = ("max_steps", "max_tokens", "max_active_ms", "max_spend_uusd")

TICK = (
    "active_ms = active_ms + CASE state WHEN 'running' THEN max(0, :now - heartbeat_at) ELSE 0 END,"
    " heartbeat_at = :now"
)

ORPHANS = """SELECT i.session_id, i.turn_id, i.kind, json_extract(i.data,'$.call_id') AS call_id FROM item i
  JOIN turn t ON t.id = i.turn_id AND t.status IN ('running','waiting')
  WHERE i.kind IN ('tool_call','code') AND NOT EXISTS (SELECT 1 FROM item r WHERE r.turn_id = i.turn_id
    AND r.kind IN ('tool_result','code_result') AND json_extract(r.data,'$.call_id') = json_extract(i.data,'$.call_id'))
  ORDER BY i.id"""

RECOVER = (
    """UPDATE auto_run SET state='paused', reason='recovered', spent_uusd=spent_uusd+reserved_uusd, reserved_uusd=0
       WHERE state IN ('running','waiting')""",
    "UPDATE run SET status='lost', ended_at=:now WHERE status IN ('queued','running') AND target='local'",
    "UPDATE approval SET status='expired', decided_at=:now WHERE status='pending'",
    "UPDATE review SET llm_status='error' WHERE llm_status='running'",
    "UPDATE turn SET status='interrupted', stop_reason='daemon_restart', ended_at=:now WHERE status IN ('running','waiting')",
)


def _get(row: Any, key: str) -> Any:
    return row[key]


def guard(r: Any) -> str | None:
    """Pure guard evaluation run before every step (O16 §2.2-2.3)."""
    if r["steps"] >= r["max_steps"]:
        return "budget_steps"
    if r["tokens"] >= r["max_tokens"]:
        return "budget_tokens"
    if r["active_ms"] >= r["max_active_ms"]:
        return "budget_time"
    if r["max_spend_uusd"] is not None and r["spent_uusd"] >= r["max_spend_uusd"]:
        return "budget_spend"
    if r["same_error"] >= r["max_same_error"]:
        return "same_error"
    if r["no_progress"] >= r["max_no_progress"]:
        return "no_progress"
    if r["over_unverified"] >= 2:
        return "unverified_claims"
    return None


class AutoBudget:
    """Atomic SQLite-backed budget shared across parallel subagents (O16 §2.2)."""

    def __init__(self, db: DbConnection, auto_id: str) -> None:
        self.db = db
        self.id = auto_id

    def _row(self) -> DbRow:
        row = self.db.execute(
            "SELECT * FROM auto_run WHERE id = ?", (self.id,)
        ).fetchone()
        if row is None:
            raise LookupError(f"auto_run not found: {self.id}")
        return row

    def reserve(self, worst_uusd: int, worst_tokens: int) -> None:
        now = now_ms()
        ok = self.db.execute(
            f"""UPDATE auto_run SET reserved_uusd = reserved_uusd + :w, {TICK}
                WHERE id = :id AND state = 'running' AND tokens + :t <= max_tokens
                  AND active_ms + max(0, :now - heartbeat_at) < max_active_ms
                  AND (max_spend_uusd IS NULL OR spent_uusd + reserved_uusd + :w <= max_spend_uusd)""",
            {"w": worst_uusd, "t": worst_tokens, "id": self.id, "now": now},
        ).rowcount
        if not ok:
            r = self._row()
            if r["state"] != "running":
                raise Stop(r["reason"] or r["state"])
            if r["tokens"] + worst_tokens > r["max_tokens"]:
                raise Stop("budget_tokens")
            if self.seconds_left() <= 0:
                raise Stop("budget_time")
            raise Stop("budget_spend")

    def settle(self, worst_uusd: int, actual_uusd: int, tokens: int) -> None:
        self.db.execute(
            f"""UPDATE auto_run SET reserved_uusd = max(0, reserved_uusd - :w),
                spent_uusd = spent_uusd + :a, tokens = tokens + :t, {TICK} WHERE id = :id""",
            {"w": worst_uusd, "a": actual_uusd, "t": tokens, "id": self.id, "now": now_ms()},
        )

    def check(self) -> None:
        r = self._row()
        if r["state"] != "running":
            raise Stop(r["reason"] or r["state"])
        if self.seconds_left() <= 0:
            raise Stop("budget_time")

    def has_spend_cap(self) -> bool:
        return self._row()["max_spend_uusd"] is not None

    def seconds_left(self) -> float:
        r = self._row()
        running_delta = (
            max(0, now_ms() - r["heartbeat_at"]) if r["state"] == "running" else 0
        )
        return max(
            0.0,
            (r["max_active_ms"] - r["active_ms"] - running_delta) / 1000.0,
        )


def step_prompt(r: Any, step: int, notices: list[str]) -> str:
    """Format the bounded step prompt handed to ``TurnLoop`` (O16 §2.2)."""
    usd = (
        "no known price"
        if r["max_spend_uusd"] is None
        else f"${(r['max_spend_uusd'] - r['spent_uusd']) / 1e6:.2f}"
    )
    return "\n".join(
        [
            f"[Auto Mode, step {step} of {r['max_steps']}]",
            f"Goal: {r['goal']}",
            f"Done when: {r['done_when']}",
            f"Left: {r['max_tokens'] - r['tokens']} tokens, {usd}, {(r['max_active_ms'] - r['active_ms']) // 60000} min.",
            *notices,
            "Do the one next step that moves the goal most. Run it and check its output before you stop.",
            "Report every number you will cite with osd.report() and write it as {{name:.2f}} in the text.",
            "Call auto_finish when 'Done when' is met, or when you can show it cannot be met.",
            "Call auto_ask when the decision belongs to the user.",
        ]
    )


def _find_orphan_items(
    db: DbConnection,
) -> list[tuple[int, str, str | None, str, str | None, str | None]]:
    """Find unpaired tool_call/code items across open turns AND user-run open cells.

    Handles:
    - Repeated ``call_id``s within a single turn (e.g. Gemini restarting at ``call_1``
      on each round) via ordered FIFO pairing per ``(turn_id, pair_kind, call_id)``.
    - User-run cells (``kind = 'code'`` with ``turn_id IS NULL`` or ``call_id IS NULL``)
      whose ``run_id`` belongs to an open local ``run`` (or has no matching ``code_result``).
    """
    orphans: list[tuple[int, str, str | None, str, str | None, str | None]] = []
    seen_item_ids: set[int] = set()

    # 1. Open-turn items paired sequentially in id order.
    turn_rows = db.execute(
        """SELECT i.id, i.session_id, i.turn_id, i.kind,
                  json_extract(i.data, '$.call_id') AS call_id, i.run_id
           FROM item i
           JOIN turn t ON t.id = i.turn_id AND t.status IN ('running', 'waiting')
           WHERE i.kind IN ('tool_call', 'tool_result', 'code', 'code_result')
           ORDER BY i.id ASC"""
    ).fetchall()
    open_calls: dict[
        tuple[str, str, str | None],
        list[tuple[int, str, str | None, str, str | None, str | None]],
    ] = {}
    for row in turn_rows:
        item_id = int(row[0])
        session_id = str(row[1])
        turn_id = str(row[2])
        kind = str(row[3])
        call_id = None if row[4] is None else str(row[4])
        run_id = None if row[5] is None else str(row[5])
        if kind == "tool_call":
            open_calls.setdefault((turn_id, "tool", call_id), []).append(
                (item_id, session_id, turn_id, kind, call_id, run_id)
            )
        elif kind == "tool_result":
            q = open_calls.get((turn_id, "tool", call_id))
            if q:
                q.pop(0)
        elif kind == "code":
            match_key = call_id if call_id is not None else (f"run:{run_id}" if run_id else None)
            open_calls.setdefault((turn_id, "code", match_key), []).append(
                (item_id, session_id, turn_id, kind, call_id, run_id)
            )
        elif kind == "code_result":
            match_key = call_id if call_id is not None else (f"run:{run_id}" if run_id else None)
            q = open_calls.get((turn_id, "code", match_key))
            if q:
                q.pop(0)

    for bucket in open_calls.values():
        for entry in bucket:
            if entry[0] not in seen_item_ids:
                seen_item_ids.add(entry[0])
                orphans.append(entry)

    # 2. User-run cells (turn_id IS NULL) or any code item tied to an open local run.
    user_code_rows = db.execute(
        """SELECT i.id, i.session_id, i.turn_id, i.kind,
                  json_extract(i.data, '$.call_id') AS call_id, i.run_id
           FROM item i
           JOIN run r ON r.id = i.run_id
           WHERE i.kind = 'code'
             AND r.status IN ('queued', 'running')
             AND r.target = 'local'
             AND NOT EXISTS (
               SELECT 1 FROM item cr
               WHERE cr.session_id = i.session_id
                 AND cr.kind = 'code_result'
                 AND cr.run_id = i.run_id
                 AND cr.id > i.id
             )
           ORDER BY i.id ASC"""
    ).fetchall()
    for row in user_code_rows:
        item_id = int(row[0])
        if item_id in seen_item_ids:
            continue
        seen_item_ids.add(item_id)
        orphans.append(
            (
                item_id,
                str(row[1]),
                None if row[2] is None else str(row[2]),
                str(row[3]),
                None if row[4] is None else str(row[4]),
                None if row[5] is None else str(row[5]),
            )
        )

    orphans.sort(key=lambda e: e[0])
    return orphans


def recover_on_boot(
    db: DbConnection, *, ts: int | None = None
) -> dict[str, int]:
    """Run crash recovery in one transaction before opening the API (O16 §2.1-2.2).

    Pairs every orphan ``tool_call``/``code`` (including user-run cells and repeated
    ``call_id``s within a turn) with an ``interrupted`` result, pauses open
    ``auto_run`` rows (folding reserved spend into spent), marks local open runs
    ``lost``, expires pending approvals, marks running reviews ``error``, and
    interrupts active turns. Nothing resumes by itself.
    """
    stamp = now_ms() if ts is None else ts
    counts = {
        "orphan_results": 0,
        "auto_runs": 0,
        "runs": 0,
        "approvals": 0,
        "reviews": 0,
        "turns": 0,
    }
    with tx(db):
        orphans = _find_orphan_items(db)
        for _item_id, session_id, turn_id, kind, call_id, run_id in orphans:
            if kind == "tool_call":
                append_item(
                    db,
                    session_id,
                    "system",
                    ToolResult(
                        call_id=str(call_id),
                        status="interrupted",
                        preview="Interrupted by daemon restart.",
                    ),
                    turn_id=turn_id,
                    ts=stamp,
                )
            else:
                append_item(
                    db,
                    session_id,
                    "system",
                    CodeResult(
                        status="interrupted",
                        ms=0,
                        call_id=None if call_id is None else str(call_id),
                        error="daemon_restart",
                    ),
                    turn_id=turn_id,
                    run_id=run_id,
                    ts=stamp,
                )
            counts["orphan_results"] += 1

        open_turns = db.execute(
            "SELECT id, session_id FROM turn WHERE status IN ('running', 'waiting')"
        ).fetchall()
        open_autos = db.execute(
            """SELECT id, session_id, state, steps, spent_uusd, reserved_uusd
               FROM auto_run WHERE state IN ('running', 'waiting')"""
        ).fetchall()

        params = {"now": stamp}
        counts["auto_runs"] = db.execute(RECOVER[0], params).rowcount
        counts["runs"] = db.execute(RECOVER[1], params).rowcount
        counts["approvals"] = db.execute(RECOVER[2], params).rowcount
        counts["reviews"] = db.execute(RECOVER[3], params).rowcount
        counts["turns"] = db.execute(RECOVER[4], params).rowcount

        for turn_id, session_id in open_turns:
            append_item(
                db,
                session_id,
                "system",
                TurnEnd(status="interrupted", stop_reason="daemon_restart"),
                turn_id=turn_id,
                ts=stamp,
            )
        for aid, session_id, old_state, steps, spent, reserved in open_autos:
            append_item(
                db,
                session_id,
                "system",
                AutoState(
                    auto_run_id=aid,
                    old=old_state,
                    new="paused",
                    reason="recovered",
                    step=int(steps),
                    spent_uusd=int(spent) + int(reserved),
                ),
                ts=stamp,
            )
    return counts


class AutoMode:
    """Lean Auto Mode FSM driving ``TurnRunner`` directly (O16 §2.1-2.2)."""

    def __init__(
        self,
        db: DbConnection,
        turns: TurnRunner,
        emit: Callable[..., Any] | None = None,
        *,
        approvals: ApprovalGate | None = None,
        isolation_level: Callable[[], str] | None = None,
        interrupt_cell: Callable[[str], None] | None = None,
        cancel_jobs: Callable[[str], list[str]] | None = None,
        on_approval_expired: Callable[[str], None] | None = None,
        review_fn: Any = None,
    ) -> None:
        self.db = db
        self.turns = turns
        self._emit = emit
        self.approvals = approvals or ApprovalGate(db)
        self._isolation_level = isolation_level
        self._interrupt_cell = interrupt_cell
        self._cancel_jobs = cancel_jobs
        self._on_approval_expired = on_approval_expired
        self._run_models: OrderedDict[str, str] = OrderedDict()
        self._run_options: OrderedDict[
            str, tuple[EffortLevel | None, bool | None, SpeedTier | None]
        ] = OrderedDict()
        # Wire human-wait pause/resume hooks onto TurnLoop when not already bound.
        if hasattr(turns, "on_wait_human") and getattr(turns, "on_wait_human") is None:
            setattr(turns, "on_wait_human", self._on_turn_wait_human)
        if hasattr(turns, "on_human_answered") and getattr(turns, "on_human_answered") is None:
            setattr(turns, "on_human_answered", self._on_turn_human_answered)
        if review_fn is not None and hasattr(turns, "review_fn") and getattr(turns, "review_fn") is None:
            setattr(turns, "review_fn", review_fn)

    def _on_turn_wait_human(
        self, _turn_id: str, auto_run_id: str | None, trigger: str
    ) -> None:
        if auto_run_id:
            self.wait(auto_run_id, trigger)

    def _on_turn_human_answered(
        self, _turn_id: str, auto_run_id: str | None
    ) -> None:
        if auto_run_id:
            self.answered(auto_run_id)

    def _emit_state(
        self,
        session_id: str,
        *,
        auto_run_id: str,
        old: str | None,
        new: str,
        reason: str | None = None,
        step: int = 0,
        spent_uusd: int = 0,
    ) -> None:
        if self._emit is not None:
            self._emit(
                session_id,
                auto_run_id=auto_run_id,
                old=old,
                new=new,
                reason=reason,
                step=step,
                spent_uusd=spent_uusd,
            )
            return
        append_item(
            self.db,
            session_id,
            "system",
            AutoState(
                auto_run_id=auto_run_id,
                old=old,
                new=new,
                reason=reason,
                step=step,
                spent_uusd=spent_uusd,
            ),
        )

    def row(self, auto_id: str) -> DbRow:
        r = self.db.execute(
            "SELECT * FROM auto_run WHERE id = ?", (auto_id,)
        ).fetchone()
        if r is None:
            raise LookupError(f"auto_run not found: {auto_id}")
        return r

    def start(
        self,
        *,
        session_id: str,
        goal: str,
        done_when: str,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        max_active_ms: int = DEFAULT_MAX_ACTIVE_MS,
        max_spend_uusd: int | None = DEFAULT_MAX_SPEND_UUSD,
        max_same_error: int = DEFAULT_MAX_SAME_ERROR,
        max_no_progress: int = DEFAULT_MAX_NO_PROGRESS,
        max_unverified: int = DEFAULT_MAX_UNVERIFIED,
        accept_no_sandbox: bool = False,
        auto_id: str | None = None,
        model: str | None = None,
        effort: EffortLevel | None = None,
        thinking: bool | None = None,
        speed: SpeedTier | None = None,
        ts: int | None = None,
    ) -> str:
        """Create and start a new bounded Auto Mode run."""
        if (
            self._isolation_level is not None
            and self._isolation_level() != "enforced"
            and not accept_no_sandbox
        ):
            raise Stop("sandbox_required")
        if not 1 <= max_steps <= MAX_STEPS_LIMIT:
            raise ValueError(f"max_steps must be between 1 and {MAX_STEPS_LIMIT}")
        stamp = now_ms() if ts is None else ts
        aid = auto_id or f"ar_{uuid.uuid4().hex[:16]}"
        with tx(self.db):
            active_turn = self.db.execute(
                "SELECT id FROM turn WHERE session_id = ? AND status IN ('running', 'waiting') LIMIT 1",
                (session_id,),
            ).fetchone()
            if active_turn is not None:
                raise TurnActiveConflictError(session_id, str(active_turn[0]))
            self.db.execute(
                """INSERT INTO auto_run
                   (id, session_id, goal, done_when, state, max_steps, max_tokens,
                    max_active_ms, max_spend_uusd, max_same_error, max_no_progress,
                    max_unverified, heartbeat_at, created_at)
                   VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    aid,
                    session_id,
                    goal,
                    done_when,
                    max_steps,
                    max_tokens,
                    max_active_ms,
                    max_spend_uusd,
                    max_same_error,
                    max_no_progress,
                    max_unverified,
                    stamp,
                    stamp,
                ),
            )
            self._emit_state(
                session_id,
                auto_run_id=aid,
                old=None,
                new="running",
                reason=None,
                step=0,
                spent_uusd=0,
            )
            if model:
                self.db.execute(
                    """INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                    (f"auto_model:{aid}", json.dumps(model), stamp),
                )
            if effort is not None:
                self.db.execute(
                    """INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                    (f"auto_effort:{aid}", json.dumps(effort), stamp),
                )
            if thinking is not None:
                self.db.execute(
                    """INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                    (f"auto_thinking:{aid}", json.dumps(bool(thinking)), stamp),
                )
            if speed is not None:
                self.db.execute(
                    """INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                    (f"auto_speed:{aid}", json.dumps(speed), stamp),
                )
        if model:
            self._run_models[aid] = model
            self._run_models.move_to_end(aid)
            while len(self._run_models) > 1024:
                self._run_models.popitem(last=False)
        if effort is not None or thinking is not None or speed is not None:
            self._run_options[aid] = (effort, thinking, speed)
            self._run_options.move_to_end(aid)
            while len(self._run_options) > 1024:
                self._run_options.popitem(last=False)
        return aid

    def options_for(
        self, auto_id: str
    ) -> tuple[EffortLevel | None, bool | None, SpeedTier | None]:
        cached = self._run_options.get(auto_id)
        if cached is not None:
            return cached
        rows = self.db.execute(
            "SELECT key, value FROM setting WHERE key IN (?, ?, ?)",
            (
                f"auto_effort:{auto_id}",
                f"auto_thinking:{auto_id}",
                f"auto_speed:{auto_id}",
            ),
        ).fetchall()
        effort_val: EffortLevel | None = None
        thinking_val: bool | None = None
        speed_val: SpeedTier | None = None
        for row in rows:
            k = str(row[0])
            try:
                val = json.loads(str(row[1]))
            except (ValueError, TypeError):
                continue
            if k.startswith("auto_effort:") and isinstance(val, str) and val in EFFORT_LEVELS:
                effort_val = val  # type: ignore[assignment]
            elif k.startswith("auto_thinking:") and isinstance(val, bool):
                thinking_val = val
            elif k.startswith("auto_speed:") and isinstance(val, str) and val in SPEED_TIERS:
                speed_val = val  # type: ignore[assignment]
        opts = (effort_val, thinking_val, speed_val)
        if any(x is not None for x in opts):
            self._run_options[auto_id] = opts
            self._run_options.move_to_end(auto_id)
            while len(self._run_options) > 1024:
                self._run_options.popitem(last=False)
        return opts

    def model_for(self, auto_id: str) -> str | None:
        cached = self._run_models.get(auto_id)
        if cached:
            return cached
        row = self.db.execute(
            "SELECT value FROM setting WHERE key = ?",
            (f"auto_model:{auto_id}",),
        ).fetchone()
        if row is not None:
            try:
                val = json.loads(str(row[0]))
                if isinstance(val, str) and val:
                    self._run_models[auto_id] = val
                    self._run_models.move_to_end(auto_id)
                    while len(self._run_models) > 1024:
                        self._run_models.popitem(last=False)
                    return val
            except ValueError:
                pass
        trow = self.db.execute(
            "SELECT model FROM turn WHERE auto_run_id = ? ORDER BY ordinal DESC LIMIT 1",
            (auto_id,),
        ).fetchone()
        if trow is not None and trow[0]:
            return str(trow[0])
        return None

    def to(
        self,
        auto_id: str,
        new: str,
        reason: str | None = None,
        only_from: str | None = None,
    ) -> bool:
        """Transition ``auto_run.state`` and append ``AutoState`` atomically."""
        with tx(self.db):
            r = self.row(auto_id)
            if r["state"] in (new, "done", "cancelled") or (
                only_from and r["state"] != only_from
            ):
                return False
            self.db.execute(
                f"UPDATE auto_run SET state = :s, reason = :r, {TICK},"
                " ended_at = CASE WHEN :s IN ('done','cancelled') THEN :now END WHERE id = :id",
                {"s": new, "r": reason, "now": now_ms(), "id": auto_id},
            )
            self._emit_state(
                r["session_id"],
                auto_run_id=auto_id,
                old=r["state"],
                new=new,
                reason=reason,
                step=r["steps"],
                spent_uusd=r["spent_uusd"],
            )
        return True

    def wait(self, auto_id: str, trigger: str) -> bool:
        """Move a running run into ``waiting`` for human approval or ``auto_ask``."""
        return self.to(auto_id, "waiting", trigger, only_from="running")

    def pause(self, auto_id: str, *, interrupt_cell: bool = False) -> bool:
        changed = self.to(auto_id, "paused", "user")
        if changed and interrupt_cell and self._interrupt_cell is not None:
            self._interrupt_cell(auto_id)
        return changed

    def cancel(
        self,
        auto_id: str,
        *,
        on_expired: Callable[[str], None] | None = None,
    ) -> bool:
        """Final cancellation: expires pending approvals (waking waiters) and interrupts cells/jobs."""
        r = self.row(auto_id)
        changed = self.to(auto_id, "cancelled", "user")
        if changed:
            self.approvals.expire_pending(
                r["session_id"],
                on_expired=on_expired or self._on_approval_expired,
            )
            if self._interrupt_cell is not None:
                self._interrupt_cell(auto_id)
            if self._cancel_jobs is not None:
                self._cancel_jobs(auto_id)
        return changed

    def answered(self, auto_id: str) -> bool:
        """Resume ONLY a ``waiting`` run; a late answer cannot restart a paused run."""
        return self.to(auto_id, "running", only_from="waiting")

    def resume(self, auto_id: str, **caps: Any) -> bool:
        """Resume a paused run; validates state & projected caps BEFORE mutating DB."""
        for k in caps:
            if k not in _CAP_KEYS:
                raise ValueError(k)
        with tx(self.db):
            r = self.row(auto_id)
            if r["state"] != "paused":
                return False
            active_turn = self.db.execute(
                "SELECT id FROM turn WHERE session_id = ? AND status IN ('running', 'waiting') LIMIT 1",
                (r["session_id"],),
            ).fetchone()
            if active_turn is not None:
                raise TurnActiveConflictError(str(r["session_id"]), str(active_turn[0]))
            projected = dict(r)
            projected.update(caps)
            projected["same_error"] = 0
            projected["no_progress"] = 0
            projected["over_unverified"] = 0
            if why := guard(projected):
                raise Stop(why)
            for k, v in caps.items():
                self.db.execute(
                    f"UPDATE auto_run SET {k} = ? WHERE id = ? AND ended_at IS NULL",
                    (v, auto_id),
                )
            self.db.execute(
                """UPDATE auto_run SET same_error = 0, last_error_sig = NULL,
                   no_progress = 0, over_unverified = 0
                   WHERE id = ? AND state = 'paused'""",
                (auto_id,),
            )
            return self.to(auto_id, "running", only_from="paused")

    async def drive(self, auto_id: str, seen: set[str] | None = None) -> None:
        """Run steps until paused, waiting, done, or cancelled."""
        r0 = self.row(auto_id)
        evidence_seen = (
            seen
            if seen is not None
            else session_evidence(self.db, r0["session_id"], auto_run_id=auto_id)
        )
        notices: list[str] = []
        while (r := self.row(auto_id))["state"] == "running":
            if why := guard(r):
                self.to(auto_id, "paused", why)
                return
            active_turn = self.db.execute(
                "SELECT id FROM turn WHERE session_id = ? AND status IN ('running', 'waiting') LIMIT 1",
                (r["session_id"],),
            ).fetchone()
            if active_turn is not None:
                raise TurnActiveConflictError(str(r["session_id"]), str(active_turn[0]))
            step = int(r["steps"]) + 1
            self.db.execute(
                "UPDATE auto_run SET steps = ? WHERE id = ?", (step, auto_id)
            )
            run_model = self.model_for(auto_id) or getattr(
                self.turns, "default_model", None
            )
            run_effort, run_thinking, run_speed = self.options_for(auto_id)
            req = TurnRequest(
                r["session_id"],
                step_prompt(r, step, notices),
                "auto",
                auto_id,
                step,
                ("auto_finish", "auto_ask"),
                model=run_model,
                effort=run_effort,
                thinking=run_thinking,
                speed=run_speed,
            )
            try:
                out = await self.turns.run_turn(req, AutoBudget(self.db, auto_id))
            except Exception as exc:
                self.to(auto_id, "paused", f"internal_error:{type(exc).__name__}")
                raise
            notices = self._account(auto_id, out, evidence_seen)
            if f := out.finish:
                reason = ("met" if f.met else "not_met") + (
                    "_with_findings" if f.open_findings else ""
                )
                self.to(auto_id, "done", reason, only_from="running")
            elif out.status != "done":
                self.to(
                    auto_id,
                    "paused",
                    out.stop_reason or out.status,
                    only_from="running",
                )

    def _account(
        self, auto_id: str, out: TurnOutcome, seen: set[str]
    ) -> list[str]:
        r = self.row(auto_id)
        sig, same = r["last_error_sig"], int(r["same_error"])
        for e in out.errors:
            sig, same = (None, 0) if not e else (e, same + 1 if e == sig else 1)
        fresh = out.evidence - seen
        seen |= out.evidence
        over = len(out.unverified) > int(r["max_unverified"])
        self.db.execute(
            """UPDATE auto_run SET last_error_sig = ?, same_error = ?, no_progress = ?,
               unverified = ?, over_unverified = ? WHERE id = ?""",
            (
                sig,
                same,
                0 if fresh else int(r["no_progress"]) + 1,
                len(out.unverified),
                int(r["over_unverified"]) + 1 if over else 0,
                auto_id,
            ),
        )
        notes = [
            f'No source yet for: "{q}". Compute it with osd.report() or withdraw it.'
            for q in out.unverified[:5]
        ]
        if same >= 2:
            notes.append(
                f"The last {same} attempts failed with the same error. Change the approach."
            )
        if not fresh:
            notes.append("The last step produced no new result, file or source.")
        return notes
