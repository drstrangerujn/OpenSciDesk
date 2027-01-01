"""openscidesk/control/subagents.py - single-level subagent runner (O16 §2.6).

Max 3 concurrent subagents via semaphore, shared parent ``Budget``, zero nesting,
read-only project view, approvals denied & reported back to parent, 2000-token cap.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence

from msgspec import Struct

from openscidesk.store import DbConnection

from openscidesk.control.ledger import now_ms, tx
from openscidesk.control.turns import Budget, TurnRequest, TurnRunner

MAX_CONCURRENT = 3
MAX_RETURN_TOKENS = 2000
_MAX_RETURN_CHARS = MAX_RETURN_TOKENS * 4
FORBIDDEN_SUBAGENT_TOOLS = frozenset({"delegate", "auto_finish", "auto_ask"})


class NestingNotAllowedError(PermissionError):
    """Raised when a subagent attempts to delegate to another subagent."""


class SubagentResult(Struct, frozen=True):
    child_session_id: str
    status: str
    summary: str
    truncated: bool = False
    run_ids: tuple[str, ...] = ()
    artifact_ids: tuple[str, ...] = ()
    stop_reason: str | None = None
    error: str | None = None


def _truncate_tokens(text: str, max_tokens: int = MAX_RETURN_TOKENS) -> tuple[str, bool]:
    """Conservative cap keeping returned child text within ``max_tokens``."""
    char_limit = max_tokens * 4
    if len(text) <= char_limit:
        return text, False
    return text[:char_limit].rstrip() + " [truncated]", True


class SubagentRunner:
    """Runs bounded single-level subagent turns sharing the parent's ``Budget``."""

    def __init__(
        self,
        db: DbConnection,
        turns: TurnRunner,
        *,
        max_concurrent: int = MAX_CONCURRENT,
    ) -> None:
        self.db = db
        self.turns = turns
        self._sem = asyncio.Semaphore(max_concurrent)
        self._children: dict[str, set[asyncio.Task[SubagentResult]]] = {}
        self._cancelled_by_runner: set[asyncio.Task[SubagentResult]] = set()

    def _is_subagent_session(self, session_id: str) -> bool:
        row = self.db.execute(
            "SELECT kind FROM session WHERE id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise LookupError(f"parent session not found: {session_id}")
        return row[0] == "subagent"

    def _create_child_session(self, parent_session_id: str, title: str) -> str:
        child_id = f"sub_{uuid.uuid4().hex[:16]}"
        stamp = now_ms()
        with tx(self.db):
            row = self.db.execute(
                "SELECT project_id, kind FROM session WHERE id = ?",
                (parent_session_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"parent session not found: {parent_session_id}")
            if row[1] == "subagent":
                raise NestingNotAllowedError(
                    "Subagents cannot spawn nested subagents (max depth is 1)."
                )
            project_id = str(row[0])
            self.db.execute(
                """INSERT INTO session
                   (id, project_id, parent_id, kind, origin, readonly, title, created_at, updated_at)
                   VALUES (?, ?, ?, 'subagent', 'v1', 0, ?, ?, ?)""",
                (child_id, project_id, parent_session_id, title[:120], stamp, stamp),
            )
        return child_id

    async def delegate(
        self,
        *,
        parent_session_id: str,
        parent_origin: str,
        budget: Budget,
        task: str,
        context_refs: Sequence[str] = (),
        expected: str = "",
        extra_tools: Sequence[str] = (),
        model: str | None = None,
    ) -> SubagentResult:
        """Delegate one bounded subagent task (never retried, zero nesting)."""
        if parent_origin == "subagent" or self._is_subagent_session(parent_session_id):
            raise NestingNotAllowedError(
                "Subagents cannot spawn nested subagents (max depth is 1)."
            )

        filtered_tools = tuple(
            t for t in extra_tools if t not in FORBIDDEN_SUBAGENT_TOOLS
        )
        prompt_parts = [f"[Subagent task]\n{task}"]
        if context_refs:
            prompt_parts.append("Context refs: " + ", ".join(context_refs))
        if expected:
            prompt_parts.append(f"Expected output: {expected}")
        prompt_parts.append(
            "You have read-only access to the project. Do not request approvals; "
            "report any blocked action back to the parent."
        )
        prompt = "\n\n".join(prompt_parts)

        current = asyncio.current_task()
        if current is not None:
            self._children.setdefault(parent_session_id, set()).add(current)

        child_id = ""
        try:
            async with self._sem:
                child_id = self._create_child_session(
                    parent_session_id, task.splitlines()[0][:80]
                )
                req = TurnRequest(
                    session_id=child_id,
                    prompt=prompt,
                    origin="subagent",
                    extra_tools=filtered_tools,
                    model=model,
                    approval_policy="deny_and_report",
                )
                out = await self.turns.run_turn(req, budget)
        except asyncio.CancelledError:
            if current is not None and current in self._cancelled_by_runner:
                if hasattr(current, "uncancel"):
                    current.uncancel()
                return SubagentResult(
                    child_session_id=child_id,
                    status="cancelled",
                    summary="",
                    stop_reason="parent_cancelled",
                    error="parent_cancelled",
                )
            # Parent / caller task was cancelled externally: cancel sibling children and propagate.
            self.cancel_children(parent_session_id, exclude=current)
            raise
        except Exception as exc:
            return SubagentResult(
                child_session_id=child_id,
                status="error",
                summary="",
                stop_reason=type(exc).__name__,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if current is not None:
                self._cancelled_by_runner.discard(current)
                bucket = self._children.get(parent_session_id)
                if bucket is not None:
                    bucket.discard(current)
                    if not bucket:
                        self._children.pop(parent_session_id, None)

        summary, truncated = _truncate_tokens(out.text, MAX_RETURN_TOKENS)
        if out.status == "cancelled" and current is not None and current not in self._cancelled_by_runner:
            if hasattr(current, "cancelling") and current.cancelling() > 0:
                self.cancel_children(parent_session_id, exclude=current)
                raise asyncio.CancelledError(out.stop_reason or "parent_cancelled")
        if out.status != "done":
            return SubagentResult(
                child_session_id=child_id,
                status="error" if out.status == "failed" else out.status,
                summary=summary,
                truncated=truncated,
                run_ids=out.run_ids,
                artifact_ids=out.artifact_ids,
                stop_reason=out.stop_reason,
                error=out.stop_reason or out.status,
            )
        return SubagentResult(
            child_session_id=child_id,
            status="ok",
            summary=summary,
            truncated=truncated,
            run_ids=out.run_ids,
            artifact_ids=out.artifact_ids,
            stop_reason=out.stop_reason,
        )

    def cancel_children(
        self,
        parent_session_id: str,
        *,
        exclude: asyncio.Task[SubagentResult] | None = None,
    ) -> int:
        """Cancel all running and queued subagent tasks spawned by ``parent_session_id``."""
        tasks = [
            t for t in list(self._children.get(parent_session_id, ())) if t is not exclude
        ]
        count = 0
        for task in tasks:
            if not task.done():
                self._cancelled_by_runner.add(task)
                task.cancel()
                count += 1
        return count
