"""Tests for OpenSciDesk v1.0 Wave 3B HostPort (LocalHost) & IsolationPort (ProcessIsolation)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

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
    build_bwrap_argv,
    build_seatbelt_profile,
)
from openscidesk.runtime.ports import FileStat, ProcEvent, SandboxSpec


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.exists():
        text = stat_path.read_text("utf-8", errors="replace")
        rparen = text.rfind(")")
        if rparen != -1:
            fields = text[rparen + 2 :].split()
            if fields and fields[0] in ("Z", "X"):
                return False
    return True


# ---------------------------------------------------------------------------
# IsolationPort / ProcessIsolation tests
# ---------------------------------------------------------------------------


def test_bwrap_argv_construction_linux() -> None:
    iso = ProcessIsolation(
        platform="linux",
        which=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
        probe=False,
    )
    assert iso.level() == "enforced"
    assert iso.backend == "bwrap"

    spec = SandboxSpec(
        rw=("/tmp/ws_rw",),
        ro=("/tmp/ws_ro",),
        network="none",
        env={"Z_VAR": "2", "A_VAR": "1"},
    )
    cmd = iso.wrap(["/bin/echo", "hello"], spec)
    assert cmd[:4] == ["/usr/bin/env", "-i", "--", "/usr/bin/bwrap"]
    assert "--unshare-pid" in cmd
    assert "--unshare-ipc" in cmd
    assert "--unshare-uts" in cmd
    assert "--cap-drop" in cmd
    assert "--new-session" in cmd
    assert "--die-with-parent" in cmd
    assert "--unshare-net" in cmd
    assert "--clearenv" in cmd

    joined = " ".join(cmd)
    assert "--cap-drop ALL" in joined
    assert "--ro-bind / /" in joined
    assert "--tmpfs /run" in joined
    assert "--remount-ro /run" not in joined
    assert "--dev /dev" in joined
    assert "--proc /proc" in joined
    assert "--tmpfs /tmp" in joined

    rw_res = os.path.realpath("/tmp/ws_rw")
    ro_res = os.path.realpath("/tmp/ws_ro")
    assert f"--bind {rw_res} {rw_res}" in joined
    assert f"--ro-bind {ro_res} {ro_res}" in joined
    assert cmd.index("--bind") < cmd.index("--ro-bind", cmd.index("--bind"))
    assert "--setenv A_VAR 1 --setenv Z_VAR 2 -- /bin/echo hello" in joined


def test_bwrap_argv_proxy_network_enforces_unshare_net() -> None:
    cmd = build_bwrap_argv(
        "/usr/bin/bwrap",
        ["/bin/true"],
        SandboxSpec(rw=("/tmp/ws",), network="proxy", env={}),
    )
    assert "--unshare-net" in cmd
    assert "--clearenv" in cmd
    assert cmd[-2:] == ["--", "/bin/true"]


def test_seatbelt_profile_and_macos_wrap() -> None:
    iso = ProcessIsolation(
        platform="darwin",
        which=lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
        probe=False,
    )
    assert iso.level() == "enforced"
    assert iso.backend == "sandbox-exec"

    spec = SandboxSpec(
        rw=("/tmp/work_a",),
        ro=("/tmp/work_a/frozen",),
        network="none",
        env={"FOO": "bar"},
    )
    profile = build_seatbelt_profile(spec)
    assert "(version 1)" in profile
    assert "(deny default)" in profile
    assert "(allow default)" not in profile
    assert "(allow file-write* (subpath" in profile
    assert "(deny file-write* (subpath" in profile
    assert "(deny network*)" in profile

    wrapped = iso.wrap(["/bin/echo", "ok"], spec)
    assert wrapped[0] == "/usr/bin/sandbox-exec"
    assert wrapped[1] == "-p"
    assert "(deny default)" in wrapped[2]
    assert "(deny network*)" in wrapped[2]
    assert wrapped[3:7] == ["/usr/bin/env", "-i", "--", "FOO=bar"]
    assert wrapped[-2:] == ["/bin/echo", "ok"]


def test_isolation_none_fallback_when_unavailable_or_probe_fails() -> None:
    iso_missing = ProcessIsolation(platform="linux", which=lambda _n: None, probe=True)
    assert iso_missing.level() == "none"
    assert iso_missing.backend == "none"
    assert iso_missing.wrap(["/bin/echo", "hi"], SandboxSpec(rw=("/tmp",))) == ["/bin/echo", "hi"]

    iso_failed = ProcessIsolation(
        platform="linux",
        which=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
        probe=True,
        probe_runner=lambda _cmd: 1,
    )
    assert iso_failed.level() == "none"
    assert iso_failed.backend == "none"

    iso_win = ProcessIsolation(platform="win32", which=lambda _n: None, probe=False)
    assert iso_win.level() == "none"


def test_isolation_validation_rejects_bad_inputs() -> None:
    iso = ProcessIsolation(platform="linux", which=lambda _n: None, probe=False)
    with pytest.raises(ValueError):
        iso.wrap([], SandboxSpec(rw=("/tmp",)))
    with pytest.raises(IsolationError):
        iso.wrap(["/bin/echo", "bad\x00arg"], SandboxSpec(rw=("/tmp",)))
    for bad_pid in (0, 1, -42):
        with pytest.raises(ValueError):
            iso.kill_tree(bad_pid)
    # Already-exited PID should be a clean no-op.
    iso.kill_tree(999_999_999)


def test_kill_tree_terminates_process_group_including_sigterm_trapper() -> None:
    iso = ProcessIsolation(platform="linux", which=lambda _n: None, probe=False)
    proc = subprocess.Popen(
        ["/bin/bash", "-c", "trap '' TERM; sleep 60 & echo $!; wait"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        text=True,
    )
    assert proc.stdout is not None
    child_pid_str = proc.stdout.readline().strip()
    assert child_pid_str.isdigit()
    child_pid = int(child_pid_str)
    assert _pid_alive(proc.pid)
    assert _pid_alive(child_pid)

    t0 = time.monotonic()
    iso.kill_tree(proc.pid, grace_s=0.2)
    elapsed = time.monotonic() - t0
    proc.wait(timeout=2.0)

    assert elapsed < 1.5
    assert not _pid_alive(proc.pid)
    assert not _pid_alive(child_pid)


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("bwrap") is None,
    reason="Linux bwrap not installed",
)
def test_bwrap_live_smoke(tmp_path: Path) -> None:
    iso = ProcessIsolation()
    if iso.level() != "enforced":
        pytest.skip(f"bwrap unavailable in this environment: {iso.detail}")

    rw_dir = tmp_path / "rw"
    ro_dir = tmp_path / "ro"
    rw_dir.mkdir()
    ro_dir.mkdir()
    (ro_dir / "data.txt").write_text("immutable", encoding="utf-8")

    spec = SandboxSpec(
        rw=(str(rw_dir),),
        ro=(str(ro_dir),),
        network="none",
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "OSD_SMOKE": "yes"},
    )
    cmd = iso.wrap(
        [
            "/bin/bash",
            "-c",
            (
                f"echo $OSD_SMOKE > {rw_dir}/out.txt && "
                f"cat {ro_dir}/data.txt && "
                f"(touch {ro_dir}/forbidden 2>/dev/null && exit 9 || exit 0)"
            ),
        ],
        spec,
    )
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=10.0)
    assert res.returncode == 0, res.stderr
    assert res.stdout == "immutable"
    assert (rw_dir / "out.txt").read_text("utf-8").strip() == "yes"
    assert not (ro_dir / "forbidden").exists()


# ---------------------------------------------------------------------------
# HostPort / LocalHost filesystem security & optimistic concurrency tests
# ---------------------------------------------------------------------------


def test_local_host_crud_ls_and_optimistic_concurrency(tmp_path: Path) -> None:
    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        host = LocalHost(ws)

        st1 = await host.write("sub/notes.txt", b"alpha\n", None)
        assert isinstance(st1, FileStat)
        assert st1.path == "sub/notes.txt"
        assert st1.size == 6
        assert st1.is_dir is False
        assert st1.sha256 == _sha256(b"alpha\n")

        assert await host.read("sub/notes.txt") == b"alpha\n"
        assert await host.read("sub/notes.txt", offset=2, limit=3) == b"pha"

        st2 = await host.write("sub/notes.txt", b"beta\n", st1.sha256)
        assert st2.sha256 == _sha256(b"beta\n")
        assert await host.read("sub/notes.txt") == b"beta\n"

        with pytest.raises(ConflictError) as exc_info:
            await host.write("sub/notes.txt", b"gamma\n", st1.sha256)
        assert exc_info.value.expected == st1.sha256
        assert exc_info.value.actual == st2.sha256
        assert await host.read("sub/notes.txt") == b"beta\n"

        with pytest.raises(ConflictError) as exc_missing:
            await host.write("sub/new.txt", b"x", "0" * 64)
        assert exc_missing.value.actual is None
        assert not (ws / "sub" / "new.txt").exists()

        with pytest.raises(ConflictError):
            await host.delete("sub/notes.txt", st1.sha256 or "")
        assert (ws / "sub" / "notes.txt").exists()

        root_entries = await host.ls("")
        assert [e.path for e in root_entries] == ["sub"]
        assert root_entries[0].is_dir is True
        sub_entries = await host.ls("sub", glob="*.txt")
        assert [e.path for e in sub_entries] == ["sub/notes.txt"]

        await host.delete("sub/notes.txt", st2.sha256 or "")
        assert not (ws / "sub" / "notes.txt").exists()
        with pytest.raises(FileNotFoundError):
            await host.delete("sub/notes.txt", st2.sha256 or "")

    asyncio.run(_run())


def test_symlink_escape_and_traversal_blocked(tmp_path: Path) -> None:
    async def _run() -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        outside_file = outside / "secret.txt"
        outside_file.write_text("outside-data", encoding="utf-8")

        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "link_file").symlink_to(outside_file)
        (ws / "link_dir").symlink_to(outside)
        (ws / "safe.txt").write_text("inside", encoding="utf-8")

        host = LocalHost(ws)

        with pytest.raises(PathEscapeError):
            await host.read("../outside/secret.txt")
        with pytest.raises(PathEscapeError):
            await host.read(str(outside_file))
        with pytest.raises(PathEscapeError):
            await host.write("../outside/pwn.txt", b"x", None)

        with pytest.raises(PathEscapeError):
            await host.read("link_file")
        with pytest.raises(PathEscapeError):
            await host.read("link_dir/secret.txt")
        with pytest.raises(PathEscapeError):
            await host.write("link_file", b"overwrite", None)
        with pytest.raises(PathEscapeError):
            await host.write("link_dir/new.txt", b"overwrite", None)
        with pytest.raises(PathEscapeError):
            await host.delete("link_file", _sha256(b"outside-data"))
        with pytest.raises(PathEscapeError):
            await host.ls("link_dir")
        with pytest.raises(PathEscapeError):
            await host.grep("outside", "link_dir")

        listed = await host.ls("")
        assert [e.path for e in listed] == ["safe.txt"]
        assert await host.grep("outside-data", "") == []
        assert outside_file.read_text("utf-8") == "outside-data"

    asyncio.run(_run())


@pytest.mark.parametrize(
    "blocked_rel",
    [
        ".openscidesk/token",
        ".openai4s/config.json",
        ".env",
        ".env.local",
        ".env.production",
        "nested/.env.secret",
        ".ssh/id_rsa",
        ".aws/credentials",
        ".gnupg/secring.gpg",
    ],
)
def test_sensitive_paths_blocked_direct_and_via_symlink(
    tmp_path: Path, blocked_rel: str
) -> None:
    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        real_target = ws / blocked_rel
        real_target.parent.mkdir(parents=True, exist_ok=True)
        real_target.write_text("dummy_test_value_not_real", encoding="utf-8")

        symlink_alias = ws / "innocent_alias"
        symlink_alias.symlink_to(real_target)

        host = LocalHost(ws)

        with pytest.raises(SensitivePathError):
            await host.read(blocked_rel)
        with pytest.raises(SensitivePathError):
            await host.write(blocked_rel, b"x", None)
        with pytest.raises(SensitivePathError):
            await host.delete(blocked_rel, _sha256(b"dummy_test_value_not_real"))
        with pytest.raises(SensitivePathError):
            await host.grep("dummy", blocked_rel)

        with pytest.raises(SensitivePathError):
            await host.read("innocent_alias")
        with pytest.raises(SensitivePathError):
            await host.write("innocent_alias", b"x", None)

        root_ls = await host.ls("")
        assert all(".env" not in e.path and not e.path.startswith(".") for e in root_ls)
        if "/" in blocked_rel and not blocked_rel.startswith("."):
            assert await host.ls(blocked_rel.split("/", 1)[0]) == []
        else:
            assert root_ls == []
        assert await host.grep("dummy_test_value", "") == []

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# ReDoS-safe regex validation & bounded grep tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_pattern",
    [
        "(a+)+$",
        "(a*)*b",
        "([a-zA-Z]+)*$",
        "(a+){2,}",
        "(a{1,3}){2,5}",
        "(a|a)+$",
        "(a|aa)+$",
        r"(\w|\d\d)+$",
        r"(a+)\1+$",
        ".*.*foo",
        "a" * 513,
        "",
        "[unclosed",
    ],
)
def test_redos_patterns_rejected_fast(bad_pattern: str) -> None:
    t0 = time.monotonic()
    with pytest.raises(UnsafeRegexError):
        validate_safe_regex(bad_pattern)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.1, f"regex validation took {elapsed:.4f}s for {bad_pattern!r}"


def test_grep_safe_patterns_and_bounds(tmp_path: Path) -> None:
    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "a.py").write_text(
            "def compute_score(x):\n    return x + 1\n# p = 0.042\n", encoding="utf-8"
        )
        (ws / "b.txt").write_text("foo bar baz\n" * 50, encoding="utf-8")
        (ws / "bin.dat").write_bytes(b"\x00\x01foo\x02\x00")

        host = LocalHost(ws)

        t0 = time.monotonic()
        with pytest.raises(UnsafeRegexError):
            await host.grep("(a+)+$", "")
        assert time.monotonic() - t0 < 0.1

        py_hits = await host.grep(r"def\s+\w+\(", "", glob="*.py")
        assert py_hits == [("a.py", 1, "def compute_score(x):")]

        alt_hits = await host.grep(r"(foo|bar)+", "b.txt", limit=5)
        assert len(alt_hits) == 5
        assert alt_hits[0] == ("b.txt", 1, "foo bar baz")

        # Bounded file-scan cap stops scanning after max_grep_files.
        for idx in range(6):
            (ws / f"item_{idx}.log").write_text("needle\n", encoding="utf-8")
        bounded = LocalHost(ws, max_grep_files=3)
        capped = await bounded.grep("needle", "", glob="*.log", limit=50)
        assert len(capped) == 3

        # Recursive ls glob walks subdirectories without following symlinks.
        (ws / "nested").mkdir()
        (ws / "nested" / "deep.py").write_text("x = 1\n", encoding="utf-8")
        rec = await host.ls("", glob="**/*.py")
        assert [e.path for e in rec] == ["a.py", "nested/deep.py"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# bash streaming, timeout, cancel orphan-free teardown & bwrap integration
# ---------------------------------------------------------------------------


def test_bash_streaming_stdout_stderr_exit(tmp_path: Path) -> None:
    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        iso = ProcessIsolation(platform="linux", which=lambda _n: None, probe=False)
        host = LocalHost(ws, isolation=iso)
        spec = SandboxSpec(rw=(str(ws),), network="none", env={"GREETING": "hello_osd"})

        events: list[ProcEvent] = []
        async for ev in host.bash(
            'echo "out:$GREETING"; echo "err:warn" >&2; exit 7',
            cwd="",
            timeout_s=5.0,
            sandbox=spec,
        ):
            events.append(ev)

        stdout = "".join(e.text for e in events if e.kind == "stdout")
        stderr = "".join(e.text for e in events if e.kind == "stderr")
        exits = [e for e in events if e.kind == "exit"]
        assert stdout.strip() == "out:hello_osd"
        assert stderr.strip() == "err:warn"
        assert len(exits) == 1
        assert exits[0].code == 7

    asyncio.run(_run())


def test_bash_timeout_kills_process_tree_without_orphans(tmp_path: Path) -> None:
    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        pid_file = ws / "child.pid"
        iso = ProcessIsolation(platform="linux", which=lambda _n: None, probe=False)
        host = LocalHost(ws, isolation=iso, kill_grace_s=0.25)
        spec = SandboxSpec(rw=(str(ws),), network="none")

        script = f"trap '' TERM; sleep 60 & echo $! > {pid_file}; echo READY; wait"
        t0 = time.monotonic()
        seen_ready = False
        with pytest.raises(TimeoutError):
            async for ev in host.bash(script, cwd="", timeout_s=0.4, sandbox=spec):
                if "READY" in ev.text:
                    seen_ready = True
        elapsed = time.monotonic() - t0

        assert seen_ready
        assert elapsed < 2.0, f"timeout teardown took {elapsed:.3f}s"
        child_pid = int(pid_file.read_text("utf-8").strip())
        assert not _pid_alive(child_pid), f"orphan child {child_pid} still alive after timeout"

    asyncio.run(_run())


def test_bash_cancel_kills_process_tree_without_orphans(tmp_path: Path) -> None:
    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        pid_file = ws / "cancel_child.pid"
        iso = ProcessIsolation(platform="linux", which=lambda _n: None, probe=False)
        host = LocalHost(ws, isolation=iso, kill_grace_s=0.25)
        spec = SandboxSpec(rw=(str(ws),), network="none")

        ready = asyncio.Event()
        script = f"sleep 60 & echo $! > {pid_file}; echo STARTED; wait"

        async def runner() -> None:
            async for ev in host.bash(script, cwd="", timeout_s=30.0, sandbox=spec):
                if "STARTED" in ev.text:
                    ready.set()

        task = asyncio.create_task(runner())
        await asyncio.wait_for(ready.wait(), timeout=3.0)
        child_pid = int(pid_file.read_text("utf-8").strip())
        assert _pid_alive(child_pid)

        t0 = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        elapsed = time.monotonic() - t0

        assert elapsed < 2.0, f"cancel teardown took {elapsed:.3f}s"
        assert not _pid_alive(child_pid), f"orphan child {child_pid} still alive after cancel"

    asyncio.run(_run())


def test_bash_blocks_cwd_escape_and_sensitive_sandbox_paths(tmp_path: Path) -> None:
    async def _run() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (ws / "link_out").symlink_to(outside)

        host = LocalHost(ws)
        spec = SandboxSpec(rw=(str(ws),), network="none")

        with pytest.raises(PathEscapeError):
            async for _ in host.bash("pwd", cwd="../outside", timeout_s=5.0, sandbox=spec):
                pass
        with pytest.raises(PathEscapeError):
            async for _ in host.bash("pwd", cwd="link_out", timeout_s=5.0, sandbox=spec):
                pass
        with pytest.raises(SensitivePathError):
            async for _ in host.bash(
                "pwd",
                cwd="",
                timeout_s=5.0,
                sandbox=SandboxSpec(rw=(str(ws),), ro=("/root/.ssh",), network="none"),
            ):
                pass

    asyncio.run(_run())


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("bwrap") is None,
    reason="Linux bwrap not installed",
)
def test_bash_live_with_process_isolation_bwrap(tmp_path: Path) -> None:
    async def _run() -> None:
        iso = ProcessIsolation()
        if iso.level() != "enforced":
            pytest.skip(f"bwrap unavailable: {iso.detail}")

        ws = tmp_path / "ws"
        ws.mkdir()
        host = LocalHost(ws, isolation=iso, kill_grace_s=0.3)
        spec = SandboxSpec(rw=(str(ws),), network="none", env={"MARKER": "sandboxed"})

        events: list[ProcEvent] = []
        async for ev in host.bash(
            'echo "$MARKER" > proof.txt && cat proof.txt',
            cwd="",
            timeout_s=5.0,
            sandbox=spec,
        ):
            events.append(ev)

        stdout = "".join(e.text for e in events if e.kind == "stdout")
        assert stdout.strip() == "sandboxed"
        assert events[-1] == ProcEvent(kind="exit", code=0)
        assert (ws / "proof.txt").read_text("utf-8").strip() == "sandboxed"

    asyncio.run(_run())
