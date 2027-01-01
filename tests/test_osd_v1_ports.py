"""Structural, port, Python-3.9, import-isolation, and LOC-cap tests (O16 §6.1-6.3)."""

from __future__ import annotations

import ast
import io
import json
import pathlib
import sys
import typing

import pytest

from openscidesk.runtime import ports
from openscidesk.runtime.kernel import cell_host

ROOT = pathlib.Path(__file__).resolve().parents[1]

NEW_MODULES = [
    "openscidesk/control/ledger.py",
    "openscidesk/control/turns.py",
    "openscidesk/control/auto_mode.py",
    "openscidesk/control/approvals.py",
    "openscidesk/control/subagents.py",
    "openscidesk/runtime/__init__.py",
    "openscidesk/runtime/ports.py",
    "openscidesk/runtime/kernel/__init__.py",
    "openscidesk/runtime/kernel/cell_host.py",
    "openscidesk/api/__init__.py",
    "openscidesk/api/bodies.py",
    "openscidesk/api/ws.py",
    "openscidesk/api/ws_pump.py",
]


def _top_imports(path: pathlib.Path) -> set[str]:
    tree = ast.parse(path.read_text("utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_all_nine_boundary_protocols_exist() -> None:
    expected = {
        "KernelPort": {"start", "execute", "interrupt", "variables", "env_lock", "stop"},
        "HostPort": {"ls", "read", "write", "delete", "grep", "bash"},
        "LlmPort": {"stream", "json", "count", "price", "models"},
        "IsolationPort": {"level", "wrap", "kill_tree"},
        "CredentialPort": {"names", "get", "put", "delete"},
        "ComputePort": {"probe", "submit", "poll", "tail", "fetch", "cancel"},
        "McpPort": {"connect", "call", "status", "close"},
        "EgressPort": {"fetch", "allowed", "proxy_url"},
        "ControlPort": {"ask", "put_blob", "live", "note"},
    }
    for name, methods in expected.items():
        cls = getattr(ports, name)
        assert getattr(cls, "_is_protocol", False) or typing.Protocol in cls.__mro__
        present = {m for m in vars(cls) if not m.startswith("_")}
        assert methods.issubset(present), f"{name} missing {methods - present}"

    # LlmRequest intentionally omits temperature (O16 §6.1).
    assert "temperature" not in ports.LlmRequest.__struct_fields__


def test_cell_host_bridge_py39_stdlib_and_method_cap() -> None:
    path = ROOT / "openscidesk/runtime/kernel/cell_host.py"
    src = path.read_text("utf-8")

    # Python 3.9 syntax compatibility.
    tree = ast.parse(src, filename=str(path), feature_version=(3, 9))
    assert tree is not None

    # Zero non-stdlib imports.
    imports = _top_imports(path)
    stdlib = set(sys.stdlib_module_names) | {"__future__"}
    for mod in imports:
        assert mod.split(".")[0] in stdlib, f"non-stdlib import in cell_host.py: {mod}"

    # Frozen <=12 (exact 12) methods.
    assert len(cell_host.METHODS) == 12
    assert set(cell_host.METHODS) == {
        "report",
        "save",
        "figure",
        "table",
        "load",
        "input",
        "progress",
        "tool",
        "llm",
        "ask",
        "submit",
        "job",
    }


def test_pipe_host_rpc_skips_corrupt_and_stale_lines() -> None:
    out_buf = io.BytesIO()
    in_buf = io.BytesIO(
        b"\n"
        b"half-cut-json{\n"
        b'{"id": 99, "ok": true, "r": "stale"}\n'
        b'{"id": 1, "ok": true, "r": "ok-value"}\n'
        b'{"id": 2, "ok": false, "error": "boom"}\n'
    )
    host = cell_host.PipeHost(out_buf, in_buf)
    assert host._call("report", {"name": "hr", "value": 0.72}) == "ok-value"
    sent = out_buf.getvalue()
    assert sent.startswith(b"\n") and sent.endswith(b"\n")
    frame = json.loads(sent.strip())
    assert frame == {"id": 1, "m": "report", "a": {"name": "hr", "value": 0.72}}

    with pytest.raises(cell_host.CellHostError, match="boom"):
        host._call("save", {"path": "x"})

    with pytest.raises(cell_host.CellHostError, match="8 MB"):
        host._call("report", {"big": "a" * (cell_host.MAX_FRAME + 10)})


def test_import_isolation_zero_openai4s_store_db_and_httpx() -> None:
    for rel in NEW_MODULES:
        path = ROOT / rel
        imports = _top_imports(path)
        for mod in imports:
            assert not mod.startswith("openai4s"), f"{rel} imports legacy {mod}"
            assert not mod.startswith("openscidesk.store.db"), f"{rel} imports {mod}"
            assert mod.split(".")[0] != "httpx", f"{rel} imports httpx"


def test_loc_caps() -> None:
    auto_lines = len((ROOT / "openscidesk/control/auto_mode.py").read_text("utf-8").splitlines())
    sub_lines = len((ROOT / "openscidesk/control/subagents.py").read_text("utf-8").splitlines())
    assert auto_lines <= 900, f"auto_mode.py has {auto_lines} LOC (>900)"
    assert sub_lines <= 400, f"subagents.py has {sub_lines} LOC (>400)"
