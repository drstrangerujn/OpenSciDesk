"""Built-in MCP server presets and isolated ToolUniverse runtime management."""

from __future__ import annotations

import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Mapping

from .tooluniverse_launcher import (
    TOOLUNIVERSE_REQUIREMENT,
    extended_path,
    managed_runtime_dir,
    managed_venv_python,
    resolve_tooluniverse_command,
)

__all__ = [
    "BUILTIN_PRESETS",
    "TOOLUNIVERSE_PRESET_ID",
    "detect_tooluniverse_runtime",
    "get_install_status",
    "install_tooluniverse_runtime",
    "list_presets",
    "uninstall_tooluniverse_runtime",
]

TOOLUNIVERSE_PRESET_ID = "tooluniverse"

BUILTIN_PRESETS: dict[str, dict[str, Any]] = {
    TOOLUNIVERSE_PRESET_ID: {
        "id": TOOLUNIVERSE_PRESET_ID,
        "name": "ToolUniverse",
        "label": "ToolUniverse (2,700+ Scientific Tools)",
        "description": "哈佛医学院开源科研工具生态，Compact Mode 仅暴露 4–5 个核心元工具即可检索并调用 2,700+ 生信、药化、临床与文献工具。",
        "description_en": "2,700+ biomedical, chemistry, clinical, and literature tools accessed via Compact Mode (4–5 discovery/execution meta-tools).",
        "repository": "https://github.com/mims-harvard/ToolUniverse",
        "license": "Apache-2.0",
        "transport": "stdio",
        "compact_mode": True,
        "tool_catalog_size": 2700,
        "estimated_size_mb": 586,
        "timeout": 240.0,
        "optional_env_keys": [
            "NCBI_API_KEY",
            "SEMANTIC_SCHOLAR_API_KEY",
            "NVIDIA_API_KEY",
            "HF_TOKEN",
            "BIOGRID_API_KEY",
            "DISGENET_API_KEY",
            "OMIM_API_KEY",
            "ONCOKB_API_TOKEN",
        ],
    }
}

_INSTALL_LOCK = threading.RLock()
_INSTALL_STATES: dict[str, dict[str, Any]] = {}


def _state_key(data_dir: Path | str | None) -> str:
    if not data_dir:
        return "__default__"
    try:
        return str(Path(data_dir).expanduser().resolve())
    except OSError:
        return str(data_dir)


def _default_install_state() -> dict[str, Any]:
    return {
        "phase": "idle",
        "message": "",
        "started_at": None,
        "finished_at": None,
        "log_tail": [],
        "error": "",
    }


def _check_platform_support(
    *,
    system: str | None = None,
    machine: str | None = None,
    mac_ver: str | None = None,
) -> tuple[bool, str]:
    sys_name = system if system is not None else platform.system()
    arch = machine if machine is not None else platform.machine()
    if sys_name == "Darwin" and arch in {"arm64", "aarch64"}:
        ver_str = mac_ver if mac_ver is not None else (platform.mac_ver()[0] or "")
        major_token = ver_str.split(".", 1)[0].strip()
        if major_token.isdigit() and int(major_token) < 14:
            return (
                False,
                "ToolUniverse requires macOS 14 or newer on Apple Silicon (faiss-cpu wheel floor).",
            )
    return True, ""


def detect_tooluniverse_runtime(
    data_dir: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    system: str | None = None,
    machine: str | None = None,
    mac_ver: str | None = None,
) -> dict[str, Any]:
    """Pure read-only probe for ToolUniverse runtime availability."""
    supported, reason = _check_platform_support(
        system=system, machine=machine, mac_ver=mac_ver
    )
    source_env = os.environ if env is None else env
    search_path = extended_path(source_env)
    uv_available = bool(shutil.which("uv", path=search_path))
    managed_dir = str(managed_runtime_dir(data_dir)) if data_dir else None

    if not supported:
        return {
            "status": "unsupported",
            "ready": False,
            "platform_supported": False,
            "unsupported_reason": reason,
            "executable": None,
            "managed_dir": managed_dir,
            "managed_installed": False,
            "uv_available": uv_available,
            "estimated_size_mb": BUILTIN_PRESETS[TOOLUNIVERSE_PRESET_ID]["estimated_size_mb"],
            "mode": "compact",
        }

    argv, kind, _extra_env, _cwd = resolve_tooluniverse_command(data_dir, env=source_env)
    executable = argv[0] if argv else None
    ready = kind in {"managed_venv", "system", "uvx"}
    return {
        "status": kind,
        "ready": ready,
        "platform_supported": True,
        "unsupported_reason": "",
        "executable": executable,
        "managed_dir": managed_dir,
        "managed_installed": kind == "managed_venv",
        "uv_available": uv_available,
        "estimated_size_mb": BUILTIN_PRESETS[TOOLUNIVERSE_PRESET_ID]["estimated_size_mb"],
        "mode": "compact",
    }


