"""Branch-aware read projections over append-only session history.

Rows written after a fork or revert are never deleted.  A branch checkpoint
therefore defines a *logical* history which can differ from the physical rows
stored for that branch.  This module reconstructs that logical history from
immutable checkpoints and then appends rows written after the current head.

The projector is deliberately record-agnostic.  Action groups, visible
messages, and execution Cells supply only their local-row reader, record
position, and checkpoint cursor key.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol, TypeVar


class BranchProjectionStore(Protocol):
    def get_session_branch(self, branch_id: str) -> dict[str, Any] | None: ...

    def get_session_checkpoint(self, checkpoint_id: str) -> dict[str, Any] | None: ...


Record = TypeVar("Record", bound=Mapping[str, Any])
LocalReader = Callable[[str], Sequence[Record]]
PositionReader = Callable[[Record], int]
CursorNormalizer = Callable[[Any], int | None]


def inclusive_cursor(value: Any) -> int | None:
    """Normalize an inclusive ordinal/revision checkpoint cursor."""

    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("checkpoint cursor must be an integer")
    parsed = int(value)
    if parsed < 0:
        raise ValueError("checkpoint cursor must be non-negative")
    return parsed


def count_cursor(value: Any) -> int | None:
    """Convert a row-count boundary into the last included zero-based seq."""

    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("checkpoint cursor must be an integer")
    parsed = int(value)
    if parsed < 0:
        raise ValueError("checkpoint cursor must be non-negative")
    return parsed - 1


def project_branch_records(
    store: BranchProjectionStore,
    root_frame_id: str,
    branch_id: str,
    *,
    list_local: LocalReader[Record],
    record_position: PositionReader[Record],
    cursor_key: str,
    normalize_cursor: CursorNormalizer = inclusive_cursor,
) -> list[Record]:
    """Return one branch's inherited/reverted prefix plus current local tail.

    A normal checkpoint extends its parent with rows through its cursor.  A
    revert checkpoint instead projects the selected target checkpoint and
    records the physical pre-revert cursor from which later rows resume.  This
    keeps abandoned rows auditable while excluding them from provider/UI state.
    """

    root_frame_id = _required_text("root_frame_id", root_frame_id)
    branch_id = _required_text("branch_id", branch_id)
    local_cache: dict[str, list[Record]] = {}
    position_cache: dict[str, list[int] | None] = {}
    get_branch = getattr(store, "get_session_branch", None)
    get_checkpoint = getattr(store, "get_session_checkpoint", None)
    # The product captures a checkpoint after every message and every Cell, and
    # each one carries a recovery recipe as long as the session. Walking them
    # needs only their cursors and links, so a store may offer just those.
    get_link = getattr(store, "get_session_checkpoint_link", None)
    if not callable(get_link):
        get_link = get_checkpoint

    def local(selected: str) -> list[Record]:
        rows = local_cache.get(selected)
        if rows is None:
            # Owning repositories already expose their canonical append order.
            # Preserve it so equal/legacy positions retain deterministic source
            # order instead of being silently reordered by this projection.
            rows = list(list_local(selected))
            local_cache[selected] = rows
        return rows

    def segment(
        selected: str,
        *,
        after: int | None,
        upto: int | None,
    ) -> list[Record]:
        rows = local(selected)
        if after is None and upto is None:
            return rows
        if selected not in position_cache:
            found = [record_position(row) for row in rows]
            ascending = all(low <= high for low, high in zip(found, found[1:]))
            position_cache[selected] = found if ascending else None
        positions = position_cache[selected]
        if positions is not None:
            start = 0 if after is None else bisect_right(positions, after)
            stop = len(rows) if upto is None else bisect_right(positions, upto)
            return rows[start:stop]
        return [
            row
            for row in rows
            if (after is None or record_position(row) > after)
            and (upto is None or record_position(row) <= upto)
        ]

    def checkpoint_projection(checkpoint_id: str) -> tuple[list[Record], int | None]:
        # Every checkpoint extends exactly one other: the target a revert
        # selected, or its own parent. So this is a chain, walked here from the
        # head to its start and then emitted oldest first. It is a loop because
        # the chain is as long as the session, which recursion could not follow
        # past the interpreter's limit.
        segments: list[tuple[str, int | None, int | None]] = []
        visited: set[str] = set()
        head_resume: int | None = None
        # The segment waiting for its parent's continuation cursor.
        waiting: tuple[str, int | None] | None = None
        current_id = checkpoint_id
        while True:
            if current_id in visited:
                raise ValueError("session checkpoint projection contains a cycle")
            visited.add(current_id)
            checkpoint = get_link(current_id)
            if checkpoint is None or checkpoint.get("root_frame_id") != root_frame_id:
                raise ValueError(
                    "checkpoint parent is unavailable"
                    if waiting is not None
                    else "branch has no valid checkpoint projection"
                )
            selected = _required_text(
                "checkpoint branch_id", checkpoint.get("branch_id")
            )
            metadata = checkpoint.get("metadata")
            metadata = metadata if isinstance(metadata, Mapping) else {}
            projection = metadata.get("history_projection")
            projection = projection if isinstance(projection, Mapping) else {}
            target_id = projection.get("base_checkpoint_id") or metadata.get(
                "reverted_to"
            )
            reverted = isinstance(target_id, str) and bool(target_id)
            if reverted:
                resume_values = projection.get("resume_cursors")
                resume_values = (
                    resume_values if isinstance(resume_values, Mapping) else {}
                )
                raw_resume = resume_values.get(cursor_key)
                if raw_resume is None:
                    undo_id = metadata.get("undo_checkpoint_id")
                    undo = (
                        get_link(undo_id)
                        if isinstance(undo_id, str) and undo_id
                        else None
                    )
                    raw_resume = undo.get(cursor_key) if undo else None
                resume = normalize_cursor(raw_resume)
            else:
                resume = normalize_cursor(checkpoint.get(cursor_key))
            if waiting is not None:
                # A child branch begins with the exact parent checkpoint prefix
                # but has no local rows yet.  Same-branch checkpoints extend
                # from their parent's physical continuation cursor.
                child, upto = waiting
                segments.append((child, resume if selected == child else None, upto))
            if current_id == checkpoint_id:
                head_resume = resume
            if reverted:
                waiting = None
                current_id = target_id
                continue
            parent_id = checkpoint.get("parent_checkpoint_id")
            if parent_id and not isinstance(parent_id, str):
                raise ValueError("checkpoint parent is unavailable")
            if not parent_id:
                segments.append((selected, None, resume))
                break
            waiting = (selected, resume)
            current_id = parent_id
        rows: list[Record] = []
        for selected, after, upto in reversed(segments):
            rows.extend(segment(selected, after=after, upto=upto))
        return rows, head_resume

    if not callable(get_branch) or not callable(get_checkpoint):
        if branch_id != root_frame_id:
            raise ValueError("branch projection requires checkpoint repository access")
        return list(local(branch_id))
    branch = get_branch(branch_id)
    if branch is None:
        if branch_id == root_frame_id:
            return list(local(branch_id))
        raise KeyError(f"unknown branch {branch_id!r} for this session")
    if branch.get("root_frame_id") != root_frame_id:
        raise KeyError(f"unknown branch {branch_id!r} for this session")
    head_id = branch.get("head_checkpoint_id")
    if not isinstance(head_id, str) or not head_id:
        return list(local(branch_id))
    head = get_link(head_id)
    if head is None or head.get("root_frame_id") != root_frame_id:
        raise ValueError("branch head checkpoint is unavailable")
    base, head_resume = checkpoint_projection(head_id)
    resume = head_resume if str(head.get("branch_id") or "") == branch_id else None
    return [*base, *segment(branch_id, after=resume, upto=None)]


def _required_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


__all__ = [
    "BranchProjectionStore",
    "count_cursor",
    "inclusive_cursor",
    "project_branch_records",
]
