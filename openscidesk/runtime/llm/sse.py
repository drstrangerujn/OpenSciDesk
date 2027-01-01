"""openscidesk/runtime/llm/sse.py - chunk-split-invariant incremental SSE parser."""

from __future__ import annotations

import codecs
from dataclasses import dataclass


@dataclass(frozen=True)
class SseEvent:
    """One decoded Server-Sent Event frame."""

    event: str = "message"
    data: str = ""
    id: str | None = None
    retry: int | None = None


class SseParser:
    """Incremental WHATWG SSE parser invariant to arbitrary byte chunk splits.

    Handles ``\\r\\n``, ``\\n``, and ``\\r`` line endings, multi-line ``data:``
    fields, comment lines (``:...``), optional UTF-8 BOM, and multi-byte UTF-8
    characters split across chunk boundaries.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._started = False
        self._skip_next_lf = False
        self._line_buf: list[str] = []
        self._event_type: str | None = None
        self._data_lines: list[str] = []
        self._has_data = False
        self._last_id: str | None = None
        self._retry: int | None = None

    def feed(self, chunk: bytes | str) -> list[SseEvent]:
        """Feed raw bytes or text and return any completed SSE events."""
        if not chunk:
            return []
        text = self._decoder.decode(chunk, final=False) if isinstance(chunk, bytes) else chunk
        if not text:
            return []
        if not self._started:
            self._started = True
            if text.startswith("\ufeff"):
                text = text[1:]
        return self._consume_text(text)

    def finish(self) -> list[SseEvent]:
        """Flush any buffered bytes/line at EOF and return remaining events."""
        events: list[SseEvent] = []
        tail = self._decoder.decode(b"", final=True)
        if tail:
            if not self._started:
                self._started = True
                if tail.startswith("\ufeff"):
                    tail = tail[1:]
            events.extend(self._consume_text(tail))
        if self._line_buf:
            line = "".join(self._line_buf)
            self._line_buf.clear()
            self._process_line(line, events)
        if self._has_data:
            self._dispatch(events)
        return events

    def _consume_text(self, text: str) -> list[SseEvent]:
        events: list[SseEvent] = []
        pos = 0
        n = len(text)

        if self._skip_next_lf and pos < n:
            if text[pos] == "\n":
                pos += 1
            self._skip_next_lf = False
        if pos >= n:
            return events

        cr = text.find("\r", pos)
        if cr == -1:
            # Fast O(N) C-level path for LF-only streams (no CR anywhere in chunk).
            segment = text[pos:] if pos else text
            parts = segment.split("\n")
            if len(parts) == 1:
                self._line_buf.append(parts[0])
                return events
            if self._line_buf:
                self._line_buf.append(parts[0])
                self._process_line("".join(self._line_buf), events)
                self._line_buf.clear()
                start_idx = 1
            else:
                start_idx = 0
            process = self._process_line
            for idx in range(start_idx, len(parts) - 1):
                process(parts[idx], events)
            if parts[-1]:
                self._line_buf.append(parts[-1])
            return events

        # O(N) pointer scan for CRLF / CR / mixed chunks: each delimiter index is
        # re-searched only after pos passes it, preventing quadratic scans.
        lf = text.find("\n", pos)
        while pos < n:
            if cr != -1 and cr < pos:
                cr = text.find("\r", pos)
            if lf != -1 and lf < pos:
                lf = text.find("\n", pos)
            if cr == -1 and lf == -1:
                self._line_buf.append(text[pos:])
                break

            if cr != -1 and (lf == -1 or cr < lf):
                if self._line_buf:
                    if cr > pos:
                        self._line_buf.append(text[pos:cr])
                    line = "".join(self._line_buf)
                    self._line_buf.clear()
                else:
                    line = text[pos:cr]
                self._process_line(line, events)
                pos = cr + 1
                if pos < n:
                    if text[pos] == "\n":
                        pos += 1
                else:
                    self._skip_next_lf = True
            else:
                if self._line_buf:
                    if lf > pos:
                        self._line_buf.append(text[pos:lf])
                    line = "".join(self._line_buf)
                    self._line_buf.clear()
                else:
                    line = text[pos:lf]
                self._process_line(line, events)
                pos = lf + 1

        return events

    def _process_line(self, line: str, events: list[SseEvent]) -> None:
        if line == "":
            if self._has_data:
                self._dispatch(events)
            else:
                self._event_type = None
                self._retry = None
            return
        if line.startswith(":"):
            return
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""

        if field == "event":
            self._event_type = value
        elif field == "data":
            self._data_lines.append(value)
            self._has_data = True
        elif field == "id":
            if "\x00" not in value:
                self._last_id = value
        elif field == "retry":
            if value.isdigit():
                self._retry = int(value)

    def _dispatch(self, events: list[SseEvent]) -> None:
        events.append(
            SseEvent(
                event=self._event_type or "message",
                data="\n".join(self._data_lines),
                id=self._last_id,
                retry=self._retry,
            )
        )
        self._event_type = None
        self._data_lines.clear()
        self._has_data = False
        self._retry = None
