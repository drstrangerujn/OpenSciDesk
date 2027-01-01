"""openscidesk/runtime/isolation.py - OS process isolation (IsolationPort).

Implements ``ProcessIsolation`` over:
- Linux ``bwrap`` (bubblewrap) with PID/IPC/UTS/cgroup/net namespaces,
  ``--cap-drop ALL``, ``--new-session``, ``--tmpfs /run``, sensitive home/workspace
  directory masking, ``--clearenv``, and an ``env -i`` wrapper so PID 1 never
  exposes parent environment secrets via ``/proc/1/environ``.
- macOS ``sandbox-exec`` (Seatbelt) with a deny-default SBPL profile, minimal
  system read allowlist, strict ``env -i --`` option separation, and no Mach/IPC
  or host-home read exposure.
- Clean ``"none"`` fallback when neither facility is available or usable so
  higher layers (e.g. Auto Mode) can enforce ``accept_no_sandbox``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from typing import Literal

from openscidesk.runtime.ports import IsolationPort, SandboxSpec

__all__ = [
    "IsolationError",
    "ProcessIsolation",
    "build_bwrap_argv",
    "build_seatbelt_profile",
    "kill_process_tree",
    "sanitized_wrapper_env",
    "wait_process_exit",
]

WhichFn = Callable[[str], str | None]
ProbeRunner = Callable[[Sequence[str]], int]

_VALID_NETWORK = frozenset({"none", "proxy"})
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_WRAPPER_PATH = "/usr/local/bin:/usr/bin:/bin"
_POLL_INTERVAL_S = 0.02
_POST_SIGKILL_WAIT_S = 0.5

_HOME_SENSITIVE_DIRS: tuple[str, ...] = (
    ".openscidesk",
    ".openai4s",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".secrets",
    ".config/gcloud",
)
_HOME_SENSITIVE_FILES: tuple[str, ...] = (
    ".netrc",
    ".env",
    ".pypirc",
    ".npmrc",
)
_WORKSPACE_SENSITIVE_NAMES: frozenset[str] = frozenset(
    {".openscidesk", ".openai4s", ".env", ".ssh", ".aws", ".gnupg"}
)
_SHARED_TMP_PATHS: frozenset[str] = frozenset({"/", "/tmp", "/private/tmp"})


class IsolationError(RuntimeError):
    """Raised when sandbox specification or isolation configuration is invalid."""


def sanitized_wrapper_env() -> dict[str, str]:
    """Return a minimal, secret-free environment for launching sandbox wrappers.

    Pass this as ``env=`` to ``subprocess`` / ``create_subprocess_exec`` whenever
    spawning ``bwrap`` or ``sandbox-exec`` so parent daemon secrets and dynamic
    linker variables (``LD_PRELOAD``, ``DYLD_*``) never reach the unsandboxed
    wrapper binary or leak into ``/proc/1/environ``.
    """
    return {"PATH": _WRAPPER_PATH, "LANG": "C.UTF-8"}


def _validate_path(raw: str, *, label: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise IsolationError(f"{label} path must be a non-empty string")
    if "\x00" in raw:
        raise IsolationError(f"{label} path contains NUL byte")
    return os.path.realpath(os.path.abspath(raw))


def _validate_env_pair(key: str, value: str) -> tuple[str, str]:
    if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key):
        raise IsolationError(f"invalid environment variable name: {key!r}")
    if not isinstance(value, str) or "\x00" in value:
        raise IsolationError(f"invalid environment variable value for {key!r}")
    return key, value


def _validate_spec_and_argv(argv: Sequence[str], spec: SandboxSpec) -> list[str]:
    cmd = list(argv)
    if not cmd:
        raise ValueError("argv must not be empty")
    for idx, item in enumerate(cmd):
        if not isinstance(item, str) or "\x00" in item:
            raise IsolationError(f"argv[{idx}] must be a string without NUL bytes")
    if spec.network not in _VALID_NETWORK:
        raise IsolationError(f"unsupported sandbox network mode: {spec.network!r}")
    return cmd


def _seatbelt_quote(value: str) -> str:
    if "\x00" in value:
        raise IsolationError("Seatbelt string cannot contain NUL bytes")
    chars: list[str] = []
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            chars.append("\\\\")
        elif ch == '"':
            chars.append('\\"')
        elif ch == "\n":
            chars.append("\\n")
        elif ch == "\r":
            chars.append("\\r")
        elif ch == "\t":
            chars.append("\\t")
        elif code < 0x20 or code == 0x7F:
            chars.append(f"\\x{code:02x}")
        else:
            chars.append(ch)
    return '"' + "".join(chars) + '"'


def _candidate_home_dirs() -> list[str]:
    raw_candidates: list[str] = []
    env_home = os.environ.get("HOME")
    if env_home:
        raw_candidates.append(env_home)
    try:
        expanded = os.path.expanduser("~")
        if expanded and expanded != "~":
            raw_candidates.append(expanded)
    except OSError:
        pass
    try:
        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir:
            raw_candidates.append(pw_dir)
    except (KeyError, OSError):
        pass

    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_candidates:
        try:
            resolved = os.path.realpath(os.path.abspath(raw))
        except OSError:
            continue
        if resolved != "/" and resolved not in seen and os.path.isdir(resolved):
            seen.add(resolved)
            out.append(resolved)
    return out


def _append_home_sensitive_masks(out: list[str]) -> None:
    masked: set[str] = set()
    for home in _candidate_home_dirs():
        for rel in _HOME_SENSITIVE_DIRS:
            candidate = os.path.join(home, rel)
            if os.path.islink(candidate) or not os.path.isdir(candidate):
                continue
            resolved = os.path.realpath(candidate)
            if resolved != "/" and resolved not in masked:
                masked.add(resolved)
                out.extend(["--tmpfs", resolved])
        for rel in _HOME_SENSITIVE_FILES:
            candidate = os.path.join(home, rel)
            if os.path.islink(candidate) or not os.path.isfile(candidate):
                continue
            resolved = os.path.realpath(candidate)
            if resolved not in masked:
                masked.add(resolved)
                out.extend(["--ro-bind", "/dev/null", resolved])


def _append_mount_sensitive_masks(out: list[str], mount_roots: Sequence[str]) -> None:
    masked: set[str] = set()
    for root in mount_roots:
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            low = entry.casefold()
            if low not in _WORKSPACE_SENSITIVE_NAMES and not low.startswith(".env."):
                continue
            full = os.path.join(root, entry)
            if os.path.islink(full) or full in masked:
                continue
            if os.path.isdir(full):
                masked.add(full)
                out.extend(["--tmpfs", full])
            elif os.path.isfile(full):
                masked.add(full)
                out.extend(["--ro-bind", "/dev/null", full])


def build_bwrap_argv(
    bwrap_path: str, argv: Sequence[str], spec: SandboxSpec
) -> list[str]:
    """Construct the hardened Linux bubblewrap command line.

    Prefixes ``/usr/bin/env -i --`` so ``bwrap`` PID 1 starts with an empty
    environment (preventing ``/proc/1/environ`` leakage even if a caller forgets
    ``env=sanitized_wrapper_env()``), drops all capabilities, isolates PID, IPC,
    UTS, cgroup, session, and network namespaces (failing closed for both
    ``network="none"`` and unbridged ``network="proxy"``), masks ``/run`` and
    sensitive home/workspace credential paths, and passes ``spec.env`` only
    inside the sandbox via ``--clearenv`` + ``--setenv``.
    """
    cmd_tail = _validate_spec_and_argv(argv, spec)
    out: list[str] = [
        "/usr/bin/env",
        "-i",
        "--",
        bwrap_path,
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--unshare-net",
        "--cap-drop",
        "ALL",
        "--new-session",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--tmpfs",
        "/run",
    ]
    if os.path.isdir("/var/tmp") and not os.path.islink("/var/tmp"):
        out.extend(["--tmpfs", "/var/tmp"])
    out.extend(
        [
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
        ]
    )
    _append_home_sensitive_masks(out)

    resolved_rw: list[str] = []
    for raw_rw in spec.rw:
        resolved = _validate_path(raw_rw, label="rw")
        resolved_rw.append(resolved)
        out.extend(["--bind", resolved, resolved])

    resolved_ro: list[str] = []
    for raw_ro in spec.ro:
        resolved = _validate_path(raw_ro, label="ro")
        resolved_ro.append(resolved)
        out.extend(["--ro-bind", resolved, resolved])

    _append_mount_sensitive_masks(out, (*resolved_rw, *resolved_ro))

    out.append("--clearenv")
    for key in sorted(spec.env):
        k, v = _validate_env_pair(key, spec.env[key])
        out.extend(["--setenv", k, v])
    out.append("--")
    out.extend(cmd_tail)
    return out


def build_seatbelt_profile(
    spec: SandboxSpec, *, tmp_dir: str | None = None
) -> str:
    """Build a deny-default macOS Seatbelt (SBPL) profile for ``sandbox-exec``.

    Denies everything by default (blocking host ``$HOME`` secret reads, shared
    ``/tmp`` writes, AppleEvents/LaunchServices/Mach IPC escapes, and direct
    host/loopback/metadata networking for both ``"none"`` and unbridged
    ``"proxy"`` modes), then explicitly allows only minimal system runtime
    reads, standard null/zero/tty devices, an optional dedicated private temp
    directory, and explicit ``spec.rw`` / ``spec.ro`` paths.
    """
    if spec.network not in _VALID_NETWORK:
        raise IsolationError(f"unsupported sandbox network mode: {spec.network!r}")
    lines: list[str] = [
        "(version 1)",
        "(deny default)",
        "(allow process-fork)",
        "(allow process-exec*)",
        "(allow signal (target self))",
        "(allow sysctl-read)",
        "(allow file-read-metadata)",
        (
            "(allow file-read* "
            '(literal "/") '
            '(subpath "/usr") '
            '(subpath "/bin") '
            '(subpath "/sbin") '
            '(subpath "/System") '
            '(subpath "/Library/Frameworks") '
            '(subpath "/Library/Developer/CommandLineTools") '
            '(subpath "/private/var/db/dyld") '
            '(subpath "/dev"))'
        ),
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty"))',
    ]

    private_tmp = tmp_dir
    if private_tmp is None:
        env_tmp = spec.env.get("TMPDIR")
        if env_tmp:
            cand = os.path.realpath(os.path.abspath(env_tmp))
            if cand not in _SHARED_TMP_PATHS:
                private_tmp = cand
    if private_tmp is not None:
        resolved_tmp = _validate_path(private_tmp, label="tmp_dir")
        if resolved_tmp in _SHARED_TMP_PATHS:
            raise IsolationError(f"shared temp dir not allowed in Seatbelt profile: {resolved_tmp!r}")
        q_tmp = _seatbelt_quote(resolved_tmp)
        lines.append(f"(allow file-read* (subpath {q_tmp}))")
        lines.append(f"(allow file-write* (subpath {q_tmp}))")

    seen_rw: set[str] = set()
    for raw_rw in spec.rw:
        resolved = _validate_path(raw_rw, label="rw")
        for candidate in dict.fromkeys((os.path.abspath(raw_rw), resolved)):
            if candidate not in seen_rw:
                seen_rw.add(candidate)
                q = _seatbelt_quote(candidate)
                lines.append(f"(allow file-read* (subpath {q}))")
                lines.append(f"(allow file-write* (subpath {q}))")

    seen_ro: set[str] = set()
    for raw_ro in spec.ro:
        resolved = _validate_path(raw_ro, label="ro")
        for candidate in dict.fromkeys((os.path.abspath(raw_ro), resolved)):
            if candidate not in seen_ro:
                seen_ro.add(candidate)
                q = _seatbelt_quote(candidate)
                lines.append(f"(allow file-read* (subpath {q}))")
                lines.append(f"(deny file-write* (subpath {q}))")

    # Always deny direct network (fail-closed for both "none" and unbridged "proxy").
    lines.append("(deny network*)")
    return "\n".join(lines) + "\n"


def _build_seatbelt_argv(
    sandbox_exec_path: str, argv: Sequence[str], spec: SandboxSpec
) -> list[str]:
    cmd_tail = _validate_spec_and_argv(argv, spec)
    profile = build_seatbelt_profile(spec)
    env_pairs: list[str] = []
    for key in sorted(spec.env):
        k, v = _validate_env_pair(key, spec.env[key])
        env_pairs.append(f"{k}={v}")
    return [
        sandbox_exec_path,
        "-p",
        profile,
        "/usr/bin/env",
        "-i",
        "--",
        *env_pairs,
        *cmd_tail,
    ]


def _proc_stat_entry(pid: int) -> tuple[str, int, int, int] | None:
    """Return ``(state, ppid, pgrp, starttime)`` from Linux ``/proc/<pid>/stat``."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read()
    except OSError:
        return None
    rparen = data.rfind(")")
    if rparen == -1:
        return None
    fields = data[rparen + 2 :].split()
    if len(fields) < 20:
        return None
    try:
        return fields[0], int(fields[1]), int(fields[2]), int(fields[19])
    except ValueError:
        return None


