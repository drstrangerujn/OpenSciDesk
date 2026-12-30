"""Runtime package-installation control tool."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from openai4s.tools.base import Tool


def _runtime_current_env(runtime: Any) -> str | None:
    current = getattr(runtime, "active_env", None) or getattr(runtime, "env_name", None)
    if current:
        return str(current)
    active_env_bin = getattr(runtime, "active_env_bin", None)
    if active_env_bin:
        name = Path(str(active_env_bin)).parent.name
        if name:
            return name
    return None


def _runtime_session_id(runtime: Any) -> str | None:
    session_id = getattr(runtime, "root_frame_id", None) or getattr(
        runtime, "frame_id", None
    )
    if not session_id:
        workspace = getattr(runtime, "_workspace", None)
        frame_getter = getattr(workspace, "_frame_id", None)
        if callable(frame_getter):
            try:
                session_id = frame_getter()
            except Exception:  # noqa: BLE001 - best-effort identity lookup
                session_id = None
    if session_id:
        store = getattr(runtime, "store", None)
        get_frame = getattr(store, "get_frame", None)
        if callable(get_frame):
            try:
                frame = get_frame(str(session_id))
            except Exception:  # noqa: BLE001 - keep raw frame_id on store errors
                frame = None
            if isinstance(frame, dict) and frame.get("root_frame_id"):
                return str(frame["root_frame_id"])
        return str(session_id)
    return None


class EnvCreateTool(Tool):
    """Install requested packages through the kernel preinstall service."""

    name = "env_create"
    host_method = "env_setup"
    description = (
        "Create or update an isolated Conda environment (via micromamba/mamba/conda) "
        "and switch the session kernel to it without mutating the base daemon venv."
    )
    parameters = {
        "properties": {
            "name": {
                "type": "string",
                "minLength": 1,
                "description": "Isolated Conda environment name (e.g. 'scvelo_env').",
            },
            "packages": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": 100,
                "description": "Package names to install inside the isolated environment.",
            },
            "use_pip": {
                "type": "boolean",
                "description": "Install via pip inside the isolated Conda environment.",
            },
            "channels": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "maxItems": 10,
                "description": "Optional Conda channels (defaults to conda-forge, bioconda).",
            },
        },
        "required": ["packages"],
    }
    read_only = False
    side_effect_class = "runtime_mutation"
    resource_key_prefix = "kernel"
    resource_target_default = "environment"

    def permission_target(self, arguments: Any) -> str:
        if not isinstance(arguments, dict):
            return ""
        parts: list[str] = []
        name = str(arguments.get("name") or "").strip()
        if name:
            parts.append(f"name={name}")
        packages = [
            str(package).strip()
            for package in (arguments.get("packages") or [])
            if str(package).strip()
        ]
        if packages:
            parts.append(" ".join(packages))
        if arguments.get("use_pip"):
            parts.append("use_pip=true")
        channels = [
            str(ch).strip()
            for ch in (arguments.get("channels") or [])
            if str(ch).strip()
        ]
        if channels:
            parts.append("channels=" + ",".join(channels))
        return " ".join(parts)

    def declared_failure(self, result: Any) -> str | None:
        detail = super().declared_failure(result)
        if detail is not None:
            return detail
        if not isinstance(result, dict):
            return None
        if result.get("ok") is False:
            if result.get("error"):
                return str(result["error"])
            failed = result.get("failed")
            if isinstance(failed, list) and failed:
                return f"env_create failed: {failed}"
            return "env_create failed"
        if result.get("switch_error"):
            return f"env switch failed: {result['switch_error']}"
        if result.get("error"):
            return str(result["error"])
        return None

    def execute(self, _runtime: Any, arguments: dict) -> dict:
        from openscidesk.conda_isolation import install_isolated

        arguments = arguments or {}
        packages = [
            package
            for package in (arguments.get("packages") or [])
            if isinstance(package, str)
        ]
        name = arguments.get("name") or "analysis"
        if not packages:
            return {
                "name": name,
                "installed": [],
                "ok": True,
                "note": "no packages requested",
            }
        current_env = _runtime_current_env(_runtime)
        session_id = _runtime_session_id(_runtime)
        result = install_isolated(
            packages,
            name=name,
            session_id=session_id,
            current_env=current_env,
            use_pip=bool(arguments.get("use_pip")),
            channels=arguments.get("channels") if isinstance(arguments.get("channels"), list) else None,
        )
        target_env = result.get("name")
        on_switch = getattr(_runtime, "on_env_switch", None)
        if result.get("ok") and result.get("isolated") and target_env and callable(on_switch):
            try:
                on_switch(target_env)
                result["switched_to"] = target_env
            except Exception as exc:  # noqa: BLE001
                result["switch_error"] = str(exc)
                result["note"] = (
                    f"environment '{target_env}' is ready, but switching the "
                    f"kernel failed: {exc}"
                )
        return result


__all__ = ["EnvCreateTool"]
