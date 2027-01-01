"""Dedicated security regression tests covering all 7 P0 and 16 P1 audit findings."""

from __future__ import annotations

import asyncio
import gzip
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
import tracemalloc
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from openscidesk.api.app import create_app
from openscidesk.api.security import (
    SESSION_COOKIE_NAME,
    ApiHttpError,
    SecurityConfig,
    SecurityMiddleware,
    check_optional_if_match,
    parse_host_header,
    require_if_match,
)
from openscidesk.api.ws import CLOSE_FORBIDDEN_ORIGIN
from openscidesk.runtime import isolation as isolation_mod
from openscidesk.runtime.credentials import CredentialStoreError, FileCredentialStore
from openscidesk.runtime.egress import (
    EgressBlockedError,
    EgressClient,
    EgressTooLargeError,
)
from openscidesk.runtime.host import (
    ConflictError,
    LocalHost,
    PathEscapeError,
    SensitivePathError,
    UnsafeRegexError,
    validate_safe_regex,
)
from openscidesk.runtime.isolation import (
    IsolationError,
    ProcessIsolation,
    _build_seatbelt_argv,
    build_bwrap_argv,
    build_seatbelt_profile,
    kill_process_tree,
    sanitized_wrapper_env,
)
from openscidesk.runtime.kernel.manager import LocalKernelManager
from openscidesk.runtime.ports import SandboxSpec
from openscidesk.store import StoreDB

BASE_URL = "http://127.0.0.1:8765"
WS_URL = "ws://127.0.0.1:8765/v2/ws"
ORIGIN = "http://127.0.0.1:8765"
PUBLIC_IP = "93.184.216.34"


