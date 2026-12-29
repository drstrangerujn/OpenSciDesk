"""Style check: lab phrases with punctuation, and documents with open fences."""

from __future__ import annotations

import random
import re
import time

import pytest

from openscidesk.review import style_lint
from openscidesk.review.style_lint import lint_scientific_style


def _found(text: str, *phrases: str) -> list[str]:
    return [f["phrase"] for f in lint_scientific_style(text, custom_banned=[*phrases])]


@pytest.mark.parametrize(
    ("text", "phrase"),
    [
        ("We used DMSO, etc. The rest is below.", "etc."),
        ("We used DMSO, etc.", "etc."),
        ("Cells were fixed (data not shown).", "(data not shown)"),
        ("It clearly works!!", "works!!"),
        ("An AI-based method", "-based"),
    ],
)
def test_a_phrase_that_ends_in_punctuation_is_found(text, phrase) -> None:
    assert _found(text, phrase) == [phrase]


def test_whole_words_only_as_before() -> None:
    assert _found("the novelty of novel data", "novel") == ["novel"]
    assert _found("wetc. and sketc.", "etc.") == []


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_code_blocks_are_ignored_and_prose_after_an_open_fence_is_not(newline) -> None:
    text = newline.join(["```python", "delve into", "```", "We delve into it."])
    assert [f["line"] for f in lint_scientific_style(text)] == [4]
    text = newline.join(["```python", "We delve into it."])
    assert [f["line"] for f in lint_scientific_style(text)] == [2]


def test_masking_agrees_with_the_markdown_fence_grammar_it_replaces() -> None:
    # The previous single regular expression: right, but quadratic.
    grammar = re.compile(r"(?ms)^[ \t]*(```+|~~~+)[^\n]*\n.*?^[ \t]*\1[ \t]*$")
    pieces = ["```", "````", "~~~", "  ```", "```py", "~~~~ x", "text", "", "``` "]
    rng = random.Random(4)
    for _ in range(4000):
        text = "\n".join(rng.choice(pieces) for _ in range(rng.randrange(1, 9)))
        expected = grammar.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)
        assert style_lint._mask_fenced_code(text) == expected, repr(text)


def test_many_unclosed_fences_take_linear_time() -> None:
    text = "```python\nx = 1\n" * 8_000
    start = time.perf_counter()
    assert lint_scientific_style(text) == []
    assert time.perf_counter() - start < 3  # about 14 s with the regex
