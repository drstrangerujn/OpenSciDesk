"""Bounded unified diff with O(n) prefix/suffix trimming."""
from __future__ import annotations

import difflib
import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from typing import Iterator, Sequence, TypeVar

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


#: A line with at most this many copies in the new file is a cheap place to
#: look for common runs.
_RARE_COPIES = 4
#: Pairs of equal lines `_LineMatcher` lists at once, about 40 bytes each in
#: the worst case. Files with more between their matched parts (thousands of
#: lines that all repeat hundreds of times, in a different order) take the
#: stock search, which keeps nothing per pair.
_MAX_LISTED_PAIRS = 500_000


class _LineMatcher(difflib.SequenceMatcher):
    """``difflib.SequenceMatcher`` for lines, with the same matching blocks.

    The stock search picks the longest common run, then searches the ranges
    on both sides of it again, line by line. When a file consists of records
    of equal size and each record changed (pretty-printed JSON, FASTA, one
    row per group), all runs have the same length, so each search takes one
    record off the front and rescans the rest: 36,000 lines took 17 s.

    Here runs are listed once and placed in the order the stock search
    prefers them: longest first, then earliest in ``a``, then earliest in
    ``b``. A run that touches a block placed before is cut to the parts that
    are still free, and these wait for their own turn. Cutting makes a run
    shorter, so a run that is whole on its turn is the best of its range,
    exactly the one the stock search would return there. Which range is
    handled first does not matter, because ranges are independent.

    Listing has two steps, so that a value repeated in hundreds of records
    does not contribute every pair of its copies. If no stretch of ``a`` has
    more than ``n`` common lines in a row, every run longer than ``n`` has a
    rare line in it and is found from there. Once those are placed, all pairs
    are listed, but only within the gaps.

    Popular lines (difflib's ``autojunk``) are not in ``b2j``; as in the
    stock search they only extend a run that was already chosen, or match at
    the very start of a range without any run.

    A run is kept as ``start in a * (len(b) + 1) + start in b``: one int
    instead of a tuple of two, and in the order wanted.
    """

    def get_matching_blocks(self) -> list[difflib.Match]:
        if self.matching_blocks is not None:
            return self.matching_blocks
        if self.bjunk:
            return super().get_matching_blocks()
        placed = _PlacedBlocks(self.a, self.b)
        placed.place(*self._runs_with_a_rare_line())
        rest = self._runs_in_gaps(placed.gaps())
        if rest is None:
            return super().get_matching_blocks()
        placed.place(rest, 0)
        self.matching_blocks = [
            difflib.Match._make(block) for block in placed.finished()
        ]
        return self.matching_blocks

    def _runs_with_a_rare_line(self) -> tuple[dict[int, list[int]], int]:
        """Runs by size, and the size up to which others may exist."""

        a, b, b2j = self.a, self.b, self.b2j
        n_a, n_b = len(a), len(b)
        base = n_b + 1
        nothing: list[int] = []
        stretch = longest_stretch = 0
        seeds = []
        for i, line in enumerate(a):
            copies = b2j.get(line, nothing)
            if len(copies) > _RARE_COPIES:
                stretch += 1
                continue
            longest_stretch = max(longest_stretch, stretch)
            stretch = 0
            if copies:
                seeds.append((i, copies))
        longest_stretch = max(longest_stretch, stretch)

        runs: dict[int, list[int]] = {}
        listed_to: dict[int, int] = {}  # diagonal -> end in a of its last run
        for i, copies in seeds:
            for j in copies:
                if listed_to.get(j - i, 0) > i:
                    continue
                start, end = i, i + 1
                shift = j - i
                while (
                    start > 0
                    and start + shift > 0
                    and a[start - 1] == b[start - 1 + shift]
                    and a[start - 1] in b2j
                ):
                    start -= 1
                while (
                    end < n_a
                    and end + shift < n_b
                    and a[end] == b[end + shift]
                    and a[end] in b2j
                ):
                    end += 1
                listed_to[shift] = end
                if end - start > longest_stretch:
                    runs.setdefault(end - start, []).append(
                        start * base + start + shift
                    )
        return runs, longest_stretch

    def _runs_in_gaps(
        self, gaps: list[tuple[int, int, int, int]]
    ) -> dict[int, list[int]] | None:
        """Every run inside the gaps by size, or None if there are too many."""

        a, b2j = self.a, self.b2j
        base = len(self.b) + 1
        nothing: list[int] = []
        runs: dict[int, list[int]] = {}
        budget = _MAX_LISTED_PAIRS
        for low_a, high_a, low_b, high_b in gaps:
            open_runs: dict[int, int] = {}  # position after the run in b -> size
            for i in range(low_a, high_a):
                copies = b2j.get(a[i], nothing)
                if copies:
                    first = bisect_left(copies, low_b)
                    copies = copies[first : bisect_left(copies, high_b, first)]
                    budget -= len(copies)
                    if budget < 0:
                        return None
                grown: dict[int, int] = {}
                for j in copies:
                    grown[j + 1] = open_runs.pop(j, 0) + 1
                for end, size in open_runs.items():
                    runs.setdefault(size, []).append((i - size) * base + end - size)
                open_runs = grown
            for end, size in open_runs.items():
                runs.setdefault(size, []).append((high_a - size) * base + end - size)
        return runs


