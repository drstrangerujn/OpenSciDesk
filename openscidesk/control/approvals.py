"""openscidesk/control/approvals.py - mandatory human-checkpoint approval gate.

Implements O16 §2.4 with exact ``action_sha256`` argument binding: tampered or
changed arguments raise ``ActionChangedError`` (HTTP 409 ``action_changed``).
"""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Literal

from openscidesk.store import DbConnection

from openscidesk.control.events import ApprovalAnswer, ApprovalAsk
from openscidesk.control.ledger import (
    append_item,
    canonical_json,
    now_ms,
    sha256_bytes,
    tx,
)

TRIGGERS = frozenset(
    {
        "file_delete",
        "remote_job",
        "network",
        "upload",
        "install",
        "outside_workspace",
        "question",
        "tool",
    }
)
GRANTABLE_TRIGGERS = frozenset({"network", "install", "tool"})
ALWAYS_ASK_TRIGGERS = TRIGGERS - GRANTABLE_TRIGGERS


class ApprovalError(Exception):
    """Structured error carrying HTTP status semantics for approval routes."""

    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class ActionChangedError(ApprovalError):
    """Raised when an approval decision or execution targets modified arguments."""

    def __init__(
        self,
        message: str = "Approval action hash does not match the shown action.",
    ) -> None:
        super().__init__("action_changed", message, status_code=409)


