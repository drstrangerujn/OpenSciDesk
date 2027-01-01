"""Compute job states, remote-GPU host registry, and single-user owner policy stubs."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from openscidesk.osd.files import harden_dir

# ---------------------------------------------------------------------------
# Compute job state vocabulary
# ---------------------------------------------------------------------------

QUEUED = "queued"
STAGING = "staging"
SUBMITTED = "submitted"
RUNNING = "running"

SUCCEEDED = "succeeded"
FAILED = "failed"
TIMED_OUT = "timed_out"
CANCELLED = "cancelled"
UNKNOWN = "unknown"

LIVE_STATES: tuple[str, ...] = (QUEUED, STAGING, SUBMITTED, RUNNING, UNKNOWN)
TERMINAL_STATES: tuple[str, ...] = (SUCCEEDED, FAILED, TIMED_OUT, CANCELLED)
ALL_STATES: tuple[str, ...] = (*LIVE_STATES, *TERMINAL_STATES)

REASON_CANCEL_UNCONFIRMED = "receipt_unconfirmed"
CANCEL_INDETERMINATE_REASONS: frozenset[str] = frozenset(
    {"remote_unreachable", REASON_CANCEL_UNCONFIRMED, "provider_cancel_unsupported"}
)
INDETERMINATE_KINDS: frozenset[str] = CANCEL_INDETERMINATE_REASONS | {"unknown_state"}

REASON_OUTPUTS_UNVERIFIED = "outputs_unverified"
REASON_HANDLE_CLOSED = "handle_closed"
REASON_SUBMIT_REJECTED = "submit_rejected"
REASON_SUBMIT_INDETERMINATE = "submit_indeterminate"
REASON_DEADLINE = "deadline_exceeded"
REASON_USER_CANCELLED = "user_cancelled"

_TRANSITIONS: dict[str, frozenset[str]] = {
    QUEUED: frozenset({STAGING, CANCELLED, FAILED, UNKNOWN}),
    STAGING: frozenset(
        {SUBMITTED, RUNNING, SUCCEEDED, FAILED, TIMED_OUT, CANCELLED, UNKNOWN}
    ),
    SUBMITTED: frozenset({RUNNING, SUCCEEDED, FAILED, TIMED_OUT, CANCELLED, UNKNOWN}),
    RUNNING: frozenset({SUCCEEDED, FAILED, TIMED_OUT, CANCELLED, UNKNOWN}),
    UNKNOWN: frozenset({RUNNING, SUCCEEDED, FAILED, TIMED_OUT, CANCELLED}),
    SUCCEEDED: frozenset(),
    FAILED: frozenset(),
    TIMED_OUT: frozenset(),
    CANCELLED: frozenset(),
}

LEGACY_STATUS_MAP: dict[str, tuple[str, str | None]] = {
    "done": (SUCCEEDED, None),
    "incomplete": (FAILED, REASON_OUTPUTS_UNVERIFIED),
    "closed": (CANCELLED, REASON_HANDLE_CLOSED),
}


class IllegalTransition(ValueError):
    """Raised when a compute job state write is disallowed by the state machine."""

    def __init__(self, job_id: str, current: str, requested: str) -> None:
        self.job_id = job_id
        self.current = current
        self.requested = requested
        super().__init__(
            f"compute job {job_id!r} cannot move {current!r} -> {requested!r}; "
            f"legal next states are "
            f"{sorted(_TRANSITIONS.get(current, frozenset())) or 'none (terminal)'}"
        )


def is_live(status: str | None) -> bool:
    return status in LIVE_STATES


def is_terminal(status: str | None) -> bool:
    return status in TERMINAL_STATES


def can_transition(current: str | None, requested: str) -> bool:
    if current is None:
        return requested in ALL_STATES
    if is_terminal(current):
        return False
    if current == requested:
        return True
    return requested in _TRANSITIONS.get(current, frozenset())


def check_transition(job_id: str, current: str | None, requested: str) -> None:
    if requested not in ALL_STATES or not can_transition(current, requested):
        raise IllegalTransition(job_id, current or "<new>", requested)


# ---------------------------------------------------------------------------
# Persistent remote-GPU host registry (zero-openai4s)
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()
_FILE = "remote_compute.json"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _default_data_dir() -> Path:
    custom = os.environ.get("OPENSCIDESK_DATA_DIR") or os.environ.get("OPENAI4S_DATA_DIR")
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".openscidesk" / "v1"


def _registry_path(data_dir: Path | str | None = None) -> Path:
    return (Path(data_dir) if data_dir is not None else _default_data_dir()) / _FILE


def _empty() -> dict[str, Any]:
    return {"hosts": {}, "default_host": None}


def _write(data: dict[str, Any], data_dir: Path | str | None = None) -> None:
    p = _registry_path(data_dir)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    harden_dir(p.parent)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), "utf-8")
    tmp.replace(p)


def load(data_dir: Path | str | None = None) -> dict[str, Any]:
    with _LOCK:
        p = _registry_path(data_dir)
        data = _empty()
        if p.exists():
            try:
                data = json.loads(p.read_text("utf-8")) or _empty()
            except (OSError, ValueError):
                data = _empty()
        data.setdefault("hosts", {})
        data.setdefault("default_host", None)
        return data


def save(data: dict[str, Any], data_dir: Path | str | None = None) -> None:
    with _LOCK:
        _write(data, data_dir)


def list_hosts(data_dir: Path | str | None = None) -> dict[str, Any]:
    return load(data_dir).get("hosts", {})


def ssh_config_aliases() -> list[str]:
    out: list[str] = []
    try:
        text = (Path.home() / ".ssh" / "config").read_text("utf-8", "replace")
    except OSError:
        return out
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"host(?:\s*=\s*|\s+)(.+)", stripped, re.IGNORECASE)
        if match is None:
            continue
        for token in match.group(1).split():
            token = token.strip('"')
            if token and not (set("*?!") & set(token)) and token not in out:
                out.append(token)
    return out


def get_host(alias: str, data_dir: Path | str | None = None) -> dict[str, Any] | None:
    return load(data_dir).get("hosts", {}).get(alias)


def is_known_alias(alias: str, data_dir: Path | str | None = None) -> bool:
    text = str(alias or "").strip()
    if not text:
        return False
    if get_host(text, data_dir) is not None:
        return True
    return text in ssh_config_aliases()


def add_host(
    alias: str,
    *,
    label: str | None = None,
    gpus: str | None = None,
    gpu_count: int | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    with _LOCK:
        data = load(data_dir)
        h = data["hosts"].get(alias) or {
            "alias": alias,
            "added_at": _now_ms(),
            "capabilities": {},
        }
        h.update(alias=alias, label=label or h.get("label") or alias)
        if gpu_count is not None:
            h["gpu_count"] = int(gpu_count)
            h["gpus"] = gpus
        elif gpus is not None:
            h["gpus"] = gpus
        h.setdefault("capabilities", {})
        data["hosts"][alias] = h
        if not data.get("default_host"):
            data["default_host"] = alias
        _write(data, data_dir)
        return h


def remove_host(alias: str, data_dir: Path | str | None = None) -> bool:
    with _LOCK:
        data = load(data_dir)
        if alias not in data["hosts"]:
            return False
        del data["hosts"][alias]
        if data.get("default_host") == alias:
            data["default_host"] = next(iter(data["hosts"]), None)
        _write(data, data_dir)
        return True


def set_default(alias: str, data_dir: Path | str | None = None) -> bool:
    with _LOCK:
        data = load(data_dir)
        if alias not in data["hosts"]:
            return False
        data["default_host"] = alias
        _write(data, data_dir)
        return True


def default_host(data_dir: Path | str | None = None) -> str | None:
    return load(data_dir).get("default_host")


def set_capability(
    alias: str, cap: str, meta: dict[str, Any], data_dir: Path | str | None = None
) -> dict[str, Any]:
    with _LOCK:
        data = load(data_dir)
        h = data["hosts"].get(alias)
        if h is None:
            h = {
                "alias": alias,
                "added_at": _now_ms(),
                "capabilities": {},
            }
            data["hosts"][alias] = h
        m = dict(meta)
        m.setdefault("verified_at", _now_ms())
        h.setdefault("capabilities", {})[cap] = m
        if not data.get("default_host"):
            data["default_host"] = alias
        _write(data, data_dir)
        return h


def capability_host(
    cap: str, data_dir: Path | str | None = None
) -> tuple[str | None, dict[str, Any] | None]:
    data = load(data_dir)
    hosts = data.get("hosts", {})
    default = data.get("default_host")
    order = ([default] if default in hosts else []) + [a for a in hosts if a != default]
    for alias in order:
        cap_meta = (hosts.get(alias, {}).get("capabilities") or {}).get(cap)
        if cap_meta:
            return alias, cap_meta
    return None, None


class DataDirRegistry:
    """Compute host registry bound to a single ``data_dir``."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)

    def list_hosts(self) -> dict[str, Any]:
        return list_hosts(self.data_dir)

    def get_host(self, alias: str) -> dict[str, Any] | None:
        return get_host(alias, self.data_dir)

    def default_host(self) -> str | None:
        return default_host(self.data_dir)

    def set_capability(self, alias: str, cap: str, meta: dict[str, Any]) -> dict[str, Any]:
        return set_capability(alias, cap, meta, self.data_dir)

    def capability_host(self, cap: str) -> tuple[str | None, dict[str, Any] | None]:
        return capability_host(cap, self.data_dir)


