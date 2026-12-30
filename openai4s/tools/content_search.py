"""Workspace regex-search control tool."""

from __future__ import annotations

import fnmatch
import os
import re
import time
from pathlib import Path
from typing import Any

try:
    from re import _parser as _re_parser
except ImportError:  # pragma: no cover - Python < 3.11
    import sre_parse as _re_parser  # type: ignore[no-redef]

from openai4s.tools.base import Tool
from openai4s.tools.contexts import WorkspaceToolContext

#: Hits one search returns. Named rather than inline so the bound and the
#: `truncated` flag that reports it cannot drift apart.
_MAX_HITS = 200
#: Files one search will open. `sorted(base.rglob(...))` materialised every
#: path in the tree before the first file was read, so the hit cap bounded the
#: reply while nothing bounded the work.
_MAX_FILES = 5000
_MAX_SEARCH_PATTERN_LENGTH = 512
_DEADLINE_LINE_INTERVAL = 1024


def _has_unsafe_repeat(nodes: Any, *, in_repeat: bool = False) -> bool:
    """Detect nested quantifiers, backreferences, or ambiguous repeated branches."""
    repeat_ops = (
        _re_parser.MAX_REPEAT,
        _re_parser.MIN_REPEAT,
        getattr(_re_parser, "POSSESSIVE_REPEAT", None),
    )
    assert_ops = (
        getattr(_re_parser, "ASSERT", None),
        getattr(_re_parser, "ASSERT_NOT", None),
    )
    for op, av in nodes:
        if op in repeat_ops and op is not None:
            _min_c, max_c, inner = av
            multi = max_c == _re_parser.MAXREPEAT or max_c > 1
            if in_repeat and multi:
                return True
            if _has_unsafe_repeat(inner, in_repeat=in_repeat or multi):
                return True
        elif op == _re_parser.SUBPATTERN:
            if _has_unsafe_repeat(av[-1], in_repeat=in_repeat):
                return True
        elif op in assert_ops and op is not None:
            if _has_unsafe_repeat(av[1], in_repeat=in_repeat):
                return True
        elif op == _re_parser.BRANCH:
            branches = av[1]
            if in_repeat and len(branches) > 1:
                for branch in branches:
                    if _has_unsafe_repeat(branch, in_repeat=True):
                        return True
                # Repeated alternation over overlapping or variable-length
                # prefixes (such as ``(a|aa)+``) can backtrack exponentially.
                if len(branches) >= 2:
                    return True
            for branch in branches:
                if _has_unsafe_repeat(branch, in_repeat=in_repeat):
                    return True
        elif op == _re_parser.GROUPREF and in_repeat:
            return True
    return False


def check_safe_search_pattern(pattern: str) -> None:
    """Reject ReDoS-prone regex patterns before compilation."""
    if len(pattern) > _MAX_SEARCH_PATTERN_LENGTH:
        raise re.error("search pattern exceeds maximum length")
    parsed = _re_parser.parse(pattern)
    if _has_unsafe_repeat(parsed):
        raise re.error("search pattern contains unsafe nested quantifiers")


def _matches_include(relative: str, include: str | None) -> bool:
    if not include:
        return True
    posix = relative.replace(os.sep, "/")
    if "/" not in include:
        return fnmatch.fnmatch(posix.rsplit("/", 1)[-1], include)
    if fnmatch.fnmatch(posix, include):
        return True
    if include.startswith("**/") and fnmatch.fnmatch(posix, include[3:]):
        return True
    return False


def _scandir_files(
    base: Path,
    *,
    excluded: Any,
    deadline: float,
    max_entries: int,
) -> tuple[list[Path], bool]:
    """Walk ``base`` with ``os.scandir`` counting every entry visited."""
    found: list[Path] = []
    scanned = 0
    truncated = False
    stack = [base]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    if excluded is not None and excluded(entry_path):
                        if time.monotonic() > deadline:
                            return found, True
                        continue
                    scanned += 1
                    if scanned > max_entries or time.monotonic() > deadline:
                        return found, True
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry_path)
                        elif entry.is_file(follow_symlinks=False):
                            found.append(entry_path)
                    except OSError:
                        continue
        except OSError:
            continue
    return found, truncated