def get_install_status(data_dir: Path | str | None = None) -> dict[str, Any]:
    key = _state_key(data_dir)
    with _INSTALL_LOCK:
        state = dict(_INSTALL_STATES.get(key) or _default_install_state())
        state["log_tail"] = list(state.get("log_tail") or [])
        return state


def _set_install_state(data_dir: Path | str | None, **updates: Any) -> dict[str, Any]:
    key = _state_key(data_dir)
    with _INSTALL_LOCK:
        current = _INSTALL_STATES.setdefault(key, _default_install_state())
        current.update(updates)
        snap = dict(current)
        snap["log_tail"] = list(current.get("log_tail") or [])
        return snap


def _run_logged(
    cmd: list[str],
    *,
    env: Mapping[str, str],
    log_lines: deque[str],
    timeout: float = 600.0,
) -> int:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        env=dict(env),
        start_new_session=os.name == "posix",
    )
    assert proc.stdout is not None
    timed_out = threading.Event()

    def stop() -> None:
        # Reading the output below only ends when every holder of the pipe is
        # gone, so pip's own children have to go with it.
        timed_out.set()
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass

    # A timer, not a check per line: a download that hangs prints nothing.
    watchdog = threading.Timer(timeout, stop)
    watchdog.daemon = True
    watchdog.start()
    try:
        for raw in proc.stdout:
            line = raw.rstrip()
            if line:
                log_lines.append(line)
        code = int(proc.wait())
    finally:
        watchdog.cancel()
        proc.stdout.close()
    if timed_out.is_set():
        raise TimeoutError(f"command timed out after {timeout:.0f}s: {cmd[0]}")
    return code


def _verify_installed_runtime(venv_dir: Path, env: Mapping[str, str], log_lines: deque[str]) -> None:
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    for name in ("tooluniverse-smcp-stdio", "tooluniverse"):
        for suffix in (".exe", ".cmd", "") if os.name == "nt" else ("",):
            candidate = bin_dir / f"{name}{suffix}"
            if candidate.is_file():
                rc = _run_logged([str(candidate), "--help"], env=env, log_lines=log_lines, timeout=60.0)
                if rc == 0:
                    return
                raise RuntimeError(f"{candidate.name} --help exited with {rc}")
    py = managed_venv_python(venv_dir)
    if not py.is_file():
        raise RuntimeError("managed virtualenv python missing after install")
    rc = _run_logged(
        [str(py), "-c", "import tooluniverse.smcp_server"],
        env=env,
        log_lines=log_lines,
        timeout=60.0,
    )
    if rc != 0:
        raise RuntimeError(f"tooluniverse import verification exited with {rc}")


