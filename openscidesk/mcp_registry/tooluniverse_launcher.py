"""Portable stdio launcher for ToolUniverse MCP in Compact Mode.

Resolves ToolUniverse in priority order without inflating OpenSciDesk's slim
desktop bundles:
  1. Isolated managed venv under ``<data_dir>/mcp-runtimes/tooluniverse``.
  2. Existing ``tooluniverse-smcp-stdio`` or ``tooluniverse`` on ``PATH``
     (extended with common user bin directories).
  3. ``uvx --from tooluniverse==<pinned> tooluniverse-smcp-stdio --compact-mode``.

Stdout is reserved strictly for JSON-RPC frames; all diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Mapping

__all__ = [
    "TOOLUNIVERSE_REQUIREMENT",
    "extended_path",
    "managed_runtime_dir",
    "managed_venv_python",
    "resolve_tooluniverse_command",
    "workspace_dir",
    "main",
]

_EXTRA_BIN_DIRS = (".local/bin", "/opt/homebrew/bin", "/usr/local/bin")
_MANAGED_REL = Path("mcp-runtimes") / "tooluniverse"
_WORKSPACE_REL = Path("tooluniverse")
_STDIO_BIN = "tooluniverse-smcp-stdio"
_DEFAULT_BIN = "tooluniverse"

#: The release OpenSciDesk downloads. Without a version every start could fetch
#: and run whatever was uploaded last. To move it, install the new release and
#: check that ``tooluniverse-smcp-stdio --compact-mode`` lists its tools.
TOOLUNIVERSE_REQUIREMENT = "tooluniverse==1.6.4"


def _is_windows() -> bool:
    return os.name == "nt"


def managed_runtime_dir(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / _MANAGED_REL


def workspace_dir(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / _WORKSPACE_REL


def _venv_bin_dir(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts" if _is_windows() else "bin")


def _exe_candidates(directory: Path, name: str) -> list[Path]:
    if _is_windows():
        return [directory / f"{name}.exe", directory / f"{name}.cmd", directory / name]
    return [directory / name]


def managed_venv_python(venv_dir: Path) -> Path:
    bin_dir = _venv_bin_dir(venv_dir)
    for name in ("python.exe", "python3", "python"):
        candidate = bin_dir / name
        if candidate.is_file():
            return candidate
    return bin_dir / ("python.exe" if _is_windows() else "python")


def extended_path(env: Mapping[str, str] | None = None) -> str:
    source = os.environ if env is None else env
    raw = str(source.get("PATH") or "")
    parts = [p for p in raw.split(os.pathsep) if p]
    home = str(source.get("HOME") or Path.home())
    extras = [
        str(Path(home) / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    for item in extras:
        if item and item not in parts:
            parts.append(item)
    return os.pathsep.join(parts)


def _managed_has_package(venv_dir: Path) -> bool:
    if (venv_dir / "pyvenv.cfg").is_file():
        lib_dir = venv_dir / "Lib" / "site-packages" / "tooluniverse"
        if lib_dir.is_dir():
            return True
        for candidate in (venv_dir / "lib").glob("python*/site-packages/tooluniverse"):
            if candidate.is_dir():
                return True
    return False


def _which(name: str, search_path: str) -> str | None:
    return shutil.which(name, path=search_path)


def resolve_tooluniverse_command(
    data_dir: Path | str | None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str] | None, str, dict[str, str], Path | None]:
    """Return ``(argv, runtime_kind, extra_env, cwd)`` without mutating disk."""
    source_env = os.environ if env is None else env
    search_path = extended_path(source_env)
    cwd = workspace_dir(data_dir) if data_dir else None
    extra_env: dict[str, str] = {
        "TOOLUNIVERSE_STDIO_MODE": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    if search_path:
        extra_env["PATH"] = search_path

    # 1) Isolated managed virtualenv inside OpenSciDesk data_dir
    if data_dir:
        venv_dir = managed_runtime_dir(data_dir)
        bin_dir = _venv_bin_dir(venv_dir)
        for name in (_STDIO_BIN, _DEFAULT_BIN):
            for candidate in _exe_candidates(bin_dir, name):
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    argv = [str(candidate)]
                    if name == _STDIO_BIN:
                        argv.append("--compact-mode")
                    return argv, "managed_venv", extra_env, cwd
        py = managed_venv_python(venv_dir)
        if py.is_file() and _managed_has_package(venv_dir):
            return (
                [
                    str(py),
                    "-c",
                    "from tooluniverse.smcp_server import run_default_stdio_server; "
                    "run_default_stdio_server()",
                ],
                "managed_venv",
                extra_env,
                cwd,
            )

    # 2) Existing global/user ToolUniverse executable
    for name in (_STDIO_BIN, _DEFAULT_BIN):
        found = _which(name, search_path)
        if found:
            argv = [found]
            if name == _STDIO_BIN:
                argv.append("--compact-mode")
            return argv, "system", extra_env, cwd

    # 3) uvx fallback
    uvx = _which("uvx", search_path)
    if uvx:
        return (
            [uvx, "--from", TOOLUNIVERSE_REQUIREMENT, _STDIO_BIN, "--compact-mode"],
            "uvx",
            extra_env,
            cwd,
        )

    return None, "not_installed", extra_env, cwd


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="openscidesk-tooluniverse-launcher",
        description="Launch ToolUniverse MCP over stdio in Compact Mode.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="OpenSciDesk data directory holding managed runtime and workspace cache.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    data_dir = args.data_dir or os.environ.get("OPENAI4S_DATA_DIR") or os.environ.get("OPENSCIDESK_DATA_DIR")
    cmd, _kind, extra_env, cwd = resolve_tooluniverse_command(data_dir)
    if not cmd:
        sys.stderr.write(
            "ToolUniverse runtime is not installed.\n"
            "Install it from OpenSciDesk Settings -> Connectors -> ToolUniverse, "
            f"or run: uv pip install {TOOLUNIVERSE_REQUIREMENT} (or install uv for uvx).\n"
        )
        return 2

    launch_env = dict(os.environ)
    launch_env.update(extra_env)
    if cwd is not None:
        cwd.mkdir(parents=True, exist_ok=True)
        os.chdir(cwd)

    if _is_windows():
        completed = subprocess.run(cmd, env=launch_env, cwd=str(cwd) if cwd else None)
        return int(completed.returncode)

    os.execvpe(cmd[0], cmd, launch_env)
    return 0  # pragma: no cover - unreachable after execvpe


if __name__ == "__main__":
    raise SystemExit(main())
