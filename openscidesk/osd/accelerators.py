"""Host-local accelerator discovery with zero optional runtime dependencies."""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from typing import Any

_MEMORY_MIB = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*MiB\s*$", re.IGNORECASE)


class LocalAcceleratorService:
    """Probe local NVIDIA GPU hardware and container runtimes."""

    def __init__(
        self,
        *,
        which: Callable[[str], str | None] = shutil.which,
        run: Callable[..., Any] = subprocess.run,
    ) -> None:
        self._which = which
        self._run = run

    def status(self) -> dict[str, Any]:
        binary = self._which("nvidia-smi")
        runtimes = [
            name for name in ("docker", "podman") if self._which(name) is not None
        ]
        base: dict[str, Any] = {
            "available": False,
            "vendor": "nvidia",
            "source": "nvidia-smi",
            "probe_executable": binary,
            "gpu_count": 0,
            "devices": [],
            "container_runtimes": runtimes,
            "probe_error": None,
            "note": "No local NVIDIA GPU was detected.",
        }
        if binary is None:
            base["probe_error"] = "nvidia-smi is not installed or not on PATH"
            return base
        try:
            process = self._run(
                [
                    binary,
                    "--query-gpu=index,name,memory.total,driver_version",
                    "--format=csv,noheader",
                ],
                capture_output=True,
                text=True,
                timeout=6,
            )
        except Exception as error:  # noqa: BLE001
            base["probe_error"] = f"{type(error).__name__}: {error}"
            base["note"] = "The local GPU probe could not be completed."
            return base
        if process.returncode != 0:
            detail = (process.stderr or process.stdout or "").strip()[-1000:]
            base["probe_error"] = (
                f"nvidia-smi exited with status {process.returncode}"
                + (f": {detail}" if detail else "")
            )
            base["note"] = "nvidia-smi is present but could not query the driver."
            return base

        devices = []
        for line in process.stdout.splitlines():
            fields = [field.strip() for field in line.split(",", 3)]
            if len(fields) != 4:
                continue
            match = _MEMORY_MIB.fullmatch(fields[2])
            devices.append(
                {
                    "index": fields[0],
                    "name": fields[1],
                    "memory_total_mib": float(match.group(1)) if match else None,
                    "driver_version": fields[3],
                }
            )
        if not devices:
            base["probe_error"] = "nvidia-smi returned no parseable GPU rows"
            base["note"] = "nvidia-smi ran but returned no local GPU inventory."
            return base
        base.update(
            {
                "available": True,
                "gpu_count": len(devices),
                "devices": devices,
                "note": (
                    "Local GPU hardware is visible. Model backends and checkpoints "
                    "must be checked separately."
                ),
            }
        )
        return base

    def legacy_web_status(self) -> dict[str, Any]:
        """Keep the ``GET /compute/gpu`` response contract stable."""
        status = self.status()
        devices = status["devices"]
        first = devices[0] if devices else {}
        return {
            "available": status["available"],
            "gpu_name": first.get("name"),
            "gpu_count": status["gpu_count"],
            "cuda_version": first.get("driver_version"),
            "note": (
                "GPU detected via nvidia-smi."
                if status["available"]
                else "No usable local NVIDIA GPU was detected."
            ),
        }


__all__ = ["LocalAcceleratorService"]
