"""Append-only analysis plans scoped by project and session."""

from __future__ import annotations

import hashlib
import json
from threading import RLock
from typing import Any

_LOCK = RLock()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _hash_plan(prev_hash: str, plan: dict) -> str:
    return hashlib.sha256(
        (prev_hash + _canonical_json(plan)).encode("utf-8")
    ).hexdigest()


def _scope_key(project_id: str, session_id: str) -> str:
    if not all(
        isinstance(value, str) and value.strip() for value in (project_id, session_id)
    ):
        raise ValueError("project_id and session_id are required")
    key = hashlib.sha256(_canonical_json([project_id, session_id]).encode()).hexdigest()
    return f"osd.frozen_plans.{key}"


def list_analysis_plans(store: Any, project_id: str, session_id: str) -> list[dict]:
    raw = store.get_setting(_scope_key(project_id, session_id))
    if raw is None:
        return []
    records = json.loads(raw)
    if not isinstance(records, list):
        raise ValueError("invalid stored analysis plan chain")
    return records


def verify_plan_chain(
    records: list[dict], *, project_id: str | None = None, session_id: str | None = None
) -> bool:
    if not isinstance(records, list):
        return False
    prev_hash = ""
    try:
        if records:
            project_id = records[0]["project_id"] if project_id is None else project_id
            session_id = records[0]["session_id"] if session_id is None else session_id
            _scope_key(project_id, session_id)
        for sequence, record in enumerate(records, start=1):
            if (
                set(record)
                != {
                    "project_id",
                    "session_id",
                    "sequence",
                    "prev_hash",
                    "plan_hash",
                    "plan",
                }
                or record["project_id"] != project_id
                or record["session_id"] != session_id
                or type(record["sequence"]) is not int
                or record["sequence"] != sequence
                or record["prev_hash"] != prev_hash
                or not isinstance(record["plan"], dict)
                or record["plan_hash"] != _hash_plan(prev_hash, record["plan"])
            ):
                return False
            prev_hash = record["plan_hash"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return False
    return True


def freeze_analysis_plan(
    store: Any, project_id: str, session_id: str, plan_dict: dict
) -> dict:
    if not isinstance(plan_dict, dict):
        raise ValueError("plan must be a JSON object")
    plan = json.loads(_canonical_json(plan_dict))
    key = _scope_key(project_id, session_id)
    # The daemon uses one Store. Serialize the settings read/append/write
    # sequence across all request threads so no append can be lost.
    with _LOCK:
        records = list_analysis_plans(store, project_id, session_id)
        if not verify_plan_chain(records, project_id=project_id, session_id=session_id):
            raise ValueError("stored analysis plan chain failed verification")
        prev_hash = records[-1]["plan_hash"] if records else ""
        record = {
            "project_id": project_id,
            "session_id": session_id,
            "sequence": len(records) + 1,
            "prev_hash": prev_hash,
            "plan_hash": _hash_plan(prev_hash, plan),
            "plan": plan,
        }
        store.set_setting(key, _canonical_json([*records, record]))
    return record