def install_tooluniverse_runtime(
    data_dir: Path | str,
    *,
    on_complete: Callable[[], Any] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Start background installation of ToolUniverse into an isolated venv."""
    runtime = detect_tooluniverse_runtime(data_dir)
    if not runtime["platform_supported"]:
        raise RuntimeError(runtime["unsupported_reason"])

    key = _state_key(data_dir)
    with _INSTALL_LOCK:
        current = _INSTALL_STATES.get(key)
        if current and current.get("phase") == "installing":
            return get_install_status(data_dir)
        state = _set_install_state(
            data_dir,
            phase="installing",
            message="Preparing isolated ToolUniverse environment…",
            started_at=time.time(),
            finished_at=None,
            log_tail=[],
            error="",
        )

    venv_dir = managed_runtime_dir(data_dir)
    search_path = extended_path()
    install_env = dict(os.environ)
    install_env["PATH"] = search_path
    install_env["PYTHONIOENCODING"] = "utf-8"

    def _worker() -> None:
        log_lines: deque[str] = deque(maxlen=20)
        try:
            if force and venv_dir.exists():
                shutil.rmtree(venv_dir, ignore_errors=True)
            venv_dir.parent.mkdir(parents=True, exist_ok=True)
            uv = shutil.which("uv", path=search_path)
            if uv:
                _set_install_state(data_dir, message="Creating isolated environment with uv…")
                rc = _run_logged([uv, "venv", str(venv_dir)], env=install_env, log_lines=log_lines)
                if rc != 0:
                    raise RuntimeError(f"uv venv exited with {rc}")
                py = managed_venv_python(venv_dir)
                _set_install_state(data_dir, message="Installing tooluniverse package with uv pip…")
                rc = _run_logged(
                    [uv, "pip", "install", "--python", str(py), TOOLUNIVERSE_REQUIREMENT],
                    env=install_env,
                    log_lines=log_lines,
                )
                if rc != 0:
                    raise RuntimeError(f"uv pip install tooluniverse exited with {rc}")
            else:
                _set_install_state(data_dir, message="Creating isolated Python virtualenv…")
                rc = _run_logged(
                    [sys.executable, "-m", "venv", str(venv_dir)],
                    env=install_env,
                    log_lines=log_lines,
                )
                if rc != 0:
                    raise RuntimeError(f"python -m venv exited with {rc}")
                py = managed_venv_python(venv_dir)
                _set_install_state(data_dir, message="Upgrading pip in isolated virtualenv…")
                _run_logged(
                    [str(py), "-m", "pip", "install", "--upgrade", "pip"],
                    env=install_env,
                    log_lines=log_lines,
                )
                _set_install_state(data_dir, message="Installing tooluniverse package…")
                rc = _run_logged(
                    [str(py), "-m", "pip", "install", TOOLUNIVERSE_REQUIREMENT],
                    env=install_env,
                    log_lines=log_lines,
                )
                if rc != 0:
                    raise RuntimeError(f"pip install tooluniverse exited with {rc}")

            _set_install_state(data_dir, message="Verifying ToolUniverse stdio entrypoint…")
            _verify_installed_runtime(venv_dir, install_env, log_lines)
            if on_complete is not None:
                on_complete()
            _set_install_state(
                data_dir,
                phase="ready",
                message="ToolUniverse is installed and ready (Compact Mode).",
                finished_at=time.time(),
                log_tail=list(log_lines),
                error="",
            )
        except Exception as exc:  # noqa: BLE001 - captured in install status
            if venv_dir.exists():
                shutil.rmtree(venv_dir, ignore_errors=True)
            _set_install_state(
                data_dir,
                phase="error",
                message="ToolUniverse installation failed.",
                finished_at=time.time(),
                log_tail=list(log_lines),
                error=str(exc),
            )

    thread = threading.Thread(
        target=_worker, name="tooluniverse-install", daemon=True
    )
    thread.start()
    return state


def uninstall_tooluniverse_runtime(data_dir: Path | str) -> bool:
    """Remove the managed ToolUniverse virtualenv if present."""
    venv_dir = managed_runtime_dir(data_dir)
    removed = False
    if venv_dir.exists():
        shutil.rmtree(venv_dir)
        removed = True
    _set_install_state(
        data_dir,
        phase="idle",
        message="" if not removed else "Managed ToolUniverse environment removed.",
        started_at=None,
        finished_at=time.time() if removed else None,
        log_tail=[],
        error="",
    )
    return removed


def list_presets(
    store: Any = None,
    data_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return built-in presets enriched with runtime, install, and registry state."""
    from .manager import MCPRegistryManager

    manager = MCPRegistryManager(store)
    existing_by_id: dict[str, dict[str, Any]] = {}
    if store is not None:
        try:
            existing_by_id = {row["id"]: row for row in manager.list_servers()}
        except Exception:  # noqa: BLE001 - presets remain readable even if store is empty
            existing_by_id = {}

    results: list[dict[str, Any]] = []
    for preset_id, meta in BUILTIN_PRESETS.items():
        server = existing_by_id.get(preset_id)
        if preset_id == TOOLUNIVERSE_PRESET_ID:
            runtime = detect_tooluniverse_runtime(data_dir)
            install_status = get_install_status(data_dir)
        else:
            runtime = {"status": "unknown", "ready": False, "platform_supported": True}
            install_status = _default_install_state()
        results.append(
            {
                **meta,
                "runtime": runtime,
                "install_status": install_status,
                "installed": server is not None,
                "enabled": bool(server.get("enabled", False)) if server is not None else False,
                "server_id": server.get("id") if server is not None else preset_id,
                "server": server,
            }
        )
    return results
