"""Runtime package-installation control tool."""

from __future__ import annotations

from typing import Any

from openai4s.tools.base import Tool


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
        packages = arguments.get("packages") or []
        if packages:
            return " ".join(str(package) for package in packages)
        return str(arguments.get("name") or "")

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
        current_env = getattr(_runtime, "active_env", None) or getattr(_runtime, "env_name", None)
        session_id = getattr(_runtime, "root_frame_id", None) or getattr(_runtime, "frame_id", None)
        result = install_isolated(
            packages,
            name=name,
            session_id=str(session_id) if session_id else None,
            current_env=str(current_env) if current_env else None,
            use_pip=bool(arguments.get("use_pip")),
            channels=arguments.get("channels") if isinstance(arguments.get("channels"), list) else None,
        )
        target_env = result.get("name")
        on_switch = getattr(_runtime, "on_env_switch", None)
        if result.get("ok") and result.get("isolated") and target_env and callable(on_switch):
            try:
                on_switch(target_env)
                result["switched_to"] = target_env
            except Exception:  # noqa: BLE001
                pass
        return result


__all__ = ["EnvCreateTool"]
