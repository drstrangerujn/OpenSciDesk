"""PDF text is found by jumping between brackets, with the same result."""

from __future__ import annotations

import random
import re
import zlib
from typing import Any

import pytest

from openai4s.server import artifact_workbench as workbench

# ---- The scanner this replaced: one Python step per byte of the file. ----


def _old_literal(text: str, start: int) -> tuple[str, int] | None:
    """Read one balanced PDF literal string in linear time.

    PDF strings may contain escaped or nested parentheses.  Keeping this tiny
    scanner here is both more accurate and safer than asking a nested regular
    expression to backtrack over an attacker-controlled Artifact.
    """

    if start >= len(text) or text[start] != "(":
        return None
    out: list[str] = []
    depth = 1
    index = start + 1
    escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 1
            if index >= len(text):
                break
            escaped = text[index]
            if escaped == "\r":
                index += 1
                if index < len(text) and text[index] == "\n":
                    index += 1
                continue
            if escaped == "\n":
                index += 1
                continue
            if escaped in "01234567":
                end = index + 1
                while end < min(index + 3, len(text)) and text[end] in "01234567":
                    end += 1
                if len(out) < workbench._MAX_PDF_TEXT_CHARS:
                    out.append(chr(int(text[index:end], 8) & 0xFF))
                index = end
                continue
            if len(out) < workbench._MAX_PDF_TEXT_CHARS:
                out.append(escapes.get(escaped, escaped))
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return "".join(out), index + 1
        if len(out) < workbench._MAX_PDF_TEXT_CHARS:
            out.append(char)
        index += 1
    return None


def _old_extract(data: bytes) -> list[dict[str, Any]]:
    if not data.startswith(b"%PDF"):
        raise workbench.WorkbenchError(415, "not a PDF", "not_pdf")
    decoded = data.decode("latin-1", "replace")
    chunks: list[str] = []
    captured = 0

    def append(value: str) -> None:
        nonlocal captured
        if not value.strip() or captured >= workbench._MAX_PDF_TEXT_CHARS:
            return
        room = workbench._MAX_PDF_TEXT_CHARS - captured - (1 if chunks else 0)
        if room <= 0:
            return
        value = value[:room]
        chunks.append(value)
        captured += len(value) + (1 if len(chunks) > 1 else 0)

    index = 0
    while index < len(decoded) and captured < workbench._MAX_PDF_TEXT_CHARS:
        if decoded[index] == "(":
            literal = _old_literal(decoded, index)
            if literal is None:
                break
            value, end = literal
            operator = workbench._pdf_space_end(decoded, end)
            if workbench._pdf_operator_at(decoded, operator, "Tj"):
                append(value)
                index = operator + 2
            else:
                index = end
            continue
        if decoded[index] == "[":
            cursor = index + 1
            parts: list[str] = []
            parts_chars = 0
            closed = False
            while cursor < len(decoded):
                cursor = workbench._pdf_space_end(decoded, cursor)
                if cursor >= len(decoded):
                    break
                if decoded[cursor] == "]":
                    closed = True
                    break
                if decoded[cursor] == "(":
                    literal = _old_literal(decoded, cursor)
                    if literal is None:
                        break
                    value, cursor = literal
                    if parts_chars < workbench._MAX_PDF_TEXT_CHARS:
                        value = value[: workbench._MAX_PDF_TEXT_CHARS - parts_chars]
                        parts.append(value)
                        parts_chars += len(value)
                    continue
                # Numeric kerning values and other non-string array tokens do
                # not contribute text, but they are legal between strings.
                cursor += 1
            if not closed:
                break
            operator = workbench._pdf_space_end(decoded, cursor + 1)
            if workbench._pdf_operator_at(decoded, operator, "TJ"):
                append("".join(parts))
                index = operator + 2
            else:
                index = cursor + 1
            continue
        index += 1
    return [{"page": 1, "index": 0, "text": " ".join(chunks)}]


# ---- Tests ----

