"""Artifact version diffs: difflib's exact output without its quadratic search."""

from __future__ import annotations

import difflib
import json
import random

import pytest

from openai4s.server.preview_engine import diff as diff_module
from openai4s.server.preview_engine.diff import BoundedDiff, _LineMatcher


def _both(old: list[str], new: list[str]):
    stock = difflib.SequenceMatcher(None, old, new)
    fast = _LineMatcher(None, old, new)
    return stock.get_matching_blocks(), fast.get_matching_blocks()


def _sequence(rng: random.Random, length: int, distinct: int) -> list[str]:
    kind = rng.randrange(5)
    if kind == 0:
        return [str(rng.randrange(distinct)) for _ in range(length)]
    if kind == 1:
        return [str(index % distinct) for index in range(length)]
    if kind == 2:
        return [f"u{i}" if rng.random() < 0.8 else "" for i in range(length)]
    size = rng.randrange(2, 7)
    fields = [rng.choice("cuurr") for _ in range(size)]
    return [
        {"c": "{", "u": f"id{i}", "r": f"v{rng.randrange(distinct)}"}[fields[i % size]]
        for i in range(length)
    ]


def _edited(rng: random.Random, lines: list[str]) -> list[str]:
    out = list(lines)
    kind = rng.randrange(5)
    if kind == 0:
        step = rng.randrange(1, 12)
        return [f"c{i}" if i % step == 0 else line for i, line in enumerate(out)]
    if kind == 1:
        for _ in range(rng.randrange(1, 20)):
            start = rng.randrange(len(out) + 1)
            out[start : start + rng.randrange(6)] = ["1", "2", "3"][: rng.randrange(4)]
        return out
    if kind == 2 and out:
        start, stop = sorted(rng.randrange(len(out)) for _ in range(2))
        moved = out[start:stop]
        del out[start:stop]
        at = rng.randrange(len(out) + 1)
        out[at:at] = moved
        return out
    if kind == 3:
        return [line for line in out if rng.random() > 0.2]
    return _sequence(rng, rng.randrange(len(out) + 30), rng.choice([2, 5, 50]))


@pytest.mark.parametrize("rare_copies", [0, 1, 4])
@pytest.mark.parametrize("longest", [12, 60, 500])
def test_blocks_and_text_equal_difflib(monkeypatch, longest, rare_copies):
    monkeypatch.setattr(diff_module, "_RARE_COPIES", rare_copies)
    rng = random.Random(longest * 10 + rare_copies)
    for _ in range(1500 // longest + 40):
        old = _sequence(rng, rng.randrange(longest), rng.choice([1, 2, 3, 8, 40, 300]))
        new = _edited(rng, old)
        stock, fast = _both(old, new)
        assert fast == stock
        assert type(fast[0]) is type(stock[0])

        context = rng.randrange(5)
        a = [line + "\n" for line in old]
        b = [line + "\n" for line in new]
        assert list(diff_module._unified_diff(a, b, "x", "y", context)) == list(
            difflib.unified_diff(a, b, "x", "y", n=context)
        )


@pytest.mark.parametrize(
    "old, new",
    [
        ([], []),
        ([], ["x"]),
        (["x"], []),
        (["a", "b", "a", "b"], ["b", "a", "b", "a"]),
        (["x"] * 250, ["x"] * 260),
        (["p"] * 210 + ["one"], ["p"] * 205 + ["one", "p"]),
    ],
)
def test_small_and_popular_cases(old, new):
    stock, fast = _both(old, new)
    assert fast == stock


def _records(count: int, score) -> list[str]:
    rows = [
        {"id": f"g{i}", "cluster": i * 7919 % 12, "score": score(i), "tags": ["x"]}
        for i in range(count)
    ]
    return json.dumps(rows, indent=1).splitlines()


def test_equal_sized_records_are_not_searched_again_and_again():
    """Work is counted, not timed: lines compared or hashed per input line."""

    touched = 0

    class Line(str):
        __slots__ = ()

        def __eq__(self, other):
            nonlocal touched
            touched += 1
            return str.__eq__(self, other)

        def __hash__(self):
            nonlocal touched
            touched += 1
            return str.__hash__(self)

    per_line = []
    for count in (300, 1200):
        old = [Line(line) for line in _records(count, lambda i: i)]
        new = [Line(line) for line in _records(count, lambda i: i + 0.5)]
        matcher = _LineMatcher(None, old, new)
        touched = 0
        blocks = matcher.get_matching_blocks()
        assert len(blocks) > count
        per_line.append(touched / len(old))
    assert per_line[1] < 1.5 * per_line[0]


def test_too_many_equal_pairs_use_the_stock_search(monkeypatch):
    rng = random.Random(4)
    old = [str(rng.randrange(30)) for _ in range(150)]
    new = [str(rng.randrange(30)) for _ in range(150)]
    expected = difflib.SequenceMatcher(None, old, new).get_matching_blocks()
    calls = []
    original = difflib.SequenceMatcher.find_longest_match

    def counting(self, *args, **kwargs):
        calls.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(difflib.SequenceMatcher, "find_longest_match", counting)
    assert _LineMatcher(None, old, new).get_matching_blocks() == expected
    assert not calls
    monkeypatch.setattr(diff_module, "_MAX_LISTED_PAIRS", 100)
    assert _LineMatcher(None, old, new).get_matching_blocks() == expected
    assert calls


def test_bounded_diff_is_byte_identical_to_difflib():
    old = _records(400, lambda i: i)
    new = _records(400, lambda i: i * 2)
    new[100:103] = []
    a, b = "\n".join(old), "\n".join(new) + "\n"
    body, content_type = BoundedDiff().unified(a.encode(), b.encode(), "v1", "v\u00e9")
    assert content_type.startswith("text/x-diff")

    lines = difflib.unified_diff(
        a.splitlines(True), b.splitlines(True), "v1", "v\u00e9"
    )
    expected = "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in lines
    )
    assert body.decode("utf-8") == expected
