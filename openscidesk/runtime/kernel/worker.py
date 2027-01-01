"""openscidesk/runtime/kernel/worker.py - pure-stdlib Python 3.9 persistent REPL worker.

Communicates with LocalKernelManager via NDJSON framed stdin/stdout IPC and
delegates ``osd.*`` callbacks to ``PipeHost`` (from sibling ``cell_host.py``)
over two dedicated inherited pipe fds so large stdout never deadlocks host RPCs.
"""

from __future__ import annotations

import argparse
import ast
import builtins
import importlib.metadata
import importlib.util
import io
import json
import os
import platform
import signal
import sys
import threading
import time
import traceback
import types
from typing import Any, BinaryIO, Dict, List, Optional, Sequence, Tuple


def _load_cell_host() -> types.ModuleType:
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "cell_host.py")
    spec = importlib.util.spec_from_file_location("_osd_cell_host", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("unable to load sibling cell_host.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_CELL_HOST = _load_cell_host()
CellHostError = _CELL_HOST.CellHostError
PipeHost = _CELL_HOST.PipeHost
_MAX_DISPLAY_CHARS = 256 * 1024
_IO_BUFFER_BYTES = 65536


class _UnavailablePipeHost:
    """Fallback when worker.py is launched without RPC pipe fds."""

    def _call(self, method: str, args: dict) -> Any:
        raise CellHostError("host RPC channel is not attached for osd." + method)


class _OsdBridge(types.ModuleType):
    """Implements the frozen 12-method CellHostBridge bound as ``osd`` in cells."""

    def __init__(self, pipe: Any) -> None:
        super().__init__("osd")
        self._pipe = pipe
        self._reported: List[Dict[str, Any]] = []

    def report(
        self,
        name: str,
        value: Any,
        *,
        unit: Optional[str] = None,
        n: Optional[int] = None,
        ci: Optional[Tuple[float, float]] = None,
        ci_level: float = 0.95,
        p: Optional[float] = None,
        method: Optional[str] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "name": str(name),
            "value": value,
            "ci_level": float(ci_level),
        }
        if unit is not None:
            payload["unit"] = str(unit)
        if n is not None:
            payload["n"] = int(n)
        if ci is not None:
            payload["ci"] = [float(ci[0]), float(ci[1])]
        if p is not None:
            payload["p"] = float(p)
        if method is not None:
            payload["method"] = str(method)
        self._pipe._call("report", payload)
        self._reported.append(payload)

    def save(self, path: str, *, title: str = "", caption: str = "") -> str:
        res = self._pipe._call(
            "save", {"path": str(path), "title": str(title), "caption": str(caption)}
        )
        return str(res) if res is not None else str(path)

    def figure(self, fig: Any, path: str, *, caption: str = "", dpi: int = 200) -> str:
        if hasattr(fig, "savefig"):
            fig.savefig(path, dpi=dpi)
        res = self._pipe._call(
            "figure",
            {"path": str(path), "caption": str(caption), "dpi": int(dpi)},
        )
        return str(res) if res is not None else str(path)

    def table(self, df: Any, path: str, *, caption: str = "", index: bool = False) -> str:
        if hasattr(df, "to_csv"):
            df.to_csv(path, index=index)
        res = self._pipe._call(
            "table",
            {"path": str(path), "caption": str(caption), "index": bool(index)},
        )
        return str(res) if res is not None else str(path)

    def load(self, ref: str) -> str:
        return str(self._pipe._call("load", {"ref": str(ref)}))

    def input(self, path: str) -> str:
        return str(self._pipe._call("input", {"path": str(path)}))

    def progress(self, done: float, note: str = "") -> None:
        self._pipe._call("progress", {"done": float(done), "note": str(note)})

    def tool(self, name: str, args: dict) -> Any:
        return self._pipe._call("tool", {"name": str(name), "args": dict(args)})

    def llm(
        self,
        prompt: str,
        *,
        schema: Optional[dict] = None,
        max_tokens: int = 1024,
    ) -> Any:
        payload: Dict[str, Any] = {
            "prompt": str(prompt),
            "max_tokens": int(max_tokens),
        }
        if schema is not None:
            payload["schema"] = schema
        return self._pipe._call("llm", payload)

    def ask(self, question: str, options: Sequence[str] = ()) -> str:
        res = self._pipe._call(
            "ask", {"question": str(question), "options": [str(o) for o in options]}
        )
        return str(res) if res is not None else ""

    def submit(
        self,
        script: str,
        *,
        host: str,
        lang: str = "bash",
        resources: Optional[dict] = None,
        inputs: Sequence[str] = (),
    ) -> str:
        payload: Dict[str, Any] = {
            "script": str(script),
            "host": str(host),
            "lang": str(lang),
            "inputs": [str(x) for x in inputs],
        }
        if resources is not None:
            payload["resources"] = dict(resources)
        return str(self._pipe._call("submit", payload))

    def job(self, job_id: str, *, wait_s: float = 0) -> dict:
        res = self._pipe._call("job", {"job_id": str(job_id), "wait_s": float(wait_s)})
        return res if isinstance(res, dict) else {"result": res}


class _FrameWriter:
    """Thread-safe NDJSON writer on the dedicated control output fd."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str).encode(
            "utf-8"
        ) + b"\n"
        with self._lock:
            self._stream.write(line)
            self._stream.flush()


class _FramedStream(io.TextIOBase):
    """Captures user sys.stdout / sys.stderr writes into chunked NDJSON events."""

    _CHUNK_SIZE = 32768

    def __init__(
        self,
        writer: _FrameWriter,
        kind: str,
        run_id_getter: Any,
    ) -> None:
        self._writer = writer
        self._kind = kind
        self._run_id_getter = run_id_getter

    @property
    def encoding(self) -> str:
        return "utf-8"

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def write(self, s: str) -> int:
        if not s:
            return 0
        if not isinstance(s, str):
            s = str(s)
        run_id = self._run_id_getter()
        total = len(s)
        pos = 0
        while pos < total:
            part = s[pos : pos + self._CHUNK_SIZE]
            self._writer.send({"type": self._kind, "run_id": run_id, "text": part})
            pos += self._CHUNK_SIZE
        return total

    def flush(self) -> None:
        return None


def _safe_summary(val: Any, max_len: int = 200) -> str:
    try:
        shape = getattr(val, "shape", None)
        if shape is not None and not isinstance(val, (type, types.ModuleType)):
            prefix = "shape=" + repr(shape) + " "
        else:
            prefix = ""
        text = prefix + repr(val)
    except Exception as exc:
        text = "<unreprable: " + type(exc).__name__ + ">"
    if len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text


def _safe_size(val: Any) -> int:
    try:
        nbytes = getattr(val, "nbytes", None)
        if isinstance(nbytes, int) and nbytes >= 0:
            return nbytes
        return int(sys.getsizeof(val))
    except Exception:
        return 0


def _inspect_variables(ns: Dict[str, Any], limit: int = 200) -> List[Dict[str, Any]]:
    cap = max(0, int(limit))
    items: List[Dict[str, Any]] = []
    for name in sorted(ns.keys()):
        if len(items) >= cap:
            break
        if name.startswith("_") or name == "osd":
            continue
        val = ns[name]
        if isinstance(val, types.ModuleType):
            continue
        items.append(
            {
                "name": name,
                "type": type(val).__name__,
                "summary": _safe_summary(val),
                "bytes": _safe_size(val),
            }
        )
    return items


def _collect_env_lock() -> Dict[str, Any]:
    pkgs: List[Dict[str, str]] = []
    seen = set()
    try:
        for dist in importlib.metadata.distributions():
            meta = dist.metadata
            name = (meta.get("Name") if meta is not None else None) or ""
            version = dist.version or ""
            key = (name.lower(), version)
            if name and key not in seen:
                seen.add(key)
                pkgs.append({"name": name, "version": version})
    except Exception:
        pass
    pkgs.sort(key=lambda item: (item["name"].lower(), item["version"]))
    return {
        "v": 1,
        "lang": "python",
        "python": platform.python_version(),
        "platform": platform.platform(),
        "executable": sys.executable,
        "packages": pkgs,
    }


def _execute_code(
    code: str,
    ns: Dict[str, Any],
    writer: _FrameWriter,
    run_id: str,
    state: Dict[str, Any],
) -> Tuple[str, Optional[str]]:
    """Compile and execute cell code in ``ns``, evaluating a trailing expression."""
    status = "ok"
    error_msg: Optional[str] = None
    state["run_id"] = run_id
    state["executing"] = True
    try:
        tree = ast.parse(code, filename="<cell>", mode="exec")
        last_expr: Optional[ast.Expression] = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last_stmt = tree.body.pop()
            if isinstance(last_stmt, ast.Expr):
                last_expr = ast.Expression(body=last_stmt.value)
                ast.fix_missing_locations(last_expr)
        if tree.body:
            exec(compile(tree, "<cell>", "exec", dont_inherit=True), ns, ns)
        if last_expr is not None:
            result = eval(compile(last_expr, "<cell>", "eval", dont_inherit=True), ns, ns)
            if result is not None:
                ns["_"] = result
                rep = repr(result)
                if len(rep) > _MAX_DISPLAY_CHARS:
                    omitted = len(rep) - _MAX_DISPLAY_CHARS
                    rep = (
                        rep[:_MAX_DISPLAY_CHARS]
                        + "\n... [truncated "
                        + str(omitted)
                        + " chars; total "
                        + str(len(rep))
                        + " chars]"
                    )
                writer.send(
                    {
                        "type": "display",
                        "run_id": run_id,
                        "mime": "text/plain",
                        "text": rep,
                    }
                )
        sys.stdout.flush()
        sys.stderr.flush()
    except KeyboardInterrupt:
        state["executing"] = False
        status = "interrupted"
        error_msg = "KeyboardInterrupt"
    except BaseException as exc:
        state["executing"] = False
        status = "error"
        error_msg = type(exc).__name__ + ": " + str(exc)
        tb = traceback.format_exc()
        writer.send({"type": "stderr", "run_id": run_id, "text": tb})
    finally:
        state["executing"] = False
        state["run_id"] = ""
    return status, error_msg


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="OpenSciDesk persistent Python kernel worker")
    parser.add_argument("--rpc-out-fd", type=int, default=-1)
    parser.add_argument("--rpc-in-fd", type=int, default=-1)
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)

    # Isolate control stdin/stdout onto non-inheritable fds so user code or
    # C-level writes to fd 1 / reads from fd 0 never corrupt NDJSON framing.
    ctrl_in_fd = os.dup(0)
    ctrl_out_fd = os.dup(1)
    os.set_inheritable(ctrl_in_fd, False)
    os.set_inheritable(ctrl_out_fd, False)

    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
    finally:
        os.close(devnull_fd)
    os.dup2(2, 1)

    ctrl_in = os.fdopen(ctrl_in_fd, "rb", buffering=_IO_BUFFER_BYTES)
    ctrl_out = os.fdopen(ctrl_out_fd, "wb", buffering=_IO_BUFFER_BYTES)
    writer = _FrameWriter(ctrl_out)

    rpc_out_stream: Optional[BinaryIO] = None
    rpc_in_stream: Optional[BinaryIO] = None
    if args.rpc_out_fd >= 0 and args.rpc_in_fd >= 0:
        os.set_inheritable(args.rpc_out_fd, False)
        os.set_inheritable(args.rpc_in_fd, False)
        rpc_out_stream = os.fdopen(args.rpc_out_fd, "wb", buffering=_IO_BUFFER_BYTES)
        rpc_in_stream = os.fdopen(args.rpc_in_fd, "rb", buffering=_IO_BUFFER_BYTES)
        pipe_host: Any = PipeHost(rpc_out_stream, rpc_in_stream)
    else:
        pipe_host = _UnavailablePipeHost()

    state: Dict[str, Any] = {"executing": False, "run_id": ""}

    def _handle_sigint(signum: int, frame: Any) -> None:
        if state["executing"]:
            raise KeyboardInterrupt()

    signal.signal(signal.SIGINT, _handle_sigint)

    cwd = os.getcwd()
    if not sys.path or sys.path[0] != cwd:
        sys.path.insert(0, cwd)

    sys.stdin = io.StringIO("")
    sys.stdout = _FramedStream(writer, "stdout", lambda: state["run_id"])
    sys.stderr = _FramedStream(writer, "stderr", lambda: state["run_id"])

    osd_bridge = _OsdBridge(pipe_host)
    sys.modules["osd"] = osd_bridge

    main_mod = types.ModuleType("__main__")
    main_mod.__dict__["__builtins__"] = builtins
    main_mod.__dict__["osd"] = osd_bridge
    sys.modules["__main__"] = main_mod
    ns: Dict[str, Any] = main_mod.__dict__

    writer.send(
        {
            "type": "ready",
            "pid": os.getpid(),
            "python": platform.python_version(),
        }
    )

    try:
        while True:
            raw = ctrl_in.readline()
            if not raw:
                break
            line = raw.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line.decode("utf-8"))
            except ValueError:
                continue
            if not isinstance(cmd, dict):
                continue

            op = cmd.get("op")
            if op == "shutdown":
                break
            if op == "exec":
                run_id = str(cmd.get("run_id") or "")
                code = str(cmd.get("code") or "")
                t0 = time.monotonic()
                status, err = _execute_code(code, ns, writer, run_id, state)
                elapsed_ms = max(0, int((time.monotonic() - t0) * 1000))
                writer.send(
                    {
                        "type": "done",
                        "run_id": run_id,
                        "status": status,
                        "error": err,
                        "ms": elapsed_ms,
                    }
                )
            elif op == "vars":
                req_id = str(cmd.get("id") or "")
                limit = int(cmd.get("limit") or 200)
                writer.send(
                    {
                        "type": "vars",
                        "id": req_id,
                        "vars": _inspect_variables(ns, limit=limit),
                    }
                )
            elif op == "env_lock":
                req_id = str(cmd.get("id") or "")
                writer.send(
                    {
                        "type": "env_lock",
                        "id": req_id,
                        "lock": _collect_env_lock(),
                    }
                )
    finally:
        for stream in (rpc_out_stream, rpc_in_stream, ctrl_in, ctrl_out):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
