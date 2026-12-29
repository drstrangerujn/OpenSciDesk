"""Splitting an edit over a Word paragraph's runs gives the same result, without
comparing every character with every other."""

from __future__ import annotations

import random
from difflib import SequenceMatcher

import pytest

from openscidesk.documents import docx_service
from openscidesk.documents.text_match import TextMatcher

WORDS = "the gene expression of treated cells was higher in mice lacking kinase".split()


def _text(rng, length):
    kind = rng.randrange(4)
    if kind == 0:
        return " ".join(rng.choice(WORDS) for _ in range(length // 5 + 1))
    if kind == 1:
        letters = rng.choice(["ab", "ACGT", "的一是不了", "aaaaaaaaab"])
        return "".join(rng.choice(letters) for _ in range(length))
    if kind == 2 and length > 3:
        unit = _text(rng, rng.randrange(1, 40)) or "x"
        return (unit * (length // len(unit) + 1))[:length]
    return "".join(chr(97 + rng.randrange(26)) for _ in range(length))


def _edited(rng, text):
    for _ in range(rng.randrange(7)):
        start = rng.randrange(len(text) + 1)
        end = min(len(text), start + rng.randrange(40))
        moved, rest = text[start:end], text[:start] + text[end:]
        where = rng.randrange(len(rest) + 1)
        text = rng.choice(
            [
                rest,
                text[:start] + _text(rng, rng.randrange(30)) + text[start:],
                text[:start] + _text(rng, rng.randrange(30)) + text[end:],
                rest[:where] + moved + rest[where:],
            ]
        )
    return text


def _pairs(seed, count):
    rng = random.Random(seed)
    for _ in range(count):
        old = _text(rng, rng.choice([0, 1, 4, 30, 120, 300]))
        other = rng.random() < 0.2
        yield rng, old, _text(rng, 90) if other else _edited(rng, old)


@pytest.mark.parametrize("seed", range(4))
def test_matches_are_those_of_difflib(seed):
    for rng, old, new in _pairs(seed, 250):
        stock = SequenceMatcher(None, old, new, autojunk=False)
        ours = TextMatcher(old, new)
        assert ours.get_opcodes() == stock.get_opcodes(), (old, new)
        assert ours.find_longest_match() == stock.find_longest_match()
        alo, blo = rng.randrange(len(old) + 1), rng.randrange(len(new) + 1)
        ahi, bhi = rng.randint(alo, len(old)), rng.randint(blo, len(new))
        assert ours.find_longest_match(alo, ahi, blo, bhi) == stock.find_longest_match(
            alo, ahi, blo, bhi
        ), (old, new, alo, ahi, blo, bhi)


def test_runs_keep_their_text(monkeypatch):
    results = []
    for matcher in (
        TextMatcher,
        lambda a, b: SequenceMatcher(None, a, b, autojunk=False),
    ):
        monkeypatch.setattr(docx_service, "TextMatcher", matcher)
        made = []
        for rng, old, new in _pairs(9, 200):
            cuts = sorted(rng.randrange(len(old) + 1) for _ in range(5))
            runs = [old[i:j] for i, j in zip([0, *cuts], [*cuts, len(old)])]
            made.append(docx_service._redistribute(runs, new))
            assert "".join(made[-1]) == new
        results.append(made)
    assert results[0] == results[1]


def test_an_edit_does_not_compare_every_pair_of_characters(monkeypatch):
    rng = random.Random(1)
    old = " ".join(rng.choice(WORDS) for _ in range(1500))
    words = old.split(" ")
    words[::20] = ["cohort"] * len(words[::20])
    compared = []
    stock = SequenceMatcher.find_longest_match

    def counting(self, alo=0, ahi=None, blo=0, bhi=None):
        if isinstance(self, TextMatcher):  # single characters
            compared.append((ahi - alo) * (bhi - blo))
        return stock(self, alo, ahi, blo, bhi)

    monkeypatch.setattr(SequenceMatcher, "find_longest_match", counting)
    TextMatcher(old, " ".join(words)).get_opcodes()

    assert compared and sum(compared) < len(old) ** 2 / 1000