# ---------------------------------------------------------------------------
# Single-user owner stubs for legacy team_policy / execution_principal calls
# ---------------------------------------------------------------------------

LOCAL_OWNER = "local"


def team_mode_active(*_args: Any, **_kwargs: Any) -> bool:
    return False


def current_principal(*_args: Any, **_kwargs: Any) -> str:
    return LOCAL_OWNER


def is_admin_only_surface(method: str = "", path: str = "") -> bool:
    del method, path
    return False


def may_change_instance_config(*_args: Any, **_kwargs: Any) -> bool:
    return True


def may_use_session(*_args: Any, **_kwargs: Any) -> bool:
    return True


def may_control_session(*_args: Any, **_kwargs: Any) -> bool:
    return True


def may_read_project(*_args: Any, **_kwargs: Any) -> bool:
    return True


def may_administer_project(*_args: Any, **_kwargs: Any) -> bool:
    return True


def may_use_memory_scope(*_args: Any, **_kwargs: Any) -> bool:
    return True


__all__ = [
    "ALL_STATES",
    "CANCELLED",
    "CANCEL_INDETERMINATE_REASONS",
    "DataDirRegistry",
    "FAILED",
    "INDETERMINATE_KINDS",
    "IllegalTransition",
    "LEGACY_STATUS_MAP",
    "LIVE_STATES",
    "LOCAL_OWNER",
    "QUEUED",
    "REASON_CANCEL_UNCONFIRMED",
    "REASON_DEADLINE",
    "REASON_HANDLE_CLOSED",
    "REASON_OUTPUTS_UNVERIFIED",
    "REASON_SUBMIT_INDETERMINATE",
    "REASON_SUBMIT_REJECTED",
    "REASON_USER_CANCELLED",
    "RUNNING",
    "STAGING",
    "SUBMITTED",
    "SUCCEEDED",
    "TERMINAL_STATES",
    "TIMED_OUT",
    "UNKNOWN",
    "add_host",
    "can_transition",
    "capability_host",
    "check_transition",
    "current_principal",
    "default_host",
    "get_host",
    "is_admin_only_surface",
    "is_known_alias",
    "is_live",
    "is_terminal",
    "list_hosts",
    "load",
    "may_administer_project",
    "may_change_instance_config",
    "may_control_session",
    "may_read_project",
    "may_use_memory_scope",
    "may_use_session",
    "remove_host",
    "save",
    "set_capability",
    "set_default",
    "ssh_config_aliases",
    "team_mode_active",
]