class ContentSearchTool(Tool):
    """Regex-search UTF-8 workspace files and return bounded structured hits."""

    name = "content_search"
    host_method = "grep"
    description = "Regex-search the contents of workspace files."
    parameters = {
        "properties": {
            "pattern": {
                "type": "string",
                "minLength": 1,
                "description": "Regular expression.",
            },
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "Directory to search under (default the workspace root).",
            },
            "include": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Glob limiting which files are searched, e.g. '*.py'. "
                    "Applied recursively, like the unfiltered search."
                ),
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
            BoundedTextReader,
            UnsafeWorkspaceCandidate,
        )

        pattern = arguments.get("pattern") or ""
        if not pattern:
            return {"error": "grep: empty pattern"}
        try:
            check_safe_search_pattern(pattern)
            regex = re.compile(pattern)
        except re.error as error:
            return {"error": f"grep: bad regex: {error}"}
        include = arguments.get("include")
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
            return {"error": f"grep: path does not exist: {raw_path or '.'}"}
        is_single_file = base.is_file()
        if not is_single_file and not base.is_dir():
            return {"error": f"grep: path is not a directory or file: {raw_path or '.'}"}
        candidates = BoundedSelection(_MAX_FILES)
        open_candidate = (
            workspace.verified_read_opener(aliases=aliases)
            if aliases is not None
            else workspace.verified_read_opener()
        )
        # A context may exclude whole subtrees (project history) before they
        # count against the scan budget.
        excluded = getattr(workspace, "excluded_from_walk", None)
        scan_truncated = False
        deadline = time.monotonic() + MAX_SCAN_SECONDS
        hits: list[dict] = []
        hit_cap = False
        files_searched = 0
        files_truncated = 0
        files_skipped = 0
        try:
            if is_single_file:
                walked_paths = [base]
            else:
                walked_paths, scan_truncated = _scandir_files(
                    base,
                    excluded=excluded,
                    deadline=deadline,
                    max_entries=MAX_SCAN_ENTRIES,
                )
            for path in walked_paths:
                if time.monotonic() > deadline:
                    scan_truncated = True
                    break
                try:
                    with open_candidate(path) as opened:
                        relative = opened.relative
                except (FileNotFoundError, OSError, UnsafeWorkspaceCandidate):
                    continue
                except ValueError as error:
                    return {"error": f"grep: {error}"}
                if not is_single_file and not _matches_include(relative, include):
                    continue
                candidates.offer(relative, path)
            for _relative, path in candidates.items():
                if time.monotonic() > deadline:
                    scan_truncated = True
                    break
                try:
                    opened = open_candidate(path)
                except (FileNotFoundError, OSError, UnsafeWorkspaceCandidate):
                    continue
                except ValueError as error:
                    return {"error": f"grep: {error}"}
                files_searched += 1
                # Streamed under a byte budget from the same descriptor whose
                # identity and link count were validated.  Reopening `path` here
                # would recreate the check/use race this boundary exists to close.
                reader = BoundedTextReader(opened.handle)
                try:
                    with opened:
                        for line_number, line in enumerate(reader.lines(), 1):
                            if (
                                line_number % _DEADLINE_LINE_INTERVAL == 0
                                and time.monotonic() > deadline
                            ):
                                scan_truncated = True
                                break
                            if regex.search(line):
                                hits.append(
                                    {
                                        "file": opened.relative,
                                        "line": line_number,
                                        "text": line[:400],
                                    }
                                )
                                if len(hits) >= _MAX_HITS:
                                    hit_cap = True
                                    break
                except (OSError, UnicodeDecodeError):
                    files_skipped += 1
                    continue
                if reader.budget_exhausted:
                    files_truncated += 1
                if hit_cap or scan_truncated:
                    break
        finally:
            close_opener = getattr(open_candidate, "close", None)
            if callable(close_opener):
                close_opener()
        result = {"pattern": pattern, "count": len(hits), "matches": hits}
        if files_skipped:
            result["files_skipped"] = files_skipped
        if hit_cap or candidates.dropped or scan_truncated or files_truncated:
            # An unqualified empty-ish result reads as "not in this tree", so a
            # search that stopped early has to say which bound stopped it: the
            # hit cap, the file cap, the walk, or a file too large to finish.
            result["truncated"] = True
            result["files_searched"] = files_searched
            result["files_seen"] = candidates.seen
            if candidates.dropped:
                result["files_dropped"] = candidates.dropped
            if files_truncated:
                result["files_truncated"] = files_truncated
            if scan_truncated:
                result["scan_truncated"] = True
        return result


__all__ = ["ContentSearchTool", "check_safe_search_pattern"]
