"""Shared visibility rules for files the Artifact capture pipeline records."""

from __future__ import annotations

import os
import re
from pathlib import Path

JUNK_DIR_SEGMENTS = frozenset(
    {"__pycache__", "node_modules", "site-packages", "venv", ".osd_pylibs", ".osd_rlibs"}
)

_INTERNAL_JSON_NAME = re.compile(
    r"science-[a-z0-9_-]+-[0-9a-f]{8,16}\.json|context-output-[0-9a-f]{8,32}\.json",
    re.IGNORECASE | re.ASCII,
)


def _is_ephemeral_job_log(path: str) -> bool:
    parts = Path(path.replace("\\", "/").strip()).parts
    if not parts:
        return False
    name = parts[-1].lower()
    return name == "stderr.log" or (
        len(parts) == 3
        and parts[0].lower() == "hpc"
        and parts[1].lower().startswith("job-")
        and name == "stdout.log"
    )


def is_internal_plumbing_artifact(path: str) -> bool:
    """Identify search receipts, context spillovers, and job logs by path."""
    name = Path(path.replace("\\", "/")).name
    return _is_ephemeral_job_log(path) or bool(_INTERNAL_JSON_NAME.fullmatch(name))


def snapshot_name(filename: str | None) -> str:
    """The readable end of a saved version's file name.

    ``filename`` is a path inside the workspace, folders included, while a disk
    allows 255 bytes for one name. The longest prefix put before this (a pending
    or frozen copy) takes 43, so 212 is what always fitted; a longer path keeps
    its end, which has the file's own name and extension.
    """

    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename or "artifact")
    return safe if len(safe) <= 212 else safe[-212:]


def ignored_artifact_segment(name: str) -> bool:
    """Whether a directory of this name hides everything beneath it."""

    return (
        name.startswith(".")
        or name in JUNK_DIR_SEGMENTS
        or name.endswith((".egg-info", ".dist-info"))
    )


def is_utf8_name(name: str) -> bool:
    """Whether a file name can be stored in the database or sent as JSON.

    A Linux name is any bytes. One that is not UTF-8, often from an older
    Windows or instrument PC, reaches Python with lone surrogates in it.
    """

    if name.isascii():
        return True
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def ignored_artifact_path(path: Path) -> bool:
    if any(ignored_artifact_segment(part) for part in path.parts):
        return True
    return path.name.endswith((".pyc", ".pyo"))


def require_capturable_destination(workspace: Path, target: Path) -> None:
    """Refuse a destination the normal workspace sweep deliberately omits.

    This is a capture-visibility check, not a filesystem authorization check.
    Callers still acquire the existing pinned workspace parent for I/O.
    """
    try:
        relative = target.relative_to(workspace)
    except ValueError:
        raise ValueError("dataset destination must be inside its workspace") from None
    if not relative.parts:
        raise ValueError("dataset destination must name a file within the workspace")
    if ignored_artifact_path(relative):
        raise ValueError("dataset destination is excluded from Artifact capture")
    _require_exact_existing_spelling(workspace, relative)
    parent = target.parent
    while True:
        try:
            (parent / ".git").lstat()
        except FileNotFoundError:
            pass
        except OSError as error:
            raise ValueError(
                "dataset destination capture visibility is unavailable"
            ) from error
        else:
            raise ValueError(
                "dataset destination is inside a repository excluded from Artifact capture"
            )
        if parent == workspace:
            return
        parent = parent.parent


def _require_exact_existing_spelling(workspace: Path, relative: Path) -> None:
    """Refuse a name that reaches an existing entry spelled differently.

    The receipt names the file as the caller spelled it, while the capture
    sweep names it as the directory stores it. On a case- or
    normalization-insensitive filesystem (macOS and Windows defaults)
    ``DATASETS/x.csv`` lands in an existing ``datasets/`` and the two never
    match, so the import would fail only after publishing the file. A name
    that does not exist yet is created with the requested spelling.
    """
    current = workspace
    for part in relative.parts:
        try:
            names = os.listdir(current)
        except FileNotFoundError:
            return
        except OSError as error:
            raise ValueError(
                "dataset destination capture visibility is unavailable"
            ) from error
        if part not in names:
            try:
                os.lstat(current / part)
            except FileNotFoundError:
                return
            except OSError as error:
                raise ValueError(
                    "dataset destination capture visibility is unavailable"
                ) from error
            raise ValueError(
                "dataset destination differs from an existing workspace entry "
                "only by letter case or Unicode normalization; use its exact name"
            )
        current = current / part
