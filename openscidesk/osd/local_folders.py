"""G8 local folder browser for project-root selection in the OpenSciDesk WebUI."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from openscidesk.api.http_util import SENSITIVE_PATH_NAMES

#: Directories hidden from the local folder browser and blocked from traversal.
SENSITIVE_DIR_NAMES: frozenset[str] = SENSITIVE_PATH_NAMES | frozenset(
    {
        ".kube",
        ".azure",
        ".gcloud",
        ".pki",
        ".password-store",
        ".docker",
    }
)


def _is_hidden_sensitive(name: str) -> bool:
    low = name.strip().casefold()
    return low in SENSITIVE_DIR_NAMES or low.startswith(".env.")


def list_local_folders(path: str | None = None) -> dict[str, Any]:
    """List child directories under *path* (defaulting to ``Path.home()``).

    Refuses NUL bytes, non-existent paths, non-directories, and sensitive
    credential directories, and omits sensitive directories from ``entries``.
    """
    home = Path.home().resolve()
    if path is None or not str(path).strip():
        target = home
    else:
        raw = str(path)
        if "\x00" in raw:
            raise ValueError("path must not contain NUL bytes")
        target = Path(raw).expanduser().resolve()

    if not target.exists():
        raise ValueError(f"directory does not exist: {target}")
    if not target.is_dir():
        raise ValueError(f"path is not a directory: {target}")

    for part in target.parts:
        if part and _is_hidden_sensitive(part):
            raise ValueError(f"access to sensitive directory is blocked: {part}")

    entries: list[dict[str, Any]] = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if not name or _is_hidden_sensitive(name):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                child_path = target / name
                entries.append(
                    {
                        "name": name,
                        "path": str(child_path),
                        "is_dir": True,
                    }
                )
    except PermissionError as exc:
        raise PermissionError(f"permission denied reading directory: {target}") from exc

    entries.sort(key=lambda item: (item["name"].startswith("."), item["name"].casefold()))

    parent_path = target.parent
    parent_out: str | None = None if parent_path == target else str(parent_path)
    return {
        "path": str(target),
        "parent": parent_out,
        "entries": entries,
        "home": str(home),
    }


__all__ = ["SENSITIVE_DIR_NAMES", "list_local_folders"]
