"""openscidesk/control/tokens.py - {{name:.2f}} value token parsing, rendering, and verification."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re
from msgspec import Struct

from openscidesk.control.events import Binding

# Strictly linear-time regexes: never place two optional/adjacent \s* quantifiers in sequence.
TOKEN = re.compile(
    r"\{\{[ \t]*([a-z][a-z0-9_.]{0,79})(?:[ \t]*:[ \t]*(\.\d[feg%]|,?d|p))?[ \t]*\}\}"
)
_EXACT_TOKEN = re.compile(
    r"\A\{\{[ \t]*([a-z][a-z0-9_.]{0,79})(?:[ \t]*:[ \t]*(\.\d[feg%]|,?d|p))?[ \t]*\}\}\Z"
)
FENCE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]+`", re.S)
MATH = re.compile(r"\$\$.+?\$\$|(?<![\\$\w])\$(?=\S)[^$\n]+?(?<=\S)\$(?!\d)", re.S)

VALID_NAME_RE = re.compile(r"\A[a-z][a-z0-9_.]{0,79}\Z")


class TokenMatch(Struct, frozen=True):
    """One parsed {{name[:spec]}} value token found in source text."""

    start: int
    end: int
    raw: str
    name: str
    spec: str | None = None
    in_math: bool = False


def parse_token(raw: str) -> TokenMatch | None:
    """Parse and validate a single standalone value token string."""
    m = _EXACT_TOKEN.match(raw)
    if m is None:
        return None
    return TokenMatch(0, len(raw), raw, m.group(1), m.group(2), False)


def _in_spans(pos: int, spans: Sequence[tuple[int, int]]) -> bool:
    for a, b in spans:
        if a <= pos < b:
            return True
        if a > pos:
            break
    return False


def _code_and_math_spans(text: str) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    code = [m.span() for m in FENCE.finditer(text)]
    math_spans = [m.span() for m in MATH.finditer(text)]
    return code, math_spans


def extract_tokens(text: str, *, include_math: bool = True) -> list[TokenMatch]:
    """Extract all value tokens outside code fences and inline code spans."""
    code, math_spans = _code_and_math_spans(text)
    found: list[TokenMatch] = []
    for m in TOKEN.finditer(text):
        if _in_spans(m.start(), code):
            continue
        in_math = _in_spans(m.start(), math_spans)
        if in_math and not include_math:
            continue
        found.append(TokenMatch(m.start(), m.end(), m.group(0), m.group(1), m.group(2), in_math))
    return found


def shown(v: float, spec: str | None) -> str:
    """Format a finite numeric value according to the value-token format spec."""
    if not math.isfinite(v):
        raise ValueError(f"value token requires a finite number, got {v!r}")
    if spec == "p":
        if v < 0.001:
            return "p < 0.001"
        if v < 0.1:
            return f"p = {v:.3f}"
        return f"p = {v:.2f}"
    return format(round(v) if spec in ("d", ",d") else v, spec or ".3g")


def render(
    text: str,
    latest: Mapping[str, tuple[int, float]],
) -> tuple[str, list[Binding], list[str]]:
    """Replace {{name[:spec]}} tokens with the latest osd.report() values.

    latest: name -> (value_id, finite float); may also contain name.ci_low,
    name.ci_high, name.p, name.n. Non-finite entries are treated as missing so
    they surface as "[no value: <name>]" for Stage 1 gate G9.
    """
    code, math_spans = _code_and_math_spans(text)
    out: list[str] = []
    pos = 0
    size = 0
    bound: list[Binding] = []
    missing: list[str] = []

    for m in TOKEN.finditer(text):
        if _in_spans(m.start(), code):
            continue
        raw_hit = latest.get(m.group(1))
        hit = raw_hit if (raw_hit is not None and math.isfinite(raw_hit[1])) else None
        if hit is None and _in_spans(m.start(), math_spans):
            continue  # {{i}} is also valid LaTeX inside $...$ / $$...$$
        s = shown(hit[1], m.group(2)) if hit is not None else f"[no value: {m.group(1)}]"
        prefix = text[pos : m.start()]
        out.append(prefix)
        out.append(s)
        size += len(prefix)
        pos = m.end()
        if hit is not None:
            bound.append(Binding(size, size + len(s), m.group(1), hit[0], s))
        else:
            missing.append(m.group(1))  # gate G1 (or G9 if latest row had NaN/inf)
        size += len(s)

    out.append(text[pos:])
    return "".join(out), bound, missing


def verify_bindings(rendered: str, bindings: Sequence[Binding]) -> list[str]:
    """Verify every Binding offset matches its rendered text without overlap."""
    errors: list[str] = []
    prev_end = 0
    n = len(rendered)
    for idx, b in enumerate(bindings):
        if not VALID_NAME_RE.match(b.name):
            errors.append(f"binding[{idx}]: invalid token name {b.name!r}")
        if b.start < 0 or b.end > n or b.start >= b.end:
            errors.append(f"binding[{idx}]: invalid span ({b.start}, {b.end}) for length {n}")
            continue
        if b.start < prev_end:
            errors.append(f"binding[{idx}]: overlapping or unsorted span at {b.start} < {prev_end}")
        actual = rendered[b.start : b.end]
        if actual != b.shown:
            errors.append(f"binding[{idx}]: span text {actual!r} != shown {b.shown!r}")
        prev_end = b.end
    return errors