PIECES = [
    *(b"(", b")", b"[", b"]", b"\\", b"\\(", b"\\)", b"\\\\", b"\\n", b"\\101"),
    *(b"\\7", b"\\400", b"\\8", b"\\\r\n", b"\\\r", b"\\\n", b"\r\n", b" ", b"\x00"),
    *(b"Tj", b" Tj ", b"TJ", b" TJ\n", b"Tjx", b"-250", b"abc", b"caf\xe9", b"BT", b"ET"),
    *(b"(plain) Tj ", b"[(a) -20 (b)] TJ ", b"((nested) text) Tj ", b"(   ) Tj "),
]


def _check(data: bytes) -> None:
    assert workbench.extract_pdf_text(data) == _old_extract(data)


@pytest.mark.parametrize("seed", range(20))
def test_random_token_streams(seed, monkeypatch):
    rng = random.Random(seed)
    # Small limits put the cut-off inside runs, escapes and arrays.
    monkeypatch.setattr(
        workbench, "_MAX_PDF_TEXT_CHARS", rng.choice([1, 2, 7, 40, 20_000])
    )
    for _ in range(400):
        _check(b"%PDF" + b"".join(rng.choices(PIECES, k=rng.randrange(40))))


@pytest.mark.parametrize("seed", range(4))
def test_compressed_streams(seed):
    rng = random.Random(seed)
    drawing = b" ".join(
        b"%d %d l" % (rng.randrange(999), rng.randrange(999)) for _ in range(9_000)
    )
    text = b"BT [(Gene) -250 (expression)] TJ (p < 0.05) Tj ET"
    noise = rng.randbytes(60_000)
    _check(b"%PDF-1.5\n" + zlib.compress(drawing) + text + noise + text)


@pytest.mark.parametrize("seed", range(20))
def test_literals(seed):
    rng = random.Random(seed)
    for _ in range(400):
        data = b"".join(rng.choices(PIECES, k=rng.randrange(1, 25)))
        text = "(" + data.decode("latin-1")
        assert workbench._pdf_literal(text, 0) == _old_literal(text, 0)
    assert workbench._pdf_literal("x", 0) is None
    assert workbench._pdf_literal("", 0) is None


@pytest.mark.parametrize(
    "data",
    [
        b"%PDF",
        b"%PDF(",
        b"%PDF(\\",
        b"%PDF[",
        b"%PDF[(",
        b"%PDF[(a)",
        b"%PDF(a)Tj",
        b"%PDF[]TJ",
        b"%PDF" + b"(" * 50_000,
        b"%PDF" + b"[" * 50_000,
        b"%PDF" + b"(" * 30_000 + b"x" * 30_000 + b")" * 30_000 + b" Tj",
        b"%PDF(" + b"x" * 60_000 + b") Tj (more) Tj",
        b"%PDF" + b"(page) Tj " * 9_000,
    ],
)
def test_edges(data):
    _check(data)


def test_not_a_pdf_is_refused():
    with pytest.raises(workbench.WorkbenchError):
        workbench.extract_pdf_text(b"PK\x03\x04")


def test_work_does_not_follow_the_number_of_bytes(monkeypatch):
    stops = 0

    class Counting:
        def __init__(self, pattern: re.Pattern[str]) -> None:
            self.pattern = pattern

        def search(self, *args: Any) -> Any:
            nonlocal stops
            stops += 1
            return self.pattern.search(*args)

        def finditer(self, *args: Any) -> Any:
            nonlocal stops
            for found in self.pattern.finditer(*args):
                stops += 1
                yield found

    for name in ("_PDF_LITERAL_STOP", "_PDF_ARRAY_STOP", "_PDF_TEXT_START"):
        monkeypatch.setattr(workbench, name, Counting(getattr(workbench, name)))
    data = b"%PDF" + b"x" * 1_000_000 + b"(found) Tj " + b"y" * 1_000_000
    assert workbench.extract_pdf_text(data)[0]["text"] == "found"
    assert stops < 10
