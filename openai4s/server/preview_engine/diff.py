"""Bounded unified diff with O(n) prefix/suffix trimming."""
from __future__ import annotations

import difflib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Sequence, TypeVar

__all__ = ["BoundedDiff"]

DIFF_CONTENT_TYPE = "text/x-diff; charset=utf-8"
SUMMARY_CONTENT_TYPE = "application/json"
TRUNCATION_MARKER = "\n...(diff truncated)\n"
_BINARY_SNIFF = 8192
_HUNK_RE = re.compile(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@")

_T = TypeVar("_T", str, bytes)


def _split_lines(data: _T) -> list[_T]:
    """Split on ``\\n`` only, keeping line endings (unlike str.splitlines)."""
    nl = "\n" if isinstance(data, str) else b"\n"
    parts = data.split(nl)  # type: ignore[arg-type]
    lines = [p + nl for p in parts[:-1]]  # type: ignore[operator]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _rebase_hunk_header(line: str, offset: int) -> str:
    if not offset:
        return line
    m = _HUNK_RE.match(line)
    if m is None:
        return line
    old_start, old_len, new_start, new_len = m.groups()
    return "@@ -%d%s +%d%s @@%s" % (
        int(old_start) + offset,
        old_len or "",
        int(new_start) + offset,
        new_len or "",
        line[m.end():],
    )


@dataclass
class BoundedDiff:
    max_bytes: int = 2 << 20
    max_lines: int = 20_000
    max_out: int = 1 << 20
    context: int = 3

    def unified(
        self, a: bytes, b: bytes, a_name: str, b_name: str
    ) -> tuple[bytes, str]:
        if (
            b"\0" in a[:_BINARY_SNIFF]
            or b"\0" in b[:_BINARY_SNIFF]
            or len(a) > self.max_bytes
            or len(b) > self.max_bytes
        ):
            return self._summary(_split_lines(a), _split_lines(b))

        la = _split_lines(a.decode("utf-8", errors="replace"))
        lb = _split_lines(b.decode("utf-8", errors="replace"))
        if len(la) + len(lb) > 2 * self.max_lines:
            return self._summary(la, lb)

        n_a, n_b = len(la), len(lb)
        limit = min(n_a, n_b)
        p = 0
        while p < limit and la[p] == lb[p]:
            p += 1
        if p == n_a == n_b:
            return b"", DIFF_CONTENT_TYPE
        s = 0
        suffix_limit = limit - p  # suffix may not overlap the prefix
        while s < suffix_limit and la[n_a - 1 - s] == lb[n_b - 1 - s]:
            s += 1

        ctx = max(0, int(self.context))
        slice_start = max(0, p - ctx)
        tail = max(0, s - ctx)
        sa = la[slice_start : n_a - tail]
        sb = lb[slice_start : n_b - tail]

        lines = difflib.unified_diff(
            sa, sb, fromfile=a_name, tofile=b_name, n=ctx, lineterm="\n"
        )
        return self._render(lines, slice_start), DIFF_CONTENT_TYPE

    # ------------------------------------------------------------------

    @staticmethod
    def _summary(la: Sequence, lb: Sequence) -> tuple[bytes, str]:
        ca, cb = Counter(la), Counter(lb)
        removed = sum((ca - cb).values())
        added = sum((cb - ca).values())
        payload = json.dumps(
            {"mode": "summary", "added": added, "removed": removed},
            separators=(",", ":"),
        )
        return payload.encode("utf-8"), SUMMARY_CONTENT_TYPE

    def _render(self, lines, slice_start: int) -> bytes:
        max_out = max(0, int(self.max_out))
        marker = TRUNCATION_MARKER.encode("utf-8")
        chunks: list[bytes] = []
        size = 0
        for line in lines:
            if line.startswith("@@"):
                line = _rebase_hunk_header(line, slice_start)
            elif not line.endswith("\n"):
                line += "\n\\ No newline at end of file\n"
            enc = line.encode("utf-8")
            if size + len(enc) > max_out:
                budget = max_out - len(marker)
                while chunks and size > budget:
                    size -= len(chunks.pop())
                if budget < 0:
                    return marker[:max_out] if max_out else marker
                return b"".join(chunks) + marker
            chunks.append(enc)
            size += len(enc)
        return b"".join(chunks)
