"""Workspace filename-globbing control tool."""

from __future__ import annotations

import fnmatch
import os
import time
from pathlib import Path
from typing import Any

from openai4s.tools.base import Tool
from openai4s.tools.contexts import WorkspaceToolContext

#: How many matches a single glob returns. Named rather than inline so the
#: bound and the `truncated` flag that reports it cannot drift apart.
_MAX_MATCHES = 1000


def _compile_glob_pattern(pattern: str) -> tuple[bool, Any]:
    """Compile a POSIX-style glob pattern for matching relative paths."""
    norm = pattern.replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    has_globstar = "**" in norm.split("/")
    has_sep = "/" in norm
    # Pre-split segments for exact `**` semantics.
    segments = [seg for seg in norm.split("/") if seg != ""]
    if not segments:
        return True, lambda _rel: False

    def _match_segments(rel_parts: list[str], pat_parts: list[str]) -> bool:
        ri = 0
        pi = 0
        star_pi = -1
        star_ri = -1
        while ri < len(rel_parts):
            if pi < len(pat_parts) and pat_parts[pi] == "**":
                star_pi = pi
                star_ri = ri
                pi += 1
            elif pi < len(pat_parts) and fnmatch.fnmatchcase(rel_parts[ri], pat_parts[pi]):
                ri += 1
                pi += 1
            elif star_pi != -1:
                pi = star_pi + 1
                star_ri += 1
                ri = star_ri
            else:
                return False
        while pi < len(pat_parts) and pat_parts[pi] == "**":
            pi += 1
        return pi == len(pat_parts)

    def _matcher(relative: str) -> bool:
        rel_parts = relative.replace(os.sep, "/").split("/")
        if has_globstar or has_sep:
            return _match_segments(rel_parts, segments)
        return len(rel_parts) == 1 and fnmatch.fnmatchcase(rel_parts[0], segments[0])

    # Determine whether subdirectories must be descended.
    descend = has_globstar or len(segments) > 1
    return descend, _matcher


class GlobFilesTool(Tool):
    """Find files by glob while filtering secret basenames and credential directories."""

    name = "glob_files"
    host_method = "glob"
    description = "Find workspace files by glob pattern, e.g. '**/*.csv'."
    parameters = {
        "properties": {
            "pattern": {
                "type": "string",
                "minLength": 1,
                "description": "Glob pattern.",
            },
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "Directory to glob under (default the workspace root).",
            },
        },
        "required": ["pattern"],
    }
    permission_target_key = "pattern"
    resource_key_prefix = "workspace"
    resource_target_key = "path"
    resource_target_default = "."

    def execute(self, workspace: WorkspaceToolContext, arguments: dict) -> dict:
        from openai4s.host.files import (
            MAX_SCAN_ENTRIES,
            MAX_SCAN_SECONDS,
            BoundedSelection,
            UnsafeWorkspaceCandidate,
        )

        pattern = arguments.get("pattern") or "**/*"
        raw_path = str(arguments.get("path") or "")
        alias_factory = getattr(workspace, "secret_alias_snapshot", None)
        aliases = (
            alias_factory()
            if raw_path and callable(alias_factory)
            else None
        )
        base = (
            workspace.resolve(raw_path, aliases=aliases)
            if raw_path and aliases is not None
            else (
                workspace.resolve(raw_path)
                if raw_path
                else workspace.workspace()
            )
        )
        if not base.exists():
            return {"error": f"glob: path does not exist: {raw_path or '.'}"}
        if not base.is_dir():
            return {"error": f"glob: path is not a directory: {raw_path or '.'}"}
        # Use an explicit `os.scandir` walker so every directory entry visited
        # spends `MAX_SCAN_ENTRIES` and `MAX_SCAN_SECONDS` even when the pattern
        # matches nothing.
        matches = BoundedSelection(_MAX_MATCHES)
        open_candidate = (
            workspace.verified_read_opener(aliases=aliases)
            if aliases is not None
            else workspace.verified_read_opener()
        )
        # A context may exclude whole subtrees (project history) before they
        # count against the scan budget.
        excluded = getattr(workspace, "excluded_from_walk", None)
        descend, match_rel = _compile_glob_pattern(pattern)
        scanned = 0
        scan_truncated = False
        deadline = time.monotonic() + MAX_SCAN_SECONDS
        try:
            stack: list[tuple[Path, str]] = [(base, "")]
            while stack and not scan_truncated:
                current_dir, rel_dir = stack.pop()
                try:
                    with os.scandir(current_dir) as it:
                        for entry in it:
                            entry_path = Path(entry.path)
                            if excluded is not None and excluded(entry_path):
                                if time.monotonic() > deadline:
                                    scan_truncated = True
                                    break
                                continue
                            scanned += 1
                            if scanned > MAX_SCAN_ENTRIES or time.monotonic() > deadline:
                                scan_truncated = True
                                break
                            rel_entry = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                            try:
                                is_dir = entry.is_dir(follow_symlinks=False)
                                is_file = entry.is_file(follow_symlinks=False)
                            except OSError:
                                continue
                            if is_dir:
                                if descend:
                                    stack.append((entry_path, rel_entry))
                                continue
                            if not is_file or not match_rel(rel_entry):
                                continue
                            try:
                                with open_candidate(entry_path) as opened:
                                    relative = opened.relative
                            except (FileNotFoundError, OSError, UnsafeWorkspaceCandidate):
                                continue
                            except ValueError as error:
                                return {"error": f"glob: {error}"}
                            matches.offer(relative)
                except OSError:
                    continue
        finally:
            close_opener = getattr(open_candidate, "close", None)
            if callable(close_opener):
                close_opener()
        # `count` used to be the PRE-slice total beside a sliced list, with no
        # `truncated` key: a 5000-file glob answered `count: 5000` next to 1000
        # entries, and the UI printed "5000 items" over 1000 rows. It also
        # disagreed with `content_search`, whose `count` is the retained
        # number -- one field name, two meanings, in the same tool family.
        #
        # `count` is now what was returned, everywhere. `total_count` keeps the
        # information the old field carried, `dropped` says how much the two
        # differ by, and `truncated` says plainly that they do.
        result = {"pattern": pattern}
        result.update(matches.counters(scan_truncated=scan_truncated))
        result["matches"] = matches.values()
        return result


__all__ = ["GlobFilesTool"]
