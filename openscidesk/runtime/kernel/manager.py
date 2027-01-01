"""openscidesk/runtime/kernel/manager.py - LocalKernelManager implementing KernelPort.

Spawns ``worker.py`` in its own process group (optionally wrapped via
``IsolationPort.wrap``), routes ``CellHost.call`` RPCs over dedicated pipe fds
without deadlocking on large stdout, interrupts active cells and pending host
RPCs cleanly while preserving globals, monitors worker exit concurrently with
stdout reads, caches ``env_lock`` per kernel epoch, and reaps process groups.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import re
import signal
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from openscidesk.runtime.isolation import sanitized_wrapper_env, wait_process_exit
from openscidesk.runtime.ports import CellEvent, CellHost, IsolationPort, SandboxSpec, VarInfo

WORKER_PATH = pathlib.Path(__file__).resolve().with_name("worker.py")
RDriverHook = Callable[[str, SandboxSpec], Sequence[str]]
_PKG_MUTATION_RE = re.compile(
    r"\b(?:pip|pip3|uv|conda|mamba|micromamba|easy_install|install_packages)\b"
    r"|importlib\.invalidate_caches",
    re.I,
)
def _tmp_venv_ro_paths(py_exe: str, worker_path: pathlib.Path) -> tuple[str, ...]:
    """Auto-ro-bind ``/tmp``/``/var/tmp`` venv or worker prefixes hidden by ``--tmpfs``."""
    roots = ("/tmp", "/var/tmp")
    cands = (pathlib.Path(os.path.abspath(py_exe)).parent.parent, pathlib.Path(os.path.realpath(py_exe)).parent.parent, worker_path.parent)
    return tuple(dict.fromkeys(str(c) for c in cands if str(c) not in roots and c.exists() and any(str(c).startswith(r + "/") for r in roots)))


class KernelError(RuntimeError):
    """Base error for kernel lifecycle and RPC failures."""


class KernelStartError(KernelError):
    """Raised when a kernel worker fails to start or complete handshake."""


class KernelLostError(KernelError):
    """Raised when interacting with a kernel whose worker process died."""


def default_r_command_stub(env: str, sandbox: SandboxSpec) -> list[str]:
    """Reference R-kernel driver command stub (invokes Rscript when an R worker is attached)."""
    exe = env if (env and os.path.isfile(env)) else "Rscript"
    return [exe, "--vanilla", "-e", "cat('{\"type\":\"ready\"}\\n'); flush.console()"]


def _resolve_python_executable(env: str, fallback: str | None) -> str:
    if env and env not in ("default", "python"):
        candidate = pathlib.Path(env)
        if candidate.is_file():
            return str(candidate)
        if (bin_py := candidate / "bin" / "python").is_file():
            return str(bin_py)
    return fallback or sys.executable


def _build_child_env(sandbox: SandboxSpec) -> dict[str, str]:
    base_keys = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME")
    env = {k: os.environ[k] for k in base_keys if k in os.environ}
    env["PYTHONUNBUFFERED"] = "1"
    env.update(sandbox.env)
    return env


def _kill_pg(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def _iter_lines(
    reader: asyncio.StreamReader,
    *,
    chunk_size: int = 65536,
    max_line_bytes: int = 8 * 1024 * 1024,
) -> AsyncIterator[bytes]:
    """Incremental chunked line reader that never raises asyncio.LimitOverrunError."""
    buf = bytearray()
    while True:
        chunk = await reader.read(chunk_size)
        if not chunk:
            if buf:
                yield bytes(buf)
            break
        buf.extend(chunk)
        while (nl := buf.find(b"\n")) != -1:
            line = bytes(buf[:nl])
            del buf[: nl + 1]
            yield line
        if len(buf) > max_line_bytes:
            yield bytes(buf)
            buf.clear()


@dataclass
class _ActiveRun:
    run_id: str
    host: CellHost
    started_at: float
    queue: asyncio.Queue[CellEvent]
    done_event: CellEvent | None = None
    done_ready: asyncio.Event = field(default_factory=asyncio.Event)
    rpc_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    done_sent: bool = False
    abandoned: bool = False

    def finish(self, ev: CellEvent) -> None:
        if not self.done_sent:
            self.done_sent = True
            self.done_event = ev
            self.done_ready.set()

    def cancel_rpc(self) -> None:
        for t in list(self.rpc_tasks):
            if not t.done():
                t.cancel()


@dataclass
class _KernelSession:
    kernel_id: str
    lang: Literal["python", "r"]
    proc: asyncio.subprocess.Process
    pgid: int
    rpc_read_transport: asyncio.BaseTransport | None = None
    rpc_write_transport: asyncio.BaseTransport | None = None
    rpc_writer: asyncio.StreamWriter | None = None
    stdout_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    rpc_task: asyncio.Task[None] | None = None
    exit_task: asyncio.Task[None] | None = None
    exec_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    ready_fut: asyncio.Future[dict[str, Any]] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    pending_ctrl: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    active_run: _ActiveRun | None = None
    env_lock_cache: bytes | None = None
    stopping: bool = False
    lost: bool = False
    eof_handled: bool = False
    exit_code: int | None = None


class LocalKernelManager:
    """`KernelPort` implementation managing persistent local Python/R workers."""

    def __init__(
        self,
        *,
        isolation: IsolationPort | None = None,
        python_executable: str | None = None,
        r_driver: RDriverHook | None = None,
        max_event_queue: int = 256,
        startup_timeout_s: float = 15.0,
        stop_grace_s: float = 0.5,
        interrupt_grace_s: float = 1.5,
    ) -> None:
        self._isolation = isolation
        self._python_executable = python_executable
        self._r_driver = r_driver
        self._max_event_queue = max(8, int(max_event_queue))
        self._startup_timeout_s = max(0.5, float(startup_timeout_s))
        self._stop_grace_s = max(0.05, float(stop_grace_s))
        self._interrupt_grace_s = max(0.05, float(interrupt_grace_s))
        self._sessions: dict[str, _KernelSession] = {}

    def _get_live_session(self, kernel_id: str) -> _KernelSession:
        sess = self._sessions.get(kernel_id)
        if sess is None:
            raise KeyError(f"kernel not started: {kernel_id!r}")
        if sess.lost or sess.proc.returncode is not None:
            raise KernelLostError(
                f"kernel {kernel_id!r} lost (exit code {sess.exit_code or sess.proc.returncode})"
            )
        return sess

    def pid_of(self, kernel_id: str) -> int | None:
        """Return worker PID for diagnostics/testing if kernel is registered."""
        sess = self._sessions.get(kernel_id)
        return sess.proc.pid if sess is not None else None

    async def start(
        self,
        kernel_id: str,
        lang: Literal["python", "r"],
        env: str,
        sandbox: SandboxSpec,
    ) -> None:
        cwd: str | None = None
        if sandbox.rw:
            root = sandbox.rw[0]
            if not root or "://" in root or not os.path.isdir(root):
                raise ValueError(f"kernel workspace root must be an existing local directory, got {root!r}")
            cwd = root
        if kernel_id in self._sessions:
            await self.stop(kernel_id)

        rpc_req_r = rpc_req_w = rpc_rep_r = rpc_rep_w = -1
        pass_fds: tuple[int, ...] = ()
        try:
            if lang == "python":
                rpc_req_r, rpc_req_w = os.pipe()
                rpc_rep_r, rpc_rep_w = os.pipe()
                os.set_inheritable(rpc_req_w, True)
                os.set_inheritable(rpc_rep_r, True)
                os.set_inheritable(rpc_req_r, False)
                os.set_inheritable(rpc_rep_w, False)
                pass_fds = (rpc_req_w, rpc_rep_r)
                py_exe = _resolve_python_executable(env, self._python_executable)
                argv = [py_exe, "-u", str(WORKER_PATH), "--rpc-out-fd", str(rpc_req_w), "--rpc-in-fd", str(rpc_rep_r)]
            elif lang == "r":
                if self._r_driver is None:
                    raise KernelStartError("R kernel requires an r_driver hook (none configured)")
                argv = list(self._r_driver(env, sandbox))
            else:
                raise KernelStartError(f"unsupported kernel language: {lang!r}")

            isolated = self._isolation is not None and self._isolation.level() != "none"
            child_env = _build_child_env(sandbox)
            if self._isolation is not None:
                extra_ro = _tmp_venv_ro_paths(py_exe, WORKER_PATH) if isolated and lang == "python" else ()
                wrap_spec = SandboxSpec(
                    rw=sandbox.rw, ro=tuple(dict.fromkeys((*sandbox.ro, *extra_ro))),
                    network=sandbox.network, env=child_env, mem_mb=sandbox.mem_mb, cpus=sandbox.cpus,
                )
                argv = list(self._isolation.wrap(argv, wrap_spec))

            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
                pass_fds=pass_fds, cwd=cwd, env=sanitized_wrapper_env() if isolated else child_env,
            )
        except BaseException:
            for fd in (rpc_req_r, rpc_req_w, rpc_rep_r, rpc_rep_w):
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            raise
        finally:
            for fd in (rpc_req_w, rpc_rep_r):
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)

        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid

        sess = _KernelSession(kernel_id=kernel_id, lang=lang, proc=proc, pgid=pgid)
        self._sessions[kernel_id] = sess

        loop = asyncio.get_running_loop()
        if rpc_req_r >= 0 and rpc_rep_w >= 0:
            rpc_reader = asyncio.StreamReader()
            read_proto = asyncio.StreamReaderProtocol(rpc_reader)
            read_transport, _ = await loop.connect_read_pipe(
                lambda: read_proto, os.fdopen(rpc_req_r, "rb", buffering=0)
            )
            write_proto = asyncio.StreamReaderProtocol(asyncio.StreamReader())
            write_transport, _ = await loop.connect_write_pipe(
                lambda: write_proto, os.fdopen(rpc_rep_w, "wb", buffering=0)
            )
            sess.rpc_read_transport = read_transport
            sess.rpc_write_transport = write_transport
            sess.rpc_writer = asyncio.StreamWriter(write_transport, write_proto, None, loop)
            sess.rpc_task = asyncio.create_task(self._pump_rpc(sess, rpc_reader))

        sess.stdout_task = asyncio.create_task(self._pump_stdout(sess))
        sess.stderr_task = asyncio.create_task(self._pump_stderr(sess))
        sess.exit_task = asyncio.create_task(self._watch_worker_exit(sess))

        try:
            await asyncio.wait_for(sess.ready_fut, timeout=self._startup_timeout_s)
        except BaseException as exc:
            await self.stop(kernel_id)
            raise KernelStartError(f"kernel {kernel_id!r} failed to start: {exc}") from exc

    async def _send_cmd(self, sess: _KernelSession, obj: dict[str, Any]) -> None:
        if sess.lost or sess.proc.stdin is None or sess.proc.stdin.is_closing():
            raise KernelLostError(f"kernel {sess.kernel_id!r} stdin closed")
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        try:
            sess.proc.stdin.write(line)
            await sess.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            sess.lost = True
            raise KernelLostError(f"kernel {sess.kernel_id!r} write failed: {exc}") from exc

    async def _enqueue_stream_event(self, run: _ActiveRun, ev: CellEvent) -> None:
        if run.abandoned:
            return
        await run.queue.put(ev)

    async def _watch_worker_exit(self, sess: _KernelSession) -> None:
        """Detect worker exit even if a forked child inherited stdout and keeps it open."""
        try:
            rc = await wait_process_exit(sess.proc)
            sess.exit_code = rc
            if not sess.stopping:
                await asyncio.sleep(0.05)
                await self._handle_worker_eof(sess)
                _kill_pg(sess.pgid, signal.SIGKILL)
        except asyncio.CancelledError:
            raise

    async def _pump_stdout(self, sess: _KernelSession) -> None:
        assert sess.proc.stdout is not None
        try:
            async for raw in _iter_lines(sess.proc.stdout):
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue

                mtype = msg.get("type")
                if mtype == "ready":
                    if not sess.ready_fut.done():
                        sess.ready_fut.set_result(msg)
                    continue
                if mtype in ("vars", "env_lock"):
                    fut = sess.pending_ctrl.pop(str(msg.get("id") or ""), None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                    continue

                run = sess.active_run
                if run is None or (msg.get("run_id") and msg.get("run_id") != run.run_id):
                    continue
                if mtype == "stdout":
                    await self._enqueue_stream_event(run, CellEvent(kind="stdout", text=str(msg.get("text", ""))))
                elif mtype == "stderr":
                    await self._enqueue_stream_event(run, CellEvent(kind="stderr", text=str(msg.get("text", ""))))
                elif mtype == "display":
                    await self._enqueue_stream_event(
                        run,
                        CellEvent(kind="display", text=str(msg.get("text", "")), mime=str(msg.get("mime", "text/plain"))),
                    )
                elif mtype == "done":
                    status_raw = msg.get("status")
                    status: Literal["ok", "error", "interrupted"] = (
                        status_raw if status_raw in ("ok", "error", "interrupted") else "error"
                    )
                    err = msg.get("error")
                    run.finish(
                        CellEvent(
                            kind="done",
                            status=status,
                            error=str(err) if err is not None else None,
                            ms=int(msg.get("ms") or 0),
                        )
                    )
        except asyncio.CancelledError:
            raise
        finally:
            await self._handle_worker_eof(sess)

    async def _handle_worker_eof(self, sess: _KernelSession) -> None:
        if sess.eof_handled:
            return
        sess.eof_handled = True
        rc: int | None = sess.proc.returncode
        if rc is None:
            with contextlib.suppress(BaseException):
                rc = await asyncio.wait_for(sess.proc.wait(), timeout=0.5)
        sess.exit_code = rc
        if not sess.stopping:
            sess.lost = True
        err_text = f"kernel {sess.kernel_id!r} lost (exit code {rc})"

        if not sess.ready_fut.done():
            sess.ready_fut.set_exception(KernelStartError(err_text))
        for fut in list(sess.pending_ctrl.values()):
            if not fut.done():
                fut.set_exception(KernelLostError(err_text))
        sess.pending_ctrl.clear()

        run = sess.active_run
        if run is not None and not run.abandoned:
            run.cancel_rpc()
            if not run.done_sent:
                elapsed_ms = max(0, int((time.monotonic() - run.started_at) * 1000))
                run.finish(CellEvent(kind="done", status="error", error=err_text, ms=elapsed_ms))

    async def _pump_stderr(self, sess: _KernelSession) -> None:
        """Drain raw process stderr continuously so the OS pipe can never fill."""
        assert sess.proc.stderr is not None
        try:
            async for raw in _iter_lines(sess.proc.stderr):
                run = sess.active_run
                if run is not None and not run.abandoned and raw:
                    text = raw.decode("utf-8", errors="replace") + "\n"
                    await self._enqueue_stream_event(run, CellEvent(kind="stderr", text=text))
        except asyncio.CancelledError:
            raise

    async def _pump_rpc(self, sess: _KernelSession, reader: asyncio.StreamReader) -> None:
        """Independent bidirectional CellHost.call RPC pump (cancellable on interrupt)."""
        try:
            async for raw in _iter_lines(reader):
                line = raw.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line.decode("utf-8"))
                except ValueError:
                    continue
                if not isinstance(req, dict) or "id" not in req:
                    continue
                call_id = req["id"]
                method = str(req.get("m") or "")
                args = req.get("a") if isinstance(req.get("a"), dict) else {}

                run = sess.active_run
                if run is None or run.abandoned:
                    reply: dict[str, Any] = {
                        "id": call_id, "ok": False, "error": "no active cell run for host callback",
                    }
                else:
                    call_task: asyncio.Task[Any] = asyncio.create_task(
                        run.host.call(run.run_id, method, args)
                    )
                    run.rpc_tasks.add(call_task)
                    try:
                        res = await call_task
                        reply = {"id": call_id, "ok": True, "r": res}
                    except asyncio.CancelledError:
                        if sess.stopping or not call_task.cancelled():
                            raise
                        reply = {"id": call_id, "ok": False, "error": "interrupted"}
                    except Exception as exc:
                        reply = {"id": call_id, "ok": False, "error": str(exc)}
                    finally:
                        run.rpc_tasks.discard(call_task)

                if sess.rpc_writer is None or sess.rpc_writer.is_closing():
                    break
                payload = (
                    json.dumps(reply, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
                    + b"\n"
                )
                try:
                    sess.rpc_writer.write(payload)
                    await sess.rpc_writer.drain()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
        except asyncio.CancelledError:
            raise

    async def _force_kill_session(self, sess: _KernelSession) -> None:
        sess.lost = True
        if self._isolation is not None:
            with contextlib.suppress(BaseException):
                self._isolation.kill_tree(sess.proc.pid, grace_s=min(0.2, self._stop_grace_s))
        if sess.proc.returncode is None:
            _kill_pg(sess.pgid, signal.SIGKILL)
            with contextlib.suppress(asyncio.TimeoutError, BaseException):
                await asyncio.wait_for(sess.proc.wait(), timeout=1.0)
        await self._handle_worker_eof(sess)

    async def execute(
        self, kernel_id: str, run_id: str, code: str, timeout_s: float, host: CellHost,
    ) -> AsyncIterator[CellEvent]:
        sess = self._get_live_session(kernel_id)
        async with sess.exec_lock:
            if sess.lost or sess.proc.returncode is not None:
                raise KernelLostError(f"kernel {kernel_id!r} lost (exit code {sess.exit_code or sess.proc.returncode})")
            run = _ActiveRun(run_id=run_id, host=host, started_at=time.monotonic(), queue=asyncio.Queue(maxsize=self._max_event_queue))
            sess.active_run = run
            deadline, timed_out, grace_deadline = time.monotonic() + max(0.05, float(timeout_s)), False, 0.0
            get_task: asyncio.Task[CellEvent] | None = None
            done_task: asyncio.Task[bool] | None = None
            try:
                await self._send_cmd(sess, {"op": "exec", "run_id": run_id, "code": code})
                while True:
                    while not run.queue.empty():
                        yield run.queue.get_nowait()
                    if run.done_ready.is_set():
                        if run.done_event is not None:
                            yield run.done_event
                        break
                    wait_limit = (grace_deadline if timed_out else deadline) - time.monotonic()
                    done_set: set[asyncio.Task[Any]] = set()
                    if wait_limit > 0:
                        if get_task is None:
                            get_task = asyncio.create_task(run.queue.get())
                        if done_task is None:
                            done_task = asyncio.create_task(run.done_ready.wait())
                        done_set, _ = await asyncio.wait({get_task, done_task}, timeout=wait_limit, return_when=asyncio.FIRST_COMPLETED)
                    if not done_set:
                        if not timed_out:
                            timed_out, grace_deadline = True, time.monotonic() + self._interrupt_grace_s
                            run.cancel_rpc()
                            _kill_pg(sess.pgid, signal.SIGINT)
                            continue
                        await self._force_kill_session(sess)
                        yield CellEvent(kind="done", status="error", error=f"cell execution timed out after {timeout_s}s; kernel lost", ms=max(0, int((time.monotonic() - run.started_at) * 1000)))
                        break
                    if get_task in done_set:
                        yield get_task.result()
                        get_task = None
                    if done_task in done_set:
                        done_task.result()
                        done_task = None
            finally:
                for t in (get_task, done_task):
                    if t is not None and not t.done():
                        t.cancel()
                        with contextlib.suppress(asyncio.CancelledError, BaseException):
                            await t
                run.abandoned = True
                run.cancel_rpc()
                while not run.queue.empty():
                    with contextlib.suppress(asyncio.QueueEmpty):
                        run.queue.get_nowait()
                if not run.done_sent and not sess.lost and sess.proc.returncode is None:
                    _kill_pg(sess.pgid, signal.SIGINT)
                if sess.active_run is run:
                    sess.active_run = None
                if _PKG_MUTATION_RE.search(code):
                    sess.env_lock_cache = None

    async def interrupt(self, kernel_id: str) -> None:
        sess = self._get_live_session(kernel_id)
        run = sess.active_run
        if run is not None:
            run.cancel_rpc()
        _kill_pg(sess.pgid, signal.SIGINT)
        if run is not None and not run.done_ready.is_set():
            try:
                await asyncio.wait_for(run.done_ready.wait(), timeout=self._interrupt_grace_s)
            except asyncio.TimeoutError:
                await self._force_kill_session(sess)

    async def _ctrl_request(
        self, sess: _KernelSession, op: str, extra: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        req_id = uuid.uuid4().hex[:12]
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        sess.pending_ctrl[req_id] = fut
        payload: dict[str, Any] = {"op": op, "id": req_id}
        if extra:
            payload.update(extra)
        try:
            await self._send_cmd(sess, payload)
            return await asyncio.wait_for(fut, timeout=10.0)
        finally:
            sess.pending_ctrl.pop(req_id, None)

    async def variables(self, kernel_id: str, limit: int = 200) -> list[VarInfo]:
        sess = self._get_live_session(kernel_id)
        async with sess.exec_lock:
            sess = self._get_live_session(kernel_id)
            reply = await self._ctrl_request(sess, "vars", {"limit": int(limit)})
            return [
                VarInfo(
                    name=str(item.get("name", "")),
                    type=str(item.get("type", "")),
                    summary=str(item.get("summary", "")),
                    bytes=int(item.get("bytes") or 0),
                )
                for item in (reply.get("vars") or [])
                if isinstance(item, dict)
            ]

    async def env_lock(self, kernel_id: str, *, refresh: bool = False) -> bytes:
        sess = self._get_live_session(kernel_id)
        if not refresh and sess.env_lock_cache is not None:
            return sess.env_lock_cache
        async with sess.exec_lock:
            sess = self._get_live_session(kernel_id)
            if not refresh and sess.env_lock_cache is not None:
                return sess.env_lock_cache
            reply = await self._ctrl_request(sess, "env_lock")
            lock = reply.get("lock") or {"v": 1, "lang": sess.lang, "packages": []}
            data = json.dumps(lock, sort_keys=True, separators=(",", ":")).encode("utf-8")
            sess.env_lock_cache = data
            return data

    async def stop(self, kernel_id: str) -> None:
        sess = self._sessions.pop(kernel_id, None)
        if sess is None:
            return
        sess.stopping = True
        if sess.active_run is not None:
            sess.active_run.cancel_rpc()

        if sess.proc.returncode is None and sess.proc.stdin is not None:
            with contextlib.suppress(BaseException):
                sess.proc.stdin.write(b'{"op":"shutdown"}\n')
                await asyncio.wait_for(sess.proc.stdin.drain(), timeout=0.2)
            with contextlib.suppress(BaseException):
                sess.proc.stdin.close()

        if sess.proc.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(sess.proc.wait(), timeout=0.25)

        if self._isolation is not None:
            with contextlib.suppress(BaseException):
                self._isolation.kill_tree(sess.proc.pid, grace_s=self._stop_grace_s)

        _kill_pg(sess.pgid, signal.SIGTERM)
        if sess.proc.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(sess.proc.wait(), timeout=self._stop_grace_s)

        _kill_pg(sess.pgid, signal.SIGKILL)
        with contextlib.suppress(asyncio.TimeoutError, BaseException):
            await asyncio.wait_for(sess.proc.wait(), timeout=1.0)

        for task in (sess.exit_task, sess.rpc_task, sess.stdout_task, sess.stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (sess.exit_task, sess.rpc_task, sess.stdout_task, sess.stderr_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, BaseException):
                    await task

        for transport in (sess.rpc_read_transport, sess.rpc_write_transport):
            if transport is not None:
                with contextlib.suppress(BaseException):
                    transport.close()

    async def stop_all(self) -> None:
        for kid in list(self._sessions.keys()):
            await self.stop(kid)
