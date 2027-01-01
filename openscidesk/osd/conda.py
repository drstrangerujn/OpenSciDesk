"""Zero-legacy Conda / Micromamba executable discovery for OpenSciDesk."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

__all__ = ["discover_conda_exe"]


def _default_data_dir() -> Path:
    raw = (os.environ.get("OPENSCIDESK_DATA_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".openscidesk"


def discover_conda_exe(data_dir: Path | str | None = None) -> tuple[str | None, str]:
    """Return ``(executable_path, flavor)`` where flavor is ``'micromamba'|'mamba'|'conda'``."""
    for env_var, default_flavor in (
        ("OPENSCIDESK_MAMBA_EXE", "micromamba"),
        ("OPENAI4S_MAMBA_EXE", "micromamba"),
        ("MAMBA_EXE", "micromamba"),
        ("CONDA_EXE", "conda"),
    ):
        val = (os.environ.get(env_var) or "").strip()
        if not val:
            continue
        candidate = Path(val).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            name = candidate.name
            flavor = (
                "micromamba"
                if "micromamba" in name
                else ("mamba" if "mamba" in name else default_flavor)
            )
            return str(candidate), flavor

    base = Path(data_dir).expanduser() if data_dir is not None else _default_data_dir()
    home = Path.home()
    candidates: list[tuple[Path, str]] = [
        (base / "conda" / "bin" / "micromamba", "micromamba"),
        (home / ".claude-science" / "conda" / "bin" / "micromamba", "micromamba"),
        (home / ".local" / "bin" / "micromamba", "micromamba"),
        (Path("/usr/local/bin/micromamba"), "micromamba"),
        (home / "miniforge3" / "bin" / "mamba", "mamba"),
        (home / "mambaforge" / "bin" / "mamba", "mamba"),
        (home / "miniforge3" / "bin" / "conda", "conda"),
        (home / "miniconda3" / "bin" / "conda", "conda"),
        (home / "anaconda3" / "bin" / "conda", "conda"),
        (Path("/opt/conda/bin/conda"), "conda"),
    ]
    for path, flavor in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path), flavor

    for cmd, flavor in (("micromamba", "micromamba"), ("mamba", "mamba"), ("conda", "conda")):
        found = shutil.which(cmd)
        if found:
            return found, flavor

    return None, ""
