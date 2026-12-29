"""The placeholder check reports the same spans, in time that follows the text."""

from __future__ import annotations

import random

import pytest

from openscidesk.review import deterministic_gates as gates

PIECES = (
    "TODO", "TBD", "[TODO x]", "[placeholder a TBD]", "<TODO>", "{{TODO y}}",
    "{{ placeholder }}", "[1]", "[a,b]", "{{artifact:x}}", "`TODO`", "FIXME",
    "```\nTODO\n```", "```py\n", "\n", "\n\n", " ", "word ", "[[TODO]]",
    "{{TODO [TBD]}}", "[TODO", "xTODO", "\r", "\u2028", "<TBD>[TBD]",
)  # fmt: skip


def _text(rng):
    return "".join(rng.choice(PIECES) for _ in range(rng.randrange(40)))


def _plain_hits(text):
    """Compare every match with every span claimed so far."""
    masked = gates._ARRAY_SLICE.sub(
        lambda match: " " * len(match.group(0)), gates._mask_prose(text)
    )
    hits, claimed = [], []
    for rule, pattern in gates._PLACEHOLDER_PATTERNS:
        for match in pattern.finditer(masked):
            start, end = match.span()
            if not any(left <= start and end <= right for left, right in claimed):
                claimed.append((start, end))
                hits.append((start, rule, match.group().strip()))
    return hits


@pytest.mark.parametrize("seed", range(4))
def test_hits_and_findings_are_those_of_a_plain_scan(seed):
    rng = random.Random(seed)
    for _ in range(1000):
        text = _text(rng)
        hits = _plain_hits(text)
        assert gates._placeholder_hits(text) == hits, text

        receipt = {"findings": []}
        gates._check_placeholders(text, None, [], receipt)
        expected = {}
        for offset, _rule, span in hits:
            number, line = gates._line_of(text, offset)
            expected.setdefault(
                (number, span),
                f"Unfilled template placeholder {span!r} in "
                f"{gates._excerpt(line, 200)}",
            )
        assert [
            ((item["anchor"]["index"], item["claim_ref"]), item["evidence"])
            for item in receipt["findings"]
        ] == list(expected.items()), text


def test_each_offset_maps_to_its_line():
    rng = random.Random(9)
    for _ in range(300):
        text = _text(rng)
        lines = gates._Lines(text)
        offsets = list(range(len(text) + 1))
        rng.shuffle(offsets)
        for offset in offsets:
            assert lines.at(offset) == gates._line_of(text, offset), (text, offset)


def test_one_long_line_is_excerpted_once(monkeypatch):
    calls = []
    excerpt = gates._excerpt
    monkeypatch.setattr(
        gates, "_excerpt", lambda *args: calls.append(1) or excerpt(*args)
    )
    receipt = {"findings": []}

    gates._check_placeholders(
        " ".join(f"[TODO {index}]" for index in range(500)), None, [], receipt
    )

    assert len(receipt["findings"]) == 500
    assert len(calls) == 1


def test_overlapping_patterns_claim_a_span_once(monkeypatch):
    """The rules may change, so equal and touching spans are covered as well."""
    rng = random.Random(3)
    pieces = ("a+", "b+", "ab", "a", "b", "aba", "a?b", "[ab]{2}", "ba+b", "a*c")
    for _ in range(400):
        chosen = [(piece, gates.re.compile(piece)) for piece in rng.sample(pieces, 4)]
        monkeypatch.setattr(gates, "_PLACEHOLDER_PATTERNS", tuple(chosen))
        text = "".join(rng.choice("aabbc ") for _ in range(rng.randrange(30)))
        assert gates._placeholder_hits(text) == _plain_hits(text), (text, chosen)
