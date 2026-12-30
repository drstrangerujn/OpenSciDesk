"""UTF-8 workspace file-reading control tool."""

from __future__ import annotations

from typing import Any

from openai4s.tools.base import Tool
from openai4s.tools.contexts import WorkspaceToolContext

#: How much decoded text one window may return. `limit` bounds how many lines
#: come back and says nothing about how long they are, so a thousand-line
#: window over megabyte-long lines was a gigabyte of "bounded" reply.
_MAX_CONTENT_CHARS = 400_000
_NEWLINE_SAMPLE_BYTES = 65_536


def _detect_crlf(handle: Any) -> bool:
    """Best-effort check whether a seekable binary handle uses CRLF endings."""
    try:
        if not handle.seekable():
            return False
        pos = handle.tell()
        sample = handle.read(_NEWLINE_SAMPLE_BYTES)
        handle.seek(pos)
    except (AttributeError, OSError):
        return False
    if not isinstance(sample, (bytes, bytearray)):
        return False
    crlf = sample.count(b"\r\n")
    lf = sample.count(b"\n") - crlf
    return crlf > 0 and crlf >= lf


class ReadTextFileTool(Tool):
    """Read a bounded line window, preserving the binary-file response shape."""

    name = "read_text_file"
    host_method = "read_file"
    description = "Read a UTF-8 text file from the workspace, optionally a line window."
    parameters = {
        "properties": {
            "path": {
                "type": "string",
                "minLength": 1,
                "description": "File to read.",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "0-based first line to return.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10000,
                "description": "Maximum number of lines to return.",
            },
        },
        "required": ["path"],
    }
    permission_target_key = "path"
    secret_path_key = "path"
    resource_key_prefix = "workspace"
    resource_target_key = "path"

    def render_observation(self, result: Any) -> str | None:
        """Keep paging metadata before the body so truncation cannot erase it."""
        if not isinstance(result, dict) or not isinstance(result.get("content"), str):
            return None
        from openai4s.tools.registry import _render_result_body

        body = _render_result_body(result)
        header_len = len(f"[Tool: {self.name}]\n")
        if not result.get("truncated") and header_len + len(body) <= self.output_limit:
            return None
        content = result["content"]
        offset = int(result.get("offset") or 0)
        total = result.get("total_lines")
        shown_lines = content.count("\n") + (1 if content else 0)
        newline_style = result.get("newline")
        meta = [
            f"path={result.get('path', '')}",
            f"offset={offset}",
        ]
        if isinstance(total, int) and not isinstance(total, bool):
            meta.append(f"total_lines={total}")
        if newline_style:
            meta.append(f"newline={newline_style}")
        header = f"[{', '.join(meta)}, truncated=true]\n"
        # Account for the body potentially being clipped by format_tool_result.
        budget = max(0, self.output_limit - header_len - len(header))
        note = "\n… [truncated]"
        if len(content) > budget:
            keep = max(0, budget - len(note) - 80)
            kept = content[:keep]
            visible_lines = kept.count("\n") + (1 if kept else 0)
            next_offset = offset + max(1, visible_lines)
            meta.append(f"shown_lines={visible_lines}")
            meta.append(f"next_offset={next_offset}")
            header = f"[{', '.join(meta)}, truncated=true]\n"
            room = max(0, self.output_limit - header_len - len(header) - len(note))
            return header + content[:room] + note
        next_offset = offset + max(1, shown_lines)
        meta.append(f"shown_lines={shown_lines}")
        meta.append(f"next_offset={next_offset}")
        header = f"[{', '.join(meta)}, truncated=true]\n"
        room = max(0, self.output_limit - header_len - len(header))
        return header + content[:room]

    def execute(self, workspace: WorkspaceToolContext, arguments: dict) -> dict:
        # Deferred: `openai4s.host` is a ~40 ms package import and
        # `openai4s.tools` sits on the CLI's startup path, while by the time a
        # tool executes the dispatcher has already imported it. `host.files`
        # reaches into `tools.registry` the same way, from the other side.
        from openai4s.host.files import BoundedTextReader

        offset = max(0, int(arguments.get("offset") or 0))
        limit = max(1, int(arguments.get("limit") or 2000))
        window_end = offset + limit
        opened = workspace.open_verified_read(arguments.get("path", ""))
        # Streamed under a byte budget instead of `read_bytes()` -> `decode()`
        # -> `splitlines()` -> slice. Measured before this: returning two lines
        # of a 256 MB output peaked at 768 MB in the daemon -- the bytes, the
        # decoded string and the line list -- for a ten-character reply.
        with opened:
            is_crlf = _detect_crlf(opened.handle)
            reader = BoundedTextReader(opened.handle)
            window: list[str] = []
            retained_chars = 0
            content_truncated = False
            try:
                for index, line in enumerate(reader.lines()):
                    # Lines past the window are still counted, never kept: that is
                    # what keeps `total_lines` meaningful inside the budget.
                    if index < offset or index >= window_end or content_truncated:
                        continue
                    room = _MAX_CONTENT_CHARS - retained_chars
                    if len(line) <= room:
                        window.append(line)
                        retained_chars += len(line)
                        continue
                    # One line larger than the whole budget must still be cut, or
                    # the bound is defeated by a single no-newline blob.
                    if room > 0:
                        window.append(line[:room])
                        retained_chars += room
                    content_truncated = True
            except UnicodeDecodeError:
                return {
                    "path": opened.relative,
                    "binary": True,
                    "size_bytes": opened.size_bytes,
                    "content": "",
                }
            except OSError as error:
                return {"error": f"read_file: {error}"}
        result = {
            "path": opened.relative,
            "total_lines": reader.lines_read,
            "offset": offset,
            "content": "\n".join(window),
            "truncated": (
                content_truncated
                or reader.budget_exhausted
                or window_end < reader.lines_read
            ),
        }
        if is_crlf:
            result["newline"] = "crlf"
        if content_truncated or reader.budget_exhausted:
            # Only when a budget actually bit, so an ordinary read keeps the
            # shape callers already parse. The counters are `jobs.py`'s:
            # `truncated` alone says something was dropped but not how much,
            # and here it also cannot say that `total_lines` stopped being a
            # total -- `scanned_bytes` under `size_bytes` is what says that.
            result["budget_truncated"] = True
            result["seen_chars"] = reader.chars_read
            result["retained_chars"] = retained_chars
            result["dropped_chars"] = max(0, reader.chars_read - retained_chars)
            result["scanned_bytes"] = reader.bytes_read
            result["size_bytes"] = opened.size_bytes
            if reader.long_line_split:
                result["long_line_split"] = True
        return result


__all__ = ["ReadTextFileTool"]