class _PlacedBlocks:
    """The matching blocks chosen so far, in order."""

    def __init__(self, a: Sequence[str], b: Sequence[str]) -> None:
        self.a, self.b = a, b
        # Between two sentinels. Starts ascend in both files, so one position
        # finds a block's neighbours in both.
        self.starts_a = [-1, len(a)]
        self.starts_b = [-1, len(b)]
        self.ends = {-1: (0, 0), len(a): (len(a), len(b))}  # start in a -> ends

    def place(self, waiting: dict[int, list[int]], longer_than: int) -> None:
        """Choose from ``waiting`` all runs of more than ``longer_than`` lines."""

        a, b, starts_a, starts_b, ends = (
            self.a,
            self.b,
            self.starts_a,
            self.starts_b,
            self.ends,
        )
        base = len(b) + 1
        sizes = [-size for size in waiting]
        heapify(sizes)
        while sizes:
            size = -heappop(sizes)
            runs = waiting.pop(size)
            runs.sort()
            for run in runs:
                i, j = divmod(run, base)
                after = bisect_right(starts_a, i)
                low_a, low_b = ends[starts_a[after - 1]]
                high_a, high_b = starts_a[after], starts_b[after]
                end_a, end_b = i + size, j + size
                if i < low_a or j < low_b or end_a > high_a or end_b > high_b:
                    if size - 1 > longer_than:
                        for i, j, part in self._free_parts(i, j, size):
                            if part <= longer_than:
                                continue
                            if part not in waiting:
                                waiting[part] = []
                                heappush(sizes, -part)
                            waiting[part].append(i * base + j)
                    continue
                while i > low_a and j > low_b and a[i - 1] == b[j - 1]:
                    i, j = i - 1, j - 1
                while end_a < high_a and end_b < high_b and a[end_a] == b[end_b]:
                    end_a, end_b = end_a + 1, end_b + 1
                starts_a.insert(after, i)
                starts_b.insert(after, j)
                ends[i] = (end_a, end_b)

    def _free_parts(self, i: int, j: int, size: int) -> Iterator[tuple[int, int, int]]:
        """The parts of a run that lie between blocks, in both files."""

        starts_a, starts_b = self.starts_a, self.starts_b
        while size > 0:
            after = max(bisect_right(starts_a, i), bisect_right(starts_b, j))
            low_a, low_b = self.ends[starts_a[after - 1]]
            skip = max(low_a - i, low_b - j, 0)
            if skip:
                i, j, size = i + skip, j + skip, size - skip
                continue
            free = min(size, starts_a[after] - i, starts_b[after] - j)
            yield i, j, free
            i, j, size = i + free, j + free, size - free

    def gaps(self) -> list[tuple[int, int, int, int]]:
        """Ranges between neighbouring blocks that have lines on both sides."""

        found = []
        for at in range(1, len(self.starts_a)):
            low_a, low_b = self.ends[self.starts_a[at - 1]]
            high_a, high_b = self.starts_a[at], self.starts_b[at]
            if low_a < high_a and low_b < high_b:
                found.append((low_a, high_a, low_b, high_b))
        return found

    def finished(self) -> list[tuple[int, int, int]]:
        """All blocks, with difflib's closing entry.

        Difflib also joins blocks that touch on one diagonal. Without junk
        there are none: the earlier block would have been extended over the
        later one.
        """

        a, b, starts_a = self.a, self.b, self.starts_a
        found: list[tuple[int, int, int]] = []
        for at in range(1, len(starts_a)):
            i, j = self.ends[starts_a[at - 1]]
            next_a, next_b = starts_a[at], self.starts_b[at]
            size = 0
            while (
                i + size < next_a and j + size < next_b and a[i + size] == b[j + size]
            ):
                size += 1
            if size:
                found.append((i, j, size))
            if next_a < len(a):
                found.append((next_a, next_b, self.ends[next_a][0] - next_a))
        found.append((len(a), len(b), 0))
        return found


def _format_range(start: int, stop: int) -> str:
    """A line range of a hunk header, as difflib writes it."""

    length = stop - start
    if length == 1:
        return str(start + 1)
    return f"{start + 1 if length else start},{length}"


def _unified_diff(
    a: Sequence[str], b: Sequence[str], a_name: str, b_name: str, context: int
) -> Iterator[str]:
    """``difflib.unified_diff(a, b, a_name, b_name, n=context)``, faster."""

    started = False
    for group in _LineMatcher(None, a, b).get_grouped_opcodes(context):
        if not started:
            started = True
            yield f"--- {a_name}\n"
            yield f"+++ {b_name}\n"
        first, last = group[0], group[-1]
        range_a = _format_range(first[1], last[2])
        range_b = _format_range(first[3], last[4])
        yield f"@@ -{range_a} +{range_b} @@\n"
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for line in a[i1:i2]:
                    yield " " + line
                continue
            if tag != "insert":
                for line in a[i1:i2]:
                    yield "-" + line
            if tag != "delete":
                for line in b[j1:j2]:
                    yield "+" + line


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

        lines = _unified_diff(sa, sb, a_name, b_name, ctx)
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