async def _public_resolver(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _make_mock_egress(handler: Any, **kwargs: Any) -> EgressClient:
    return EgressClient(
        transport=httpx.MockTransport(handler),
        resolver=_public_resolver,
        **kwargs,
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            text = stat_path.read_text("utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1:
                fields = text[rparen + 2 :].split()
                if fields and fields[0] in ("Z", "X"):
                    return False
        except OSError:
            return False
    return True


# ---------------------------------------------------------------------------
# P0-1..P0-4 & P1-1..P1-3: isolation.py (+ kernel/manager.py wrapper env)
# ---------------------------------------------------------------------------


def test_p0_1_sanitized_wrapper_env_and_bwrap_proc1_environ_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DUMMY_PARENT_SECRET", "should_never_leak_into_sandbox")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/nonexistent_preload.so")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/tmp/nonexistent.dylib")

    clean = sanitized_wrapper_env()
    assert set(clean.keys()) == {"PATH", "LANG"}
    assert "DUMMY_PARENT_SECRET" not in clean
    assert "LD_PRELOAD" not in clean
    assert "DYLD_INSERT_LIBRARIES" not in clean

    if sys.platform.startswith("linux") and shutil.which("bwrap") is not None:
        iso = ProcessIsolation()
        if iso.level() == "enforced":
            spec = SandboxSpec(
                rw=(str(tmp_path),),
                network="none",
                env={"PATH": "/usr/bin:/bin", "ALLOWED_ONLY": "yes"},
            )
            cmd = iso.wrap(
                [
                    "/bin/sh",
                    "-c",
                    "cat /proc/1/environ /proc/1/task/1/environ 2>/dev/null; echo :END:$ALLOWED_ONLY",
                ],
                spec,
            )
            # Even if a caller passes a polluted env directly, env -i protects PID 1.
            polluted = dict(os.environ)
            polluted["DUMMY_PARENT_SECRET"] = "should_never_leak_into_sandbox"
            polluted.pop("LD_PRELOAD", None)
            res = subprocess.run(cmd, env=polluted, capture_output=True, text=True, timeout=10.0)
            assert res.returncode == 0, res.stderr
            assert "DUMMY_PARENT_SECRET" not in res.stdout
            assert "should_never_leak_into_sandbox" not in res.stdout
            assert ":END:yes" in res.stdout

            # And with sanitized_wrapper_env() directly:
            res2 = subprocess.run(
                cmd, env=sanitized_wrapper_env(), capture_output=True, text=True, timeout=10.0
            )
            assert res2.returncode == 0, res2.stderr
            assert "DUMMY_PARENT_SECRET" not in res2.stdout


def test_p0_1_kernel_manager_uses_sanitized_wrapper_env_when_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_env: list[dict[str, str] | None] = []

    class _FakeEnforcedIsolation:
        def level(self) -> str:
            return "enforced"

        def wrap(self, argv: Any, spec: SandboxSpec) -> list[str]:
            return list(argv)

        def kill_tree(self, pid: int, grace_s: float = 2.0) -> None:
            pass

    real_exec = asyncio.create_subprocess_exec

    async def _spy_exec(*args: Any, **kwargs: Any) -> Any:
        captured_env.append(kwargs.get("env"))
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spy_exec)

    async def _run() -> None:
        mgr = LocalKernelManager(
            isolation=_FakeEnforcedIsolation(),  # type: ignore[arg-type]
            python_executable=sys.executable,
        )
        sandbox = SandboxSpec(
            rw=(str(tmp_path),),
            network="none",
            env={"LD_PRELOAD": "/tmp/evil.so", "SYNTH_SECRET": "val"},
        )
        try:
            await mgr.start("k_env_check", "python", "default", sandbox)
        finally:
            await mgr.stop_all()

    asyncio.run(_run())
    assert len(captured_env) == 1
    assert captured_env[0] == sanitized_wrapper_env()


def test_p0_2_and_p1_3_bwrap_hardening_caps_run_and_sensitive_masks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "fake_home"
    for name in (".openscidesk", ".openai4s", ".ssh", ".aws", ".gnupg"):
        d = fake_home / name
        d.mkdir(parents=True)
        (d / "secret.txt").write_text("dummy-secret-content", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "visible.txt").write_text("ok-data", encoding="utf-8")
    (ws / ".env").write_text("API_KEY=dummy-value", encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    cmd = build_bwrap_argv(
        "/usr/bin/bwrap",
        ["/bin/true"],
        SandboxSpec(rw=(str(ws),), network="none", env={"PATH": "/usr/bin:/bin"}),
    )
    joined = " ".join(cmd)
    for flag in (
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup-try",
        "--unshare-net",
        "--cap-drop ALL",
        "--new-session",
        "--tmpfs /run",
    ):
        assert flag in joined
    assert "--remount-ro /run" not in joined
    for name in (".openscidesk", ".openai4s", ".ssh", ".aws", ".gnupg"):
        masked = os.path.realpath(str(fake_home / name))
        assert f"--tmpfs {masked}" in joined
    assert f"--ro-bind /dev/null {os.path.realpath(str(ws / '.env'))}" in joined

    if sys.platform.startswith("linux") and shutil.which("bwrap") is not None:
        iso = ProcessIsolation()
        if iso.level() == "enforced":
            live_cmd = iso.wrap(
                [
                    "/bin/sh",
                    "-c",
                    (
                        "grep '^CapEff:' /proc/self/status; "
                        f"echo RUN_COUNT=$(ls -A /run | wc -l); "
                        f"cat {fake_home}/.ssh/secret.txt 2>/dev/null || echo SSH_MASKED; "
                        f"cat {fake_home}/.openscidesk/secret.txt 2>/dev/null || echo OSD_MASKED; "
                        f"cat {ws}/.env 2>/dev/null || echo ENV_MASKED; "
                        f"cat {ws}/visible.txt"
                    ),
                ],
                SandboxSpec(rw=(str(ws),), network="none", env={"PATH": "/usr/bin:/bin"}),
            )
            res = subprocess.run(
                live_cmd, env=sanitized_wrapper_env(), capture_output=True, text=True, timeout=10.0
            )
            assert res.returncode == 0, res.stderr
            assert "0000000000000000" in res.stdout
            assert "RUN_COUNT=0" in res.stdout
            assert "SSH_MASKED" in res.stdout
            assert "OSD_MASKED" in res.stdout
            assert "dummy-secret-content" not in res.stdout
            assert "dummy-value" not in res.stdout
            assert "ok-data" in res.stdout


def test_p0_3_network_proxy_does_not_fail_open(tmp_path: Path) -> None:
    cmd = build_bwrap_argv(
        "/usr/bin/bwrap",
        ["/bin/true"],
        SandboxSpec(rw=(str(tmp_path),), network="proxy", env={}),
    )
    assert "--unshare-net" in cmd

    sbpl = build_seatbelt_profile(SandboxSpec(rw=(str(tmp_path),), network="proxy", env={}))
    assert "(deny network*)" in sbpl

    if sys.platform.startswith("linux") and shutil.which("bwrap") is not None:
        iso = ProcessIsolation()
        if iso.level() == "enforced":
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            try:
                probe_code = (
                    "import socket, sys\n"
                    "s = socket.socket()\n"
                    "s.settimeout(1.0)\n"
                    f"try:\n s.connect(('127.0.0.1', {port})); print('CONNECTED'); sys.exit(9)\n"
                    "except OSError:\n print('BLOCKED')\n"
                )
                live = iso.wrap(
                    [sys.executable, "-c", probe_code],
                    SandboxSpec(rw=(str(tmp_path),), network="proxy", env={"PATH": "/usr/bin:/bin"}),
                )
                res = subprocess.run(
                    live, env=sanitized_wrapper_env(), capture_output=True, text=True, timeout=10.0
                )
                assert res.returncode == 0, res.stderr
                assert "BLOCKED" in res.stdout
                assert "CONNECTED" not in res.stdout
            finally:
                sock.close()


def test_p0_4_seatbelt_profile_is_deny_default_and_scoped(tmp_path: Path) -> None:
    priv_tmp = tmp_path / "private_tmp"
    priv_tmp.mkdir()
    rw_dir = tmp_path / "rw"
    ro_dir = tmp_path / "rw" / "ro"
    ro_dir.mkdir(parents=True)

    spec = SandboxSpec(
        rw=(str(rw_dir),),
        ro=(str(ro_dir),),
        network="none",
        env={"PATH": "/usr/bin:/bin"},
    )
    profile = build_seatbelt_profile(spec, tmp_dir=str(priv_tmp))
    assert profile.startswith("(version 1)\n(deny default)\n")
    assert "(allow default)" not in profile
    assert "mach-lookup" not in profile
    assert '(subpath "/private/tmp")' not in profile
    assert '(subpath "/tmp")' not in profile
    assert f'(allow file-write* (subpath "{os.path.realpath(str(priv_tmp))}"))' in profile
    assert f'(allow file-write* (subpath "{os.path.realpath(str(rw_dir))}"))' in profile
    assert f'(deny file-write* (subpath "{os.path.realpath(str(ro_dir))}"))' in profile
    assert "(deny network*)" in profile

    with pytest.raises(IsolationError):
        build_seatbelt_profile(spec, tmp_dir="/tmp")


def test_p1_1_env_key_rejects_option_injection_and_seatbelt_double_dash() -> None:
    for bad_key in ("-S", "-u", "-P", "--unset", "1BAD", "A=B", "A B", ""):
        spec = SandboxSpec(rw=("/tmp/ws",), network="none", env={bad_key: "val"})
        with pytest.raises(IsolationError):
            build_bwrap_argv("/usr/bin/bwrap", ["/bin/true"], spec)
        with pytest.raises(IsolationError):
            _build_seatbelt_argv("/usr/bin/sandbox-exec", ["/bin/true"], spec)

    good = _build_seatbelt_argv(
        "/usr/bin/sandbox-exec",
        ["/bin/true"],
        SandboxSpec(rw=("/tmp/ws",), network="none", env={"SAFE_KEY": "1"}),
    )
    assert good[3:] == ["/usr/bin/env", "-i", "--", "SAFE_KEY=1", "/bin/true"]


def test_p1_2_kill_process_tree_permission_error_setsid_and_zombie_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. PermissionError on os.killpg is handled cleanly (no crash).
    monkeypatch.setattr(os, "getpgid", lambda _pid: 999_888)
    monkeypatch.setattr(
        os, "killpg", lambda _pgid, _sig: (_ for _ in ()).throw(PermissionError("denied"))
    )
    kill_process_tree(999_888, grace_s=0.05)
    monkeypatch.undo()

    # 2. setsid() grandchild escaping process group is also terminated on Linux.
    if sys.platform.startswith("linux"):
        pid_file = tmp_path / "escaped.pid"
        code = (
            "import os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import os, time; os.setsid(); time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            text=True,
        )
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "READY"
        escaped_pid = int(pid_file.read_text("utf-8").strip())
        # Give grandchild a brief moment to complete os.setsid().
        time.sleep(0.15)
        assert _pid_alive(escaped_pid)

        kill_process_tree(proc.pid, grace_s=0.2)
        proc.wait(timeout=2.0)
        assert not _pid_alive(proc.pid)
        assert not _pid_alive(escaped_pid)

    # 3. Non-/proc (macOS/BSD) zombie detection via ps avoids hanging on zombies.
    monkeypatch.setattr(os, "killpg", lambda _pgid, _sig: None)
    monkeypatch.setattr(os.path, "isdir", lambda p: False if p == "/proc" else True)
    monkeypatch.setattr(
        isolation_mod, "_ps_has_non_zombie", lambda flag, val: False
    )
    assert isolation_mod._pgid_has_live_members(12345) is False


# ---------------------------------------------------------------------------
# P0-5..P0-7 & P1-4..P1-6: host.py
# ---------------------------------------------------------------------------


def test_p0_5_bash_launcher_env_isolated_and_unsandboxed_strips_loader_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    # Case A: Isolated -> launcher gets sanitized_wrapper_env(), NEVER sandbox.env.
    captured_launcher_envs: list[dict[str, str] | None] = []
    captured_wrapped_specs: list[SandboxSpec] = []

    class _FakeEnforced:
        def level(self) -> str:
            return "enforced"

        def wrap(self, argv: Any, spec: SandboxSpec) -> list[str]:
            captured_wrapped_specs.append(spec)
            return list(argv)

        def kill_tree(self, pid: int, grace_s: float = 2.0) -> None:
            kill_process_tree(pid, grace_s=grace_s)

    real_exec = asyncio.create_subprocess_exec

    async def _spy_exec(*args: Any, **kwargs: Any) -> Any:
        captured_launcher_envs.append(kwargs.get("env"))
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spy_exec)

    async def _run_isolated() -> None:
        host = LocalHost(ws, isolation=_FakeEnforced())  # type: ignore[arg-type]
        spec = SandboxSpec(
            rw=(str(ws),),
            network="none",
            env={"LD_PRELOAD": "/tmp/evil.so", "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib", "OK": "1"},
        )
        events = [ev async for ev in host.bash("echo hi", cwd="", timeout_s=5.0, sandbox=spec)]
        assert events[-1].code == 0

    asyncio.run(_run_isolated())
    assert captured_launcher_envs == [sanitized_wrapper_env()]
    assert captured_wrapped_specs[0].env["OK"] == "1"

    # Case B: Unsandboxed (level == "none") -> strips LD_PRELOAD / DYLD_* / BASH_ENV.
    monkeypatch.undo()

    async def _run_unsandboxed() -> None:
        host = LocalHost(ws, isolation=None)
        spec = SandboxSpec(
            rw=(str(ws),),
            network="none",
            env={"LD_PRELOAD": "/tmp/evil.so", "BASH_ENV": "/tmp/evil.sh", "SAFE": "ok"},
        )
        events = [
            ev
            async for ev in host.bash(
                'echo "LD=$LD_PRELOAD BE=$BASH_ENV S=$SAFE"',
                cwd="",
                timeout_s=5.0,
                sandbox=spec,
            )
        ]
        out = "".join(e.text for e in events if e.kind == "stdout").strip()
        assert out == "LD= BE= S=ok"

    asyncio.run(_run_unsandboxed())


def test_p0_6_bash_resolves_symlinks_before_sensitive_check_and_confines_rw(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    fake_ssh = tmp_path / ".ssh"
    fake_ssh.mkdir()
    link_to_ssh = tmp_path / "innocent_link"
    link_to_ssh.symlink_to(fake_ssh)

    host = LocalHost(ws)

    async def _run() -> None:
        # Symlink to .ssh in ro -> SensitivePathError
        with pytest.raises(SensitivePathError):
            async for _ in host.bash(
                "true", cwd="", timeout_s=5.0,
                sandbox=SandboxSpec(rw=(str(ws),), ro=(str(link_to_ssh),), network="none"),
            ):
                pass
        # Symlink to .ssh in rw -> SensitivePathError
        with pytest.raises(SensitivePathError):
            async for _ in host.bash(
                "true", cwd="", timeout_s=5.0,
                sandbox=SandboxSpec(rw=(str(link_to_ssh),), network="none"),
            ):
                pass
        # Outside dir in rw -> PathEscapeError
        with pytest.raises(PathEscapeError):
            async for _ in host.bash(
                "true", cwd="", timeout_s=5.0,
                sandbox=SandboxSpec(rw=(str(outside),), network="none"),
            ):
                pass
        # Parent dir containing workspace in rw -> PathEscapeError
        with pytest.raises(PathEscapeError):
            async for _ in host.bash(
                "true", cwd="", timeout_s=5.0,
                sandbox=SandboxSpec(rw=(str(tmp_path),), network="none"),
            ):
                pass
        # Root "/" in ro -> SensitivePathError
        with pytest.raises(SensitivePathError):
            async for _ in host.bash(
                "true", cwd="", timeout_s=5.0,
                sandbox=SandboxSpec(rw=(str(ws),), ro=("/",), network="none"),
            ):
                pass

    asyncio.run(_run())


@pytest.mark.parametrize(
    "bypass_pattern",
    [
        "(?>((a+)+)b)",          # P0-7 bypass 1: ATOMIC_GROUP nested quantifier
        r"(?>(a)\1)",            # P0-7 bypass 1: ATOMIC_GROUP backreference
        "(?i)(a|Aa)+b",          # P0-7 bypass 2: global (?i) branch overlap
        "(?i:a|Aa)+b",           # P0-7 bypass 2: scoped (?i:...) branch overlap
        "a+a+a+a+a+a+a+a+b",     # P0-7 bypass 3: chained unbounded quantifiers
        "(a+)(a+)b",             # P0-7 bypass 3: grouped adjacent overlapping repeats
        "a+b?a+c",               # P0-7 bypass 3: overlapping repeats across nullable atom
        "a{1,20}" * 8 + "b",     # P0-7 bypass 3: chained finite variable quantifiers
        "((a{100}){100}){100}",  # P0-7 bypass 4: nested fixed quantifiers
    ],
)
def test_p0_7_validate_safe_regex_blocks_all_4_redos_bypasses(bypass_pattern: str) -> None:
    t0 = time.monotonic()
    with pytest.raises(UnsafeRegexError):
        validate_safe_regex(bypass_pattern)
    assert time.monotonic() - t0 < 0.05


def test_p0_7_safe_patterns_allowed_and_grep_deadline_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for ok_pat in (r"def\s+\w+\(", r"(foo|bar)+", r"HR\s*=\s*\d+\.\d+", r"(?i)(foo|bar)+"):
        assert validate_safe_regex(ok_pat) is not None

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.txt").write_text("line\n" * 600, encoding="utf-8")
    host = LocalHost(ws, grep_timeout_s=0.05)

    calls = 0
    real_mono = time.monotonic

    def _advancing_monotonic() -> float:
        nonlocal calls
        calls += 1
        return real_mono() + (10.0 if calls > 2 else 0.0)

    monkeypatch.setattr("openscidesk.runtime.host.time.monotonic", _advancing_monotonic)
    with pytest.raises(TimeoutError):
        asyncio.run(host.grep("line", "big.txt"))


def test_p1_4_workspace_fifo_rejected_without_hang_or_write_lock_deadlock(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    os.mkfifo(ws / "hang.fifo")
    host = LocalHost(ws)

    async def _run() -> None:
        t0 = time.monotonic()
        with pytest.raises(PathEscapeError):
            await host.read("hang.fifo")
        with pytest.raises(PathEscapeError):
            await host.write("hang.fifo", b"x", "a" * 64)
        with pytest.raises(PathEscapeError):
            await host.delete("hang.fifo", "a" * 64)
        with pytest.raises(PathEscapeError):
            await host.grep("x", "hang.fifo")
        assert time.monotonic() - t0 < 0.5
        # Write lock was never deadlocked: normal writes still work immediately.
        st = await host.write("normal.txt", b"hello", None)
        assert st.size == 5

    asyncio.run(_run())


def test_p1_5_bash_bounded_queue_and_off_loop_kill_tree(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()

    class _SlowKillIsolation:
        def level(self) -> str:
            return "none"

        def wrap(self, argv: Any, spec: SandboxSpec) -> list[str]:
            return list(argv)

        def kill_tree(self, pid: int, grace_s: float = 2.0) -> None:
            time.sleep(0.25)
            kill_process_tree(pid, grace_s=0.05)

    async def _run() -> None:
        host = LocalHost(ws, isolation=_SlowKillIsolation())  # type: ignore[arg-type]
        spec = SandboxSpec(rw=(str(ws),), network="none")

        # 1. Verify _kill_tree runs off the event loop on cancellation (heartbeat ticks freely).
        ticks = 0
        stop_hb = False

        async def _heartbeat() -> None:
            nonlocal ticks
            while not stop_hb:
                ticks += 1
                await asyncio.sleep(0.02)

        hb_task = asyncio.create_task(_heartbeat())
        started = asyncio.Event()

        async def _runner() -> None:
            async for ev in host.bash("echo GO; sleep 30", cwd="", timeout_s=10.0, sandbox=spec):
                if "GO" in ev.text:
                    started.set()

        t = asyncio.create_task(_runner())
        await asyncio.wait_for(started.wait(), timeout=3.0)
        before_ticks = ticks
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        stop_hb = True
        await hb_task
        # During the 0.25s slow kill_tree, the event loop stayed responsive (>= 5 ticks).
        assert ticks - before_ticks >= 5

        # 2. Verify high-volume producer with slow consumer drains cleanly with bounded queue.
        fast_host = LocalHost(ws)
        chunks: list[str] = []
        exit_code: int | None = None
        async for ev in fast_host.bash("seq 1 4000", cwd="", timeout_s=10.0, sandbox=spec):
            if ev.kind == "stdout":
                chunks.append(ev.text)
            elif ev.kind == "exit":
                exit_code = ev.code
        assert exit_code == 0
        lines = "".join(chunks).splitlines()
        assert lines[0] == "1" and lines[-1] == "4000"

    asyncio.run(_run())


def test_p1_6_cas_rechecks_before_replace_preserves_mode_and_no_ghost_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    host = LocalHost(ws)

    async def _run() -> None:
        # 1. Non-existent target with expect_sha256 does NOT create parent dirs.
        with pytest.raises(ConflictError):
            await host.write("ghost/sub/file.txt", b"x", "0" * 64)
        assert not (ws / "ghost").exists()

        # 2. Overwriting a 0o600 file preserves 0o600 permissions.
        st1 = await host.write("priv.txt", b"v1", None)
        os.chmod(ws / "priv.txt", 0o600)
        st2 = await host.write("priv.txt", b"v2", st1.sha256)
        assert stat.S_IMODE((ws / "priv.txt").stat().st_mode) == 0o600

        # 3. Concurrent external writer modifying target right before replace triggers ConflictError.
        real_fsync = os.fsync
        injected = False

        def _sim_external_edit(fd: int) -> None:
            nonlocal injected
            real_fsync(fd)
            if not injected:
                injected = True
                (ws / "priv.txt").write_bytes(b"external-concurrent-edit")

        monkeypatch.setattr(os, "fsync", _sim_external_edit)
        with pytest.raises(ConflictError):
            await host.write("priv.txt", b"stale-overwrite", st2.sha256)
        monkeypatch.undo()
        assert (ws / "priv.txt").read_bytes() == b"external-concurrent-edit"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# P1-7..P1-10: egress.py
# ---------------------------------------------------------------------------


def test_p1_7_cross_origin_redirect_strips_api_keys_host_and_blocks_https_downgrade() -> None:
    seen: list[httpx.Request] = []
    synth_api_key = "synth" + "-api-key-value-001"
    synth_goog_key = "synth" + "-goog-key-value-002"

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/to-https-other":
            return httpx.Response(307, headers={"Location": "https://other.example/sink"})
        if request.url.path == "/to-http-downgrade":
            return httpx.Response(307, headers={"Location": "http://other.example/sink"})
        return httpx.Response(200, text="ok")

    async def _run() -> None:
        async with _make_mock_egress(handler) as client:
            reply = await client.fetch(
                "POST",
                "https://api.example/to-https-other",
                purpose="redir-headers",
                headers={
                    "Authorization": "Bearer " + synth_api_key,
                    "Cookie": "sid=123",
                    "Proxy-Authorization": "Basic abc",
                    "X-API-Key": synth_api_key,
                    "X-Goog-API-Key": synth_goog_key,
                    "API-Key": synth_api_key,
                    "X-Auth-Token": synth_api_key,
                    "Host": "api.example",
                    "X-Safe-Header": "keep-me",
                },
                body=b'{"x":1}',
            )
            assert reply.status == 200

            with pytest.raises(EgressBlockedError):
                await client.fetch(
                    "POST",
                    "https://api.example/to-http-downgrade",
                    purpose="downgrade",
                    body=b'{"secret":true}',
                )

    asyncio.run(_run())
    hop2 = seen[1]
    assert hop2.url.host == "other.example"
    for stripped in (
        "authorization",
        "cookie",
        "proxy-authorization",
        "x-api-key",
        "x-goog-api-key",
        "api-key",
        "x-auth-token",
    ):
        assert stripped not in hop2.headers
    assert hop2.headers.get("host") == "other.example"
    assert hop2.headers.get("x-safe-header") == "keep-me"


def test_p1_8_idna_fullwidth_dot_ssrf_blocked() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="nope")

    client = _make_mock_egress(handler)
    assert client.allowed("", "127\u30020\u30020\u30021", "GET") is False
    assert client.allowed("", "localhost\u3002", "GET") is False
    assert client.allowed("", "sub\uff0elocalhost", "GET") is False

    async def _run() -> None:
        async with client:
            for url in (
                "http://127\u30020\u30020\u30021/admin",
                "http://localhost\u3002/admin",
                "http://sub\uff0elocalhost/admin",
            ):
                with pytest.raises(EgressBlockedError):
                    await client.fetch("GET", url, purpose="idna-ssrf")

    asyncio.run(_run())
    assert not called


def test_p1_9_gzip_bomb_bounded_without_oom_and_valid_gzip_works() -> None:
    bomb_raw = gzip.compress(b"\x00" * (5 * 1024 * 1024))
    assert len(bomb_raw) < 10_000
    small_payload = b"hello compressed world!"
    small_gz = gzip.compress(small_payload)

    class _RawStream(httpx.AsyncByteStream):
        def __init__(self, data: bytes) -> None:
            self._data = data

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield self._data

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/bomb":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip", "Content-Length": str(len(bomb_raw))},
                stream=_RawStream(bomb_raw),
            )
        if request.url.path == "/stacked":
            return httpx.Response(
                200,
                headers={"Content-Encoding": "gzip, gzip"},
                stream=_RawStream(small_gz),
            )
        return httpx.Response(
            200,
            headers={"Content-Encoding": "gzip", "Content-Length": str(len(small_gz))},
            stream=_RawStream(small_gz),
        )

    async def _run() -> None:
        async with _make_mock_egress(handler) as client:
            ok = await client.fetch("GET", "https://example.org/small", purpose="gz-ok", max_bytes=100)
            assert ok.body == small_payload

            tracemalloc.start()
            try:
                with pytest.raises(EgressTooLargeError):
                    await client.fetch(
                        "GET", "https://example.org/bomb", purpose="gz-bomb", max_bytes=10_000
                    )
                _cur, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            # Peak allocation stays far below the 5 MiB decompressed bomb size.
            assert peak < 512 * 1024

            with pytest.raises(EgressBlockedError):
                await client.fetch(
                    "GET", "https://example.org/stacked", purpose="gz-stack", max_bytes=10_000
                )

    asyncio.run(_run())


def test_p1_10_host_header_smuggling_and_url_userinfo_rejected() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, text="ok")

    async def _run() -> None:
        async with _make_mock_egress(handler, pin_resolved_ip=True) as client:
            # Conflicting Host header rejected.
            with pytest.raises(EgressBlockedError):
                await client.fetch(
                    "GET",
                    "https://api.example.org/v1",
                    purpose="host-smuggle",
                    headers={"Host": "internal.vhost"},
                )
            # URL userinfo rejected.
            with pytest.raises(EgressBlockedError):
                await client.fetch(
                    "GET",
                    "https://user:pass@api.example.org/v1",
                    purpose="userinfo",
                )
            # Matching Host header succeeds and pins validated Host.
            ok = await client.fetch(
                "GET",
                "https://api.example.org/v1",
                purpose="host-ok",
                headers={"host": "api.example.org"},
            )
            assert ok.status == 200

    asyncio.run(_run())
    assert len(captured) == 1
    assert captured[0].headers["host"] == "api.example.org"