def _ps_has_non_zombie(flag: str, value: int) -> bool | None:
    """Cross-platform non-/proc zombie detection via ``ps`` (macOS / BSD)."""
    try:
        proc = subprocess.run(
            ["ps", "-o", "state=", flag, str(value)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.0,
            env=sanitized_wrapper_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return False
    states = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not states:
        return False
    return any(not st.startswith(("Z", "X")) for st in states)


def _pgid_has_live_members(pgid: int) -> bool:
    """Return True if process group ``pgid`` still has at least one non-zombie member."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    if not os.path.isdir("/proc"):
        ps_live = _ps_has_non_zombie("-g", pgid)
        return True if ps_live is None else ps_live
    try:
        entries = os.listdir("/proc")
    except OSError:
        return True
    found_any = False
    for entry in entries:
        if not entry.isdigit():
            continue
        parsed = _proc_stat_entry(int(entry))
        if parsed is None:
            continue
        state, _ppid, member_pgid, _start = parsed
        if member_pgid == pgid:
            found_any = True
            if state not in ("Z", "X"):
                return True
    if found_any:
        return False
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _pid_is_live(pid: int, *, expected_starttime: int | None = None) -> bool:
    """Return True if ``pid`` is alive, not a zombie, and matches ``expected_starttime``."""
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    if os.path.isdir("/proc"):
        parsed = _proc_stat_entry(pid)
        if parsed is None:
            return False
        state, _ppid, _pgrp, starttime = parsed
        if expected_starttime is not None and starttime != expected_starttime:
            return False
        return state not in ("Z", "X")
    ps_live = _ps_has_non_zombie("-p", pid)
    return True if ps_live is None else ps_live


def _linux_descendants(root_pid: int) -> list[tuple[int, int, int]]:
    """Return ``[(pid, pgrp, starttime), ...]`` for descendants of ``root_pid``."""
    if not os.path.isdir("/proc"):
        return []
    children_by_ppid: dict[int, list[tuple[int, int, int]]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        p = int(entry)
        parsed = _proc_stat_entry(p)
        if parsed is None:
            continue
        _state, ppid, pgrp, starttime = parsed
        children_by_ppid.setdefault(ppid, []).append((p, pgrp, starttime))
    out: list[tuple[int, int, int]] = []
    stack = list(children_by_ppid.get(root_pid, ()))
    seen: set[int] = {root_pid}
    while stack:
        cur, cur_pgrp, cur_start = stack.pop()
        if cur in seen or cur <= 1:
            continue
        seen.add(cur)
        out.append((cur, cur_pgrp, cur_start))
        stack.extend(children_by_ppid.get(cur, ()))
    return out


def _safe_kill_pid(pid: int, sig: int, *, expected_starttime: int | None = None) -> None:
    if expected_starttime is not None and os.path.isdir("/proc"):
        parsed = _proc_stat_entry(pid)
        if parsed is None or parsed[3] != expected_starttime:
            return
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def kill_process_tree(pid: int, grace_s: float = 2.0) -> None:
    """Terminate a process group and escaped descendants cleanly with SIGTERM then SIGKILL.

    Refuses ``pid <= 1``. Safe on already-exited PIDs and ``PermissionError``.
    Avoids signaling the caller's own process group and guards against PID reuse
    using Linux ``/proc/<pid>/stat`` starttimes where available.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        raise ValueError(f"refusing to signal invalid pid: {pid!r}")
    grace = max(0.0, float(grace_s))
    self_pgid = os.getpgrp()

    root_stat = _proc_stat_entry(pid) if os.path.isdir("/proc") else None
    root_start = root_stat[3] if root_stat is not None else None
    descendants = _linux_descendants(pid)

    pgid: int | None = None
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        # Leader may have exited and been reaped while group members remain.
        if pid != self_pgid:
            try:
                os.killpg(pid, 0)
            except (ProcessLookupError, PermissionError):
                if not descendants:
                    return
            else:
                pgid = pid
        elif not descendants:
            return
    except PermissionError:
        return

    if pgid is not None and pgid > 1 and pgid != self_pgid:
        # Also track descendants that escaped via setsid()/setpgid() into other groups.
        escaped = [
            (d_pid, d_start)
            for d_pid, d_pgrp, d_start in reversed(descendants)
            if d_pgrp != pgid and d_pgrp != self_pgid
        ]
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        for d_pid, d_start in escaped:
            _safe_kill_pid(d_pid, signal.SIGTERM, expected_starttime=d_start)

        def _any_remaining() -> bool:
            if _pgid_has_live_members(pgid):
                return True
            return any(_pid_is_live(dp, expected_starttime=ds) for dp, ds in escaped)

        deadline = time.monotonic() + grace
        while _any_remaining():
            if time.monotonic() >= deadline:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                for d_pid, d_start in escaped:
                    _safe_kill_pid(d_pid, signal.SIGKILL, expected_starttime=d_start)
                kill_deadline = time.monotonic() + _POST_SIGKILL_WAIT_S
                while _any_remaining() and time.monotonic() < kill_deadline:
                    time.sleep(_POLL_INTERVAL_S)
                return
            time.sleep(_POLL_INTERVAL_S)
        return

    # Fallback when child shares caller's process group: never killpg(self_pgid).
    targets: list[tuple[int, int | None]] = [
        (d_pid, d_start) for d_pid, _d_pgrp, d_start in reversed(descendants)
    ]
    targets.append((pid, root_start))
    for target_pid, target_start in targets:
        _safe_kill_pid(target_pid, signal.SIGTERM, expected_starttime=target_start)
    deadline = time.monotonic() + grace
    while any(_pid_is_live(t, expected_starttime=st) for t, st in targets):
        if time.monotonic() >= deadline:
            extra = [
                (d_pid, d_start)
                for d_pid, _d_pgrp, d_start in reversed(_linux_descendants(pid))
            ]
            seen_pids: set[int] = set()
            for target_pid, target_start in (*extra, *targets):
                if target_pid in seen_pids:
                    continue
                seen_pids.add(target_pid)
                _safe_kill_pid(target_pid, signal.SIGKILL, expected_starttime=target_start)
            kill_deadline = time.monotonic() + _POST_SIGKILL_WAIT_S
            while (
                any(_pid_is_live(t, expected_starttime=st) for t, st in targets)
                and time.monotonic() < kill_deadline
            ):
                time.sleep(_POLL_INTERVAL_S)
            return
        time.sleep(_POLL_INTERVAL_S)


def _default_probe_runner(cmd: Sequence[str]) -> int:
    try:
        completed = subprocess.run(
            list(cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            env=sanitized_wrapper_env(),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 1
    return completed.returncode


class ProcessIsolation:
    """``IsolationPort`` backed by Linux ``bwrap`` or macOS ``sandbox-exec``."""

    def __init__(
        self,
        *,
        platform: str | None = None,
        which: WhichFn | None = None,
        probe: bool = True,
        probe_runner: ProbeRunner | None = None,
    ) -> None:
        self._platform = (platform or sys.platform).lower()
        self._which: WhichFn = which or shutil.which
        self._probe_runner: ProbeRunner = probe_runner or _default_probe_runner
        self._backend: Literal["bwrap", "sandbox-exec", "none"] = "none"
        self._executable: str | None = None
        self._level: Literal["enforced", "partial", "none"] = "none"
        self._detail: str = "uninitialized"
        self._detect(probe=probe)

    @property
    def backend(self) -> Literal["bwrap", "sandbox-exec", "none"]:
        return self._backend

    @property
    def detail(self) -> str:
        return self._detail

    def _detect(self, *, probe: bool) -> None:
        if self._platform.startswith("linux"):
            exe = self._which("bwrap")
            if not exe:
                self._backend = "none"
                self._level = "none"
                self._detail = "bwrap not found in PATH"
                return
            if probe:
                probe_cmd = build_bwrap_argv(
                    exe,
                    ["/bin/sh", "-c", ":"],
                    SandboxSpec(rw=(), network="none", env={"PATH": "/usr/bin:/bin"}),
                )
                rc = self._probe_runner(probe_cmd)
                if rc != 0:
                    self._backend = "none"
                    self._level = "none"
                    self._detail = f"bwrap probe failed (exit {rc})"
                    return
            self._backend = "bwrap"
            self._executable = exe
            self._level = "enforced"
            self._detail = f"bwrap active ({exe})"
            return

        if self._platform == "darwin":
            exe = self._which("sandbox-exec")
            if not exe:
                self._backend = "none"
                self._level = "none"
                self._detail = "sandbox-exec not found"
                return
            if probe:
                probe_cmd = _build_seatbelt_argv(
                    exe,
                    ["/bin/sh", "-c", ":"],
                    SandboxSpec(rw=(), network="none", env={"PATH": "/usr/bin:/bin"}),
                )
                rc = self._probe_runner(probe_cmd)
                if rc != 0:
                    self._backend = "none"
                    self._level = "none"
                    self._detail = f"sandbox-exec probe failed (exit {rc})"
                    return
            self._backend = "sandbox-exec"
            self._executable = exe
            self._level = "enforced"
            self._detail = f"sandbox-exec active ({exe})"
            return

        self._backend = "none"
        self._level = "none"
        self._detail = f"no OS sandbox backend for platform {self._platform!r}"

    def level(self) -> Literal["enforced", "partial", "none"]:
        return self._level

    def wrap(self, argv: Sequence[str], spec: SandboxSpec) -> list[str]:
        if self._backend == "bwrap" and self._executable is not None:
            return build_bwrap_argv(self._executable, argv, spec)
        if self._backend == "sandbox-exec" and self._executable is not None:
            return _build_seatbelt_argv(self._executable, argv, spec)
        return _validate_spec_and_argv(argv, spec)

    def kill_tree(self, pid: int, grace_s: float = 2.0) -> None:
        kill_process_tree(pid, grace_s=grace_s)


async def wait_process_exit(
    proc: asyncio.subprocess.Process, *, poll_s: float = 0.05
) -> int:
    """Return the child exit code as soon as the process exits, even if a
    descendant inherited stdout/stderr pipes (Python < 3.14 blocks proc.wait()
    until all pipe transports close)."""
    if proc.returncode is not None:
        return proc.returncode
    wait_task = asyncio.create_task(proc.wait())
    try:
        while not wait_task.done():
            if proc.returncode is not None:
                return proc.returncode
            try:
                return await asyncio.wait_for(asyncio.shield(wait_task), timeout=poll_s)
            except asyncio.TimeoutError:
                if proc.returncode is not None:
                    return proc.returncode
        return wait_task.result()
    finally:
        if not wait_task.done():
            wait_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, BaseException):
                await wait_task


# Static conformance check helper (runtime-free, verified by typecheck/tests).
_PORT_CHECK: type[IsolationPort] = IsolationPort