def action_hash(action: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hash binding an approval to its exact arguments."""
    return sha256_bytes(canonical_json(dict(action)))


class ApprovalGate:
    """SQLite-backed approval queue and standing grant checker."""

    def __init__(
        self,
        db: DbConnection,
        *,
        on_expired: Callable[[str], None] | None = None,
    ) -> None:
        self.db = db
        self._on_expired = on_expired
        self._expiry_callbacks: list[Callable[[str], None]] = []

    def register_on_expired(self, fn: Callable[[str], None]) -> None:
        """Register a callback invoked with each ``approval_id`` expired by ``expire_pending``."""
        if fn not in self._expiry_callbacks:
            self._expiry_callbacks.append(fn)

    def unregister_on_expired(self, fn: Callable[[str], None]) -> None:
        """Unregister a previously registered expiry callback."""
        with contextlib.suppress(ValueError):
            self._expiry_callbacks.remove(fn)

    def has_grant(
        self,
        project_id: str,
        session_id: str | None,
        trigger: str,
        rule: str,
    ) -> bool:
        """Return True only for an active standing grant on a grantable trigger."""
        if trigger not in GRANTABLE_TRIGGERS:
            return False
        if session_id is not None:
            row = self.db.execute(
                """SELECT 1 FROM approval
                   WHERE project_id = ? AND rule = ? AND trigger = ?
                     AND status = 'approved' AND scope IN ('session', 'project')
                     AND (session_id = ? OR session_id IS NULL)
                   LIMIT 1""",
                (project_id, rule, trigger, session_id),
            ).fetchone()
        else:
            row = self.db.execute(
                """SELECT 1 FROM approval
                   WHERE project_id = ? AND rule = ? AND trigger = ?
                     AND status = 'approved' AND scope = 'project'
                     AND session_id IS NULL
                   LIMIT 1""",
                (project_id, rule, trigger),
            ).fetchone()
        return row is not None

    def requires_approval(
        self,
        *,
        project_id: str,
        session_id: str | None,
        trigger: str,
        rule: str,
        created_by_run: bool = False,
        job_in_envelope: bool = False,
    ) -> bool:
        """Evaluate O16 §2.4 rules determining whether a human checkpoint must fire."""
        if trigger not in TRIGGERS:
            raise ValueError(f"unknown approval trigger: {trigger}")
        if trigger == "file_delete":
            return not created_by_run
        if trigger == "remote_job":
            return not job_in_envelope
        if trigger in ("upload", "outside_workspace", "question"):
            return True
        return not self.has_grant(project_id, session_id, trigger, rule)

    def request(
        self,
        *,
        project_id: str,
        session_id: str,
        turn_id: str | None,
        trigger: str,
        rule: str,
        summary: str,
        action: Mapping[str, Any],
        approval_id: str | None = None,
        ts: int | None = None,
    ) -> tuple[str, str]:
        """Insert a pending approval and emit its ``ApprovalAsk`` item atomically.

        Returns ``(approval_id, action_sha256)``.
        """
        if trigger not in TRIGGERS:
            raise ValueError(f"unknown approval trigger: {trigger}")
        stamp = now_ms() if ts is None else ts
        aid = approval_id or f"ap_{uuid.uuid4().hex[:16]}"
        action_json = canonical_json(dict(action)).decode("utf-8")
        digest = sha256_bytes(action_json.encode("utf-8"))
        with tx(self.db):
            self.db.execute(
                """INSERT INTO approval
                   (id, project_id, session_id, turn_id, trigger, rule, summary,
                    action, action_sha256, status, scope, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'once', ?)""",
                (
                    aid,
                    project_id,
                    session_id,
                    turn_id,
                    trigger,
                    rule,
                    summary,
                    action_json,
                    digest,
                    stamp,
                ),
            )
            append_item(
                self.db,
                session_id,
                "system",
                ApprovalAsk(approval_id=aid, trigger=trigger, action_sha256=digest),
                turn_id=turn_id,
                text=summary,
                ts=stamp,
            )
        return aid, digest

    def decide(
        self,
        approval_id: str,
        *,
        decision: Literal["approved", "denied"],
        action_sha256: str,
        scope: Literal["once", "session", "project"] = "once",
        answer: str | None = None,
        ts: int | None = None,
    ) -> dict[str, Any]:
        """Record a user decision bound to the exact ``action_sha256``."""
        if decision not in ("approved", "denied"):
            raise ValueError(f"invalid decision: {decision}")
        stamp = now_ms() if ts is None else ts
        with tx(self.db):
            row = self.db.execute(
                """SELECT id, project_id, session_id, turn_id, trigger, rule, summary,
                          action, action_sha256, status, scope
                   FROM approval WHERE id = ?""",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise ApprovalError("not_found", f"Approval {approval_id} not found.", 404)
            status = row[9]
            if status != "pending":
                raise ApprovalError(
                    "already_decided",
                    f"Approval {approval_id} is already {status}.",
                    409,
                )
            expected_sha = row[8]
            if action_sha256 != expected_sha:
                raise ActionChangedError()
            trigger = row[4]
            effective_scope = scope if decision == "approved" else "once"
            if effective_scope != "once" and trigger not in GRANTABLE_TRIGGERS:
                raise ApprovalError(
                    "scope_not_allowed",
                    f"Trigger '{trigger}' must be approved every time (scope='once').",
                    409,
                )
            project_id, orig_session_id, turn_id, rule = row[1], row[2], row[3], row[5]
            new_session_id = None if effective_scope == "project" else orig_session_id
            new_turn_id = None if effective_scope == "project" else turn_id

            if decision == "approved" and effective_scope != "once":
                # Replace any previous standing grant on the same (project, session, rule).
                self.db.execute(
                    """UPDATE approval
                       SET status = 'expired', decided_at = COALESCE(decided_at, ?)
                       WHERE project_id = ? AND ifnull(session_id, '') = ifnull(?, '')
                         AND rule = ? AND status = 'approved' AND scope <> 'once'""",
                    (stamp, project_id, new_session_id, rule),
                )

            self.db.execute(
                """UPDATE approval
                   SET status = ?, scope = ?, session_id = ?, turn_id = ?, answer = ?, decided_at = ?
                   WHERE id = ?""",
                (decision, effective_scope, new_session_id, new_turn_id, answer, stamp, approval_id),
            )
            if orig_session_id is not None:
                append_item(
                    self.db,
                    orig_session_id,
                    "user",
                    ApprovalAnswer(
                        approval_id=approval_id,
                        decision=decision,
                        scope=effective_scope,
                    ),
                    turn_id=turn_id,
                    text=answer,
                    ts=stamp,
                )
        return {
            "id": approval_id,
            "project_id": project_id,
            "session_id": new_session_id,
            "turn_id": new_turn_id,
            "trigger": trigger,
            "rule": rule,
            "action_sha256": expected_sha,
            "status": decision,
            "scope": effective_scope,
            "answer": answer,
            "decided_at": stamp,
        }

    def verify_action_binding(
        self, approval_id: str, action: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Verify an approved record still matches the exact arguments about to execute."""
        row = self.db.execute(
            """SELECT id, status, action_sha256, trigger, rule, scope
               FROM approval WHERE id = ?""",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise ApprovalError("not_found", f"Approval {approval_id} not found.", 404)
        actual_sha = action_hash(action)
        if actual_sha != row[2]:
            raise ActionChangedError(
                f"Arguments for approval {approval_id} changed after it was shown."
            )
        if row[1] != "approved":
            raise ApprovalError(
                "not_approved",
                f"Approval {approval_id} has status '{row[1]}'.",
                409,
            )
        return {
            "id": row[0],
            "status": row[1],
            "action_sha256": row[2],
            "trigger": row[3],
            "rule": row[4],
            "scope": row[5],
        }

    def expire_pending(
        self,
        session_id: str,
        *,
        ts: int | None = None,
        on_expired: Callable[[str], None] | None = None,
    ) -> list[str]:
        """Expire all pending approvals for ``session_id`` and wake any registered waiters."""
        stamp = now_ms() if ts is None else ts
        expired: list[str] = []
        with tx(self.db):
            rows = self.db.execute(
                """SELECT id, turn_id FROM approval
                   WHERE session_id = ? AND status = 'pending'""",
                (session_id,),
            ).fetchall()
            for aid, turn_id in rows:
                self.db.execute(
                    "UPDATE approval SET status = 'expired', decided_at = ? WHERE id = ?",
                    (stamp, aid),
                )
                append_item(
                    self.db,
                    session_id,
                    "system",
                    ApprovalAnswer(approval_id=aid, decision="expired", scope="once"),
                    turn_id=turn_id,
                    ts=stamp,
                )
                expired.append(str(aid))

        if expired:
            callbacks: list[Callable[[str], None]] = []
            for cb in (on_expired, self._on_expired, *self._expiry_callbacks):
                if cb is not None and cb not in callbacks:
                    callbacks.append(cb)
            for aid in expired:
                for cb in callbacks:
                    cb(aid)
        return expired

    def revoke_grant(self, approval_id: str, *, ts: int | None = None) -> bool:
        """Revoke an active standing grant by marking it expired."""
        stamp = now_ms() if ts is None else ts
        with tx(self.db):
            cur = self.db.execute(
                """UPDATE approval SET status = 'expired', decided_at = ?
                   WHERE id = ? AND status = 'approved' AND scope <> 'once'""",
                (stamp, approval_id),
            )
            return cur.rowcount > 0

    def list_approvals(
        self,
        *,
        project_id: str | None = None,
        session_id: str | None = None,
        status: str | None = None,
        active_only: bool = False,
    ) -> list[dict[str, Any]]:
        """List approval records filtered by project, session, status, or active-only."""
        clauses: list[str] = []
        params: list[Any] = []
        if project_id is not None:
            clauses.append("project_id = ?")
            params.append(project_id)
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if active_only:
            clauses.append("(status = 'pending' OR (status = 'approved' AND scope <> 'once'))")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.execute(
            f"""SELECT id, project_id, session_id, turn_id, trigger, rule, summary,
                       action, action_sha256, status, scope, answer, created_at, decided_at
                FROM approval{where} ORDER BY created_at ASC""",
            params,
        ).fetchall()
        return [
            {
                "id": r[0],
                "project_id": r[1],
                "session_id": r[2],
                "turn_id": r[3],
                "trigger": r[4],
                "rule": r[5],
                "summary": r[6],
                "action": json.loads(r[7]),
                "action_sha256": r[8],
                "status": r[9],
                "scope": r[10],
                "answer": r[11],
                "created_at": r[12],
                "decided_at": r[13],
            }
            for r in rows
        ]


def verify_action_binding(
    db: DbConnection, approval_id: str, action: Mapping[str, Any]
) -> dict[str, Any]:
    """Verify an approved record still matches the exact arguments about to execute."""
    return ApprovalGate(db).verify_action_binding(approval_id, action)
