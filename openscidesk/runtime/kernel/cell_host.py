"""openscidesk/runtime/kernel/cell_host.py - Python 3.9 syntax, standard library only."""

from __future__ import annotations

import json
import threading
from typing import Any, BinaryIO, Optional, Protocol, Sequence, Tuple


class CellHostBridge(Protocol):
    """Bound to the name ``osd`` in every cell; 12 methods, frozen."""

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
    ) -> None: ...

    def save(
        self, path: str, *, title: str = "", caption: str = ""
    ) -> str: ...

    def figure(
        self, fig: Any, path: str, *, caption: str = "", dpi: int = 200
    ) -> str: ...

    def table(
        self, df: Any, path: str, *, caption: str = "", index: bool = False
    ) -> str: ...

    def load(self, ref: str) -> str: ...

    def input(self, path: str) -> str: ...

    def progress(self, done: float, note: str = "") -> None: ...

    def tool(self, name: str, args: dict) -> Any: ...

    def llm(
        self,
        prompt: str,
        *,
        schema: Optional[dict] = None,
        max_tokens: int = 1024,
    ) -> Any: ...

    def ask(self, question: str, options: Sequence[str] = ()) -> str: ...

    def submit(
        self,
        script: str,
        *,
        host: str,
        lang: str = "bash",
        resources: Optional[dict] = None,
        inputs: Sequence[str] = (),
    ) -> str: ...

    def job(self, job_id: str, *, wait_s: float = 0) -> dict: ...


METHODS = tuple(m for m in vars(CellHostBridge) if not m.startswith("_"))
MAX_FRAME = 8 * 1024 * 1024


class CellHostError(RuntimeError):
    """Raised when a host RPC frame is invalid, oversized, or rejected."""


def _normalize_scalar(value: Any, *, strict: bool = False) -> Any:
    """Normalize native JSON scalars and .item() scalars (e.g. NumPy); reject unknown objects."""
    if value is None or type(value) in (bool, int, float, str):
        return value
    item_fn = None if isinstance(value, type) else getattr(value, "item", None)
    if callable(item_fn):
        try:
            scalar = item_fn()
        except Exception as exc:
            raise TypeError(
                "value of type "
                + type(value).__name__
                + " could not be converted via .item(): "
                + str(exc)
            ) from exc
        if scalar is None or type(scalar) in (bool, int, float, str):
            return scalar
        raise TypeError(
            "value .item() returned unsupported type " + type(scalar).__name__
        )
    if isinstance(value, bool):
        return bool(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return str(value)
    if strict:
        raise TypeError(
            "osd.report() value must be a JSON scalar or implement .item(), got "
            + type(value).__name__
        )
    raise TypeError("Object of type " + type(value).__name__ + " is not JSON serializable")


def _json_default(obj: Any) -> Any:
    return _normalize_scalar(obj, strict=False)


class PipeHost:
    """Client half inside worker.py over two inherited pipe fds (never stdout)."""

    def __init__(self, out: BinaryIO, inp: BinaryIO) -> None:
        self._out = out
        self._in = inp
        self._id = 0
        self._lock = threading.Lock()

    def _call(self, method: str, args: dict) -> Any:
        if method == "report" and "value" in args:
            args = dict(args)
            args["value"] = _normalize_scalar(args["value"], strict=True)
        with self._lock:
            self._id += 1
            call_id = self._id
            line = json.dumps(
                {"id": call_id, "m": method, "a": args},
                allow_nan=True,
                default=_json_default,
            ).encode("utf-8")
            if len(line) > MAX_FRAME:
                raise CellHostError(
                    "argument larger than 8 MB: write a file and use osd.save()"
                )
            # Leading newline terminates any partial line cut off by an interrupt.
            self._out.write(b"\n" + line + b"\n")
            self._out.flush()
            while True:
                raw = self._in.readline()
                if not raw:
                    raise CellHostError("OpenSciDesk closed the connection")
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    reply = json.loads(stripped)
                except ValueError:
                    # An interrupt can cut a reply line in half; skip and keep reading.
                    continue
                if isinstance(reply, dict) and reply.get("id") == call_id:
                    break
        if not reply.get("ok"):
            raise CellHostError(str(reply.get("error", "host error")))
        return reply.get("r")