# ---------------------------------------------------------------------------
# P1-11 & P1-12: credentials.py
# ---------------------------------------------------------------------------


def test_p1_11_cross_process_flock_prevents_lost_updates(tmp_path: Path) -> None:
    cred_path = tmp_path / "creds.json"
    worker_code = (
        "import sys\n"
        "from openscidesk.runtime.credentials import FileCredentialStore\n"
        "store = FileCredentialStore(sys.argv[1])\n"
        "prefix = sys.argv[2]\n"
        "for i in range(15):\n"
        "    store.put(f'{prefix}_{i}', f'val-{prefix}-{i}')\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    p1 = subprocess.Popen([sys.executable, "-c", worker_code, str(cred_path), "P1"], env=env)
    p2 = subprocess.Popen([sys.executable, "-c", worker_code, str(cred_path), "P2"], env=env)
    assert p1.wait(timeout=15) == 0
    assert p2.wait(timeout=15) == 0

    store = FileCredentialStore(cred_path)
    names = store.names()
    assert len(names) == 30
    lock_file = tmp_path / ".creds.json.lock"
    assert lock_file.is_file()
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600


def test_p1_12_credential_store_fifo_mode_check_fail_closed_fchmod_and_no_post_chmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. FIFO at store path rejected immediately (O_NONBLOCK).
    fifo = tmp_path / "creds.fifo"
    os.mkfifo(fifo)
    fifo_store = FileCredentialStore(fifo)
    t0 = time.monotonic()
    with pytest.raises(CredentialStoreError):
        fifo_store.get("ANY")
    assert time.monotonic() - t0 < 0.5

    # 2. Overly permissive 0o644 file rejected on load.
    loose = tmp_path / "loose.json"
    loose.write_text('{"K": "v"}', encoding="utf-8")
    os.chmod(loose, 0o644)
    with pytest.raises(CredentialStoreError):
        FileCredentialStore(loose).get("K")

    # 3. Fail closed when os.fchmod fails on write.
    fail_path = tmp_path / "fchmod_fail" / "creds.json"
    store_fail = FileCredentialStore(fail_path)
    real_fchmod = os.fchmod
    call_n = 0

    def _fail_second_fchmod(fd: int, mode: int) -> None:
        nonlocal call_n
        call_n += 1
        # Call 1 is lockfile, call 2 is temp credential file.
        if call_n >= 2:
            raise OSError("fchmod unsupported")
        real_fchmod(fd, mode)

    monkeypatch.setattr(os, "fchmod", _fail_second_fchmod)
    with pytest.raises(CredentialStoreError):
        store_fail.put("KEY1", "val1")
    monkeypatch.undo()
    assert not fail_path.exists()
    assert list(fail_path.parent.glob("*.tmp")) == []

    # 4. No post-replace os.chmod on self._path.
    ok_path = tmp_path / "ok_dir" / "creds.json"
    chmod_targets: list[str] = []
    real_chmod = os.chmod

    def _spy_chmod(p: Any, mode: int) -> None:
        chmod_targets.append(str(p))
        real_chmod(p, mode)

    monkeypatch.setattr(os, "chmod", _spy_chmod)
    FileCredentialStore(ok_path).put("KEY1", "val1")
    monkeypatch.undo()
    assert str(ok_path) not in chmod_targets
    assert stat.S_IMODE(ok_path.stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
# P1-13..P1-16: api/security.py & routes_v2.py
# ---------------------------------------------------------------------------


def _make_sec() -> SecurityConfig:
    return SecurityConfig(
        auth_token="sec-reg-session-token-v1",
        launch_token="sec-reg-launch-token-v1",
    )


def test_p1_13_cross_port_localhost_origin_rejected_http_and_ws(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "p1_13.sqlite")
    sec = _make_sec()
    app = create_app(store, security=sec)

    with TestClient(app, base_url=BASE_URL) as client:
        # Cross-port localhost Origin -> 403
        r_port = client.get("/v2/health", headers={"Origin": "http://127.0.0.1:3000"})
        assert r_port.status_code == 403
        assert r_port.json()["error"]["code"] == "forbidden_origin"

        # Cross-hostname localhost vs 127.0.0.1 -> 403
        r_host = client.get("/v2/health", headers={"Origin": "http://localhost:8765"})
        assert r_host.status_code == 403
        assert r_host.json()["error"]["code"] == "forbidden_origin"

        # Cross-scheme https vs http -> 403
        r_scheme = client.get("/v2/health", headers={"Origin": "https://127.0.0.1:8765"})
        assert r_scheme.status_code == 403
        assert r_scheme.json()["error"]["code"] == "forbidden_origin"

        # Exact-port Origin -> 200
        assert client.get("/v2/health", headers={"Origin": ORIGIN}).status_code == 200

        # Cross-port localhost CSWSH on /v2/ws -> 4403
        with client.websocket_connect(
            WS_URL,
            headers={
                "Origin": "http://127.0.0.1:3000",
                "Cookie": f"{SESSION_COOKIE_NAME}={sec.auth_token}",
            },
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == CLOSE_FORBIDDEN_ORIGIN == 4403

    store.close()


def test_p1_14_and_p1_15_duplicate_headers_and_latin1_port_asgi(tmp_path: Path) -> None:
    store = StoreDB(tmp_path / "p1_14_15.sqlite")
    sec = _make_sec()
    app = create_app(store, security=sec)

    # Unit check for P1-15 (no ValueError on latin-1 superscript digits).
    assert parse_host_header("localhost:\xb2") is None
    assert parse_host_header("[::1]:\xb2") is None
    assert parse_host_header("127.0.0.1:080") is None

    async def _call_http(raw_headers: list[tuple[bytes, bytes]]) -> tuple[int, bytes]:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/v2/health",
            "raw_path": b"/v2/health",
            "query_string": b"",
            "headers": raw_headers,
            "client": ("127.0.0.1", 55555),
            "server": ("127.0.0.1", 8765),
        }
        status = 0
        body = bytearray()

        async def _recv() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg: dict[str, Any]) -> None:
            nonlocal status
            if msg["type"] == "http.response.start":
                status = msg["status"]
            elif msg["type"] == "http.response.body":
                body.extend(msg.get("body", b""))

        mw = SecurityMiddleware(app, config=sec)
        await mw(scope, _recv, _send)
        return status, bytes(body)

    async def _call_ws(raw_headers: list[tuple[bytes, bytes]]) -> list[dict[str, Any]]:
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/v2/ws",
            "raw_path": b"/v2/ws",
            "query_string": b"",
            "headers": raw_headers,
            "subprotocols": [],
            "client": ("127.0.0.1", 55555),
            "server": ("127.0.0.1", 8765),
        }
        sent: list[dict[str, Any]] = []
        recv_queue: list[dict[str, Any]] = [{"type": "websocket.connect"}]

        async def _recv() -> dict[str, Any]:
            if recv_queue:
                return recv_queue.pop(0)
            await asyncio.sleep(0.05)
            return {"type": "websocket.disconnect", "code": 1000}

        async def _send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await app(scope, _recv, _send)
        return sent

    async def _run() -> None:
        # P1-14 HTTP duplicate Origin -> 403 forbidden_origin
        st_dup_orig, body_dup_orig = await _call_http(
            [
                (b"host", b"127.0.0.1:8765"),
                (b"origin", b"http://127.0.0.1:8765"),
                (b"origin", b"https://evil.example"),
            ]
        )
        assert st_dup_orig == 403
        assert b"forbidden_origin" in body_dup_orig

        # P1-14 HTTP duplicate Host -> 403 forbidden_host
        st_dup_host, body_dup_host = await _call_http(
            [(b"host", b"127.0.0.1:8765"), (b"host", b"127.0.0.1:8765")]
        )
        assert st_dup_host == 403
        assert b"forbidden_host" in body_dup_host

        # P1-15 latin-1 superscript port -> 403 forbidden_host (NOT unhandled 500!)
        st_lat1, body_lat1 = await _call_http([(b"host", b"localhost:\xb2")])
        assert st_lat1 == 403
        assert b"forbidden_host" in body_lat1

        # P1-14 WS duplicate Origin -> closed with 4403
        ws_msgs = await _call_ws(
            [
                (b"host", b"127.0.0.1:8765"),
                (b"origin", b"http://127.0.0.1:8765"),
                (b"origin", b"https://evil.example"),
                (b"cookie", f"{SESSION_COOKIE_NAME}={sec.auth_token}".encode("ascii")),
            ]
        )
        closes = [m for m in ws_msgs if m.get("type") == "websocket.close"]
        assert closes and closes[0]["code"] == CLOSE_FORBIDDEN_ORIGIN == 4403

    asyncio.run(_run())
    store.close()


def test_p1_16_weak_etag_rejected_in_if_match(tmp_path: Path) -> None:
    digest = "a" * 64
    with pytest.raises(ApiHttpError) as exc1:
        require_if_match({"if-match": f'W/"{digest}"'}, digest)
    assert exc1.value.status_code == 412

    with pytest.raises(ApiHttpError) as exc2:
        check_optional_if_match({"If-Match": f'w/"{digest}"'}, digest)
    assert exc2.value.status_code == 412

    assert require_if_match({"IF-MATCH": f'"{digest}"'}, digest) == digest

    # End-to-end HTTP check on /v2/projects/{pid}/file
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    store = StoreDB(tmp_path / "p1_16.sqlite")
    sec = _make_sec()
    app = create_app(store, security=sec)
    hdr_w = {"Authorization": f"Bearer {sec.auth_token}", "Origin": ORIGIN, "X-OSD": "1"}

    with TestClient(app, base_url=BASE_URL) as client:
        pid = client.post(
            "/v2/projects", headers=hdr_w, json={"name": "P", "root_path": str(proj_dir)}
        ).json()["id"]
        sha1 = client.put(
            f"/v2/projects/{pid}/file", params={"path": "f.txt"}, headers=hdr_w, content=b"v1"
        ).json()["sha256"]

        r_weak = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "f.txt"},
            headers={**hdr_w, "If-Match": f'W/"{sha1}"'},
            content=b"v2",
        )
        assert r_weak.status_code == 412
        assert r_weak.json()["error"]["code"] == "precondition_failed"

        r_strong = client.put(
            f"/v2/projects/{pid}/file",
            params={"path": "f.txt"},
            headers={**hdr_w, "If-Match": f'"{sha1}"'},
            content=b"v2",
        )
        assert r_strong.status_code == 200

    store.close()
