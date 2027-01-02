"""openscidesk/review/reviewer.py - Stage 2 fast scientific reviewer, validator, badges, and calibration.

One cheap-model call, followed by a programmatic anti-hallucination validator that can
only drop or downgrade findings (never add or upgrade). Zero LLM calls in unit tests.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
import hashlib
import math
from pathlib import Path
import re
import time
from typing import Any, Literal
import msgspec
from msgspec import Struct

from openscidesk.review.gates import _ANY, num
from openscidesk.review.packet import Anchor, Packet

Severity = Literal["blocker", "major_methodological", "advisory"]
Rule = Literal[
    "number_mismatch",
    "wrong_label",
    "conclusion_contradicts_result",
    "code_error",
    "source_mismatch",
    "figure_mismatch",
    "wrong_test_for_design",
    "leakage_or_circularity",
    "multiplicity_ignored",
    "silent_data_loss",
    "absence_as_evidence",
    "causal_overclaim",
    "unseeded_result",
]
BadgeCode = Literal["checks_passed", "needs_attention", "not_checked"]

ALL_RULES: tuple[Rule, ...] = (
    "number_mismatch",
    "wrong_label",
    "conclusion_contradicts_result",
    "code_error",
    "source_mismatch",
    "figure_mismatch",
    "wrong_test_for_design",
    "leakage_or_circularity",
    "multiplicity_ignored",
    "silent_data_loss",
    "absence_as_evidence",
    "causal_overclaim",
    "unseeded_result",
)

RANK: dict[str, int] = {"blocker": 0, "major_methodological": 1, "advisory": 2}
CAP: dict[str, Severity] = dict.fromkeys(
    (
        "wrong_test_for_design",
        "leakage_or_circularity",
        "multiplicity_ignored",
        "silent_data_loss",
        "absence_as_evidence",
        "causal_overclaim",
    ),
    "major_methodological",
) | {"unseeded_result": "advisory"}

BADGE_LABELS: dict[BadgeCode, str] = {
    "checks_passed": "Checks passed",
    "needs_attention": "Needs attention",
    "not_checked": "Not checked",
}

PROMPT_PATH = Path(__file__).with_name("prompt.txt")
_PROMPT_CACHE: tuple[tuple[Path, int, int], str] | None = None


def load_prompt() -> str:
    """Load the production Stage 2 reviewer system prompt (cached by mtime/size)."""
    global _PROMPT_CACHE
    st = PROMPT_PATH.stat()
    key = (PROMPT_PATH, st.st_mtime_ns, st.st_size)
    if _PROMPT_CACHE is not None and _PROMPT_CACHE[0] == key:
        return _PROMPT_CACHE[1]
    text = PROMPT_PATH.read_text(encoding="utf-8")
    _PROMPT_CACHE = (key, text)
    return text


class Ref(Struct, forbid_unknown_fields=True):
    anchor: str
    quote: str


class RawFinding(Struct, forbid_unknown_fields=True):
    """Field order forces the model to quote exact evidence before judging."""

    claim: Ref
    evidence: list[Ref]
    problem: str
    rule: Rule
    severity: Severity
    fix: str


class ReviewOut(Struct, forbid_unknown_fields=True):
    findings: list[RawFinding]


class Finding(Struct, frozen=True):
    rule: str
    severity: str
    anchor: Anchor
    quote: str
    evidence: list[dict[str, Any]]
    problem: str
    fix: str
    fingerprint: str


class ReviewTrigger(Struct, frozen=True):
    """Turn-end change summary evaluated by should_review()."""

    user_clicked: bool = False
    model_review_on: bool = False
    subject_changed: bool = False
    stat_claims: int = 0
    new_reported: int = 0
    manuscript_changed: bool = False
    analysis_code_changed: bool = False
    new_figures_or_tables: int = 0


class ModelReviewResult(Struct, frozen=True):
    llm_status: Literal["done", "timeout", "error", "off"]
    findings: tuple[Finding, ...] = ()
    dropped: tuple[str, ...] = ()
    latency_ms: int = 0


def strict_schema(tp: Any) -> dict[str, Any]:
    """Convert a msgspec schema into the strict-mode subset (no $ref/title/default/bounds)."""
    root = msgspec.json.schema(tp)
    defs = root.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return walk(defs[node["$ref"].rsplit("/", 1)[1]])
        out: dict[str, Any] = {
            k: ({p: walk(q) for p, q in v.items()} if k == "properties" else walk(v))
            for k, v in node.items()
            if k in ("type", "properties", "required", "items", "enum", "anyOf", "additionalProperties")
        }
        return out | {"type": "string"} if "enum" in out else out

    return walk(root)


REVIEW_OUT_SCHEMA: dict[str, Any] = strict_schema(ReviewOut)
REVIEW_OUT_SCHEMA_BYTES: bytes = msgspec.json.encode(REVIEW_OUT_SCHEMA)

_CH = str.maketrans(
    {
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
        "\u00a0": " ",
        "\u202f": " ",
        "\u2009": " ",
    }
)
_UNIT = re.compile(
    r"\d[ ]?(%|(?:[kmunpf]|\u00b5|\u03bc)?(?:g|mol|M|L|l|m|s|Pa)(?:/[a-zA-Z]{1,3})?|mmHg|days?|weeks?|months?|years?|h|min)(?![A-Za-z])"
)
_DOWN_RE = re.compile(r"(?i)\b(?:decreas|declin|reduc|fell|fall|drop|lower|loss|lost|less)")
_CI_LEVEL_RE = re.compile(r"(?i)\bCr?I\b|confidence|credible")


def norm(s: str) -> str:
    return " ".join(re.sub(r"\*\*|__|`", "", s.translate(_CH)).split())


def _nums(s: str) -> list[Any]:
    return [num(x) for x in _ANY.findall(norm(s))]


def _units(s: str) -> set[str]:
    out: set[str] = set()
    for u in _UNIT.findall(s):
        u = u.replace("\u00b5", "u").replace("\u03bc", "u")
        if u in ("days", "weeks", "months", "years"):
            u = u[:-1]
        out.add(u)
    return out


def decode_review(raw: bytes) -> tuple[ReviewOut, int]:
    """Decode one finding at a time (including fenced JSON) so one bad finding never discards good ones."""
    s = raw.decode("utf-8", "replace")
    obj = msgspec.json.decode(s[s.index("{") : s.rindex("}") + 1])
    if not isinstance(obj, dict) or not isinstance(obj.get("findings"), list):
        raise ValueError("no findings list")
    items = obj["findings"][:8]
    good: list[RawFinding] = []
    for f in items:
        if not isinstance(f, dict):
            continue
        try:
            cleaned = {k: f[k] for k in RawFinding.__struct_fields__ if k in f}
            if isinstance(cleaned.get("claim"), dict):
                cleaned["claim"] = {k: cleaned["claim"][k] for k in Ref.__struct_fields__ if k in cleaned["claim"]}
            if isinstance(cleaned.get("evidence"), list):
                cleaned["evidence"] = [
                    {k: e[k] for k in Ref.__struct_fields__ if k in e} if isinstance(e, dict) else e
                    for e in cleaned["evidence"]
                ]
            good.append(msgspec.convert(cleaned, RawFinding))
        except (msgspec.ValidationError, KeyError, TypeError):
            continue
    return ReviewOut(good), len(items) - len(good)


# DO NOT REPORT nitpick filters (strictly linear-time).
_IDEA = re.compile(
    r"\b(consider (?:also|adding|using|including)|(?:may|might|could) (?:also )?want|"
    r"it would be (?:nice|better|helpful))\b",
    re.I,
)
_LOOK = re.compile(
    r"\b(clarity|readability|typo|grammar|wording|phrasing|formatting|style)\b",
    re.I,
)


def fingerprint(rule: str, a: Anchor, quote: str) -> str:
    """Stable dismissal fingerprint omitting volatile item_id/run_id."""
    return hashlib.sha256(f"{rule}|{a.kind}|{a.key}|{norm(quote).casefold()}".encode()).hexdigest()[:16]


def _why_drop(f: RawFinding, pk: Packet) -> str | None:
    def bad(ref: Ref, least: int) -> str | None:
        a = pk.anchors.get(ref.anchor)
        if a is None:
            return "unknown_anchor"
        q = norm(ref.quote)
        if not (least <= len(q) <= 400):
            return "quote_length"
        if q not in norm(a.text):
            return "quote_not_found"
        return None

    ev = f.evidence[:3]
    claim = norm(f.claim.quote)
    min_claim = 4 if re.search(r"\d", claim) else 8
    if (why := bad(f.claim, min_claim)) is not None:
        return why
    if not ev:
        return "no_evidence"
    if (why := next((w for e in ev if (w := bad(e, 4)) is not None), None)) is not None:
        return why
    if all(e.anchor == f.claim.anchor and norm(e.quote) == claim for e in ev):
        return "circular"
    if pk.subject not in (f.claim.anchor, *(e.anchor for e in ev)):
        return "not_about_subject"
    if _IDEA.search(f.problem) or (f.severity == "advisory" and _LOOK.search(f.problem)):
        return "nitpick"
    if f.rule == "number_mismatch":
        # The numbers (with units & sign) must disagree, and must not contradict a settled Stage 1 gate.
        c_nums = _nums(claim)
        e_nums = [n for r in ev for n in _nums(r.quote)]
        if not c_nums or not e_nums:
            return "no_number"
        c_unit = _units(claim)
        e_unit = _units(" ".join(norm(r.quote) for r in ev))
        down = _DOWN_RE.search(claim)
        pct = "%" in claim
        signed_match = down is None

        def _same(x: Any, y: Any) -> bool:
            matches_val = x.covers(y.v, signed=signed_match) or (
                pct and x.covers(y.v * 100.0, signed=signed_match)
            )
            return matches_val and (down is not None or (x.v < 0) == (y.v < 0))

        level = {90.0, 95.0, 99.0} if _CI_LEVEL_RE.search(claim) else set()
        if not (c_unit and e_unit and c_unit.isdisjoint(e_unit)) and all(
            x.v in level or any(_same(x, y) for y in e_nums) for x in c_nums
        ):
            return "numbers_agree"
        def hit(quotes: Sequence[str]) -> bool:
            return any(norm(b) in claim or claim in norm(b) for b in quotes)

        if hit(pk.settled):
            return "contradicts_gate"
        if hit(pk.failed):
            return "duplicate"
    return None


def validate(
    out: ReviewOut,
    pk: Packet,
    known: frozenset[str] = frozenset(),
) -> tuple[list[Finding], list[str]]:
    """Programmatic anti-hallucination validator.

    known: fingerprints of findings the user previously dismissed.
    Returns (kept_findings, drop_reasons). Can only remove or downgrade, never add or upgrade.
    """
    keep: list[Finding] = []
    drop: list[str] = []
    for f in out.findings:
        if (why := _why_drop(f, pk)) is not None:
            drop.append(f"{f.rule}:{why}")
            continue
        a = pk.anchors[f.claim.anchor]
        fp = fingerprint(f.rule, a, f.claim.quote)
        if fp in known or any(k.fingerprint == fp for k in keep):
            drop.append(f"{f.rule}:duplicate")
            continue
        sev = max(f.severity, CAP.get(f.rule, "blocker"), key=RANK.__getitem__)  # downgrade only
        ev = [
            {"kind": (x := pk.anchors[e.anchor]).kind, "id": x.id, "quote": e.quote}
            for e in f.evidence[:3]
        ]
        keep.append(Finding(f.rule, sev, a, f.claim.quote, ev, f.problem[:240], f.fix[:200], fp))

    hard = [k for k in sorted(keep, key=lambda k: RANK[k.severity]) if k.severity != "advisory"][:5]
    advisories = [k for k in keep if k.severity == "advisory"][: min(2, 5 - len(hard))]
    final = hard + advisories
    return final, drop + ["cap"] * (len(keep) - len(final))


def should_review(d: Any) -> bool:
    """Evaluate once at turn end whether Stage 2 model review should run."""
    return bool(
        d.user_clicked
        or (
            d.model_review_on
            and d.subject_changed
            and (
                d.stat_claims > 0
                or d.new_reported > 0
                or d.manuscript_changed
                or d.analysis_code_changed
                or d.new_figures_or_tables > 0
            )
        )
    )


def badge(
    rev: Mapping[str, Any] | None,
    subject_now: str,
    open_sev: Sequence[str],
    dismissed: int = 0,
) -> tuple[BadgeCode, str]:
    """Single source of truth for UI review badges.

    Returns (badge_code, explanation_text). Never claims a result is proven.
    """
    if rev is None:
        return "not_checked", "No check has run."
    if rev["subject_sha256"] != subject_now:
        return "not_checked", "Changed since the last check."
    if any(s != "advisory" for s in open_sev):
        return "needs_attention", "See the open findings."
    note = f" Dismissed by you: {dismissed}." if dismissed else ""
    if rev["llm_status"] == "done":
        return (
            "checks_passed",
            f"Number, citation and method checks found no open problem.{note} This does not prove the conclusion.",
        )
    status_msgs = {
        "off": "Number checks passed. Model review is off.",
        "running": "Model review is running.",
        "timeout": "Number checks passed. Model review timed out.",
        "error": "Number checks passed. Model review failed.",
    }
    return "not_checked", status_msgs[rev["llm_status"]] + note


def next_fix(history: Sequence[Sequence[Finding]]) -> bool:
    """Anti-loop convergence guard for auto-fix turns.

    history[i] = open blocker/major findings after attempt i (0 = initial review).
    Returns True iff one more visible fix turn is allowed (strictly at most 2 fix turns).
    """
    if not history or len(history) > 2 or not history[-1]:
        return False  # never more than 2 fix turns
    if len(history) == 1:
        return True
    before = {(f.rule, norm(f.quote)) for f in history[-2]}
    now = {(f.rule, norm(f.quote)) for f in history[-1]}
    return len(now) < len(before) and not (now & before)


ReviewerInvoke = Callable[[str, str, bytes, float], Awaitable[bytes]]


async def run_model_review(
    packet_text: str,
    packet: Packet,
    invoke: ReviewerInvoke,
    *,
    user_clicked: bool = False,
    known_dismissed: frozenset[str] = frozenset(),
    system_prompt: str | None = None,
) -> ModelReviewResult:
    """Run one Stage 2 reviewer call (no retries) and validate its output against the packet."""
    prompt = system_prompt if system_prompt is not None else load_prompt()
    timeout_s = 20.0 if user_clicked else 5.0
    t0 = time.perf_counter()
    try:
        raw_bytes = await asyncio.wait_for(
            invoke(prompt, packet_text, REVIEW_OUT_SCHEMA_BYTES, timeout_s),
            timeout=timeout_s,
        )
    except (TimeoutError, asyncio.TimeoutError):
        return ModelReviewResult("timeout", (), (), int((time.perf_counter() - t0) * 1000))
    except Exception:
        return ModelReviewResult("error", (), (), int((time.perf_counter() - t0) * 1000))

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    try:
        decoded, bad_count = decode_review(raw_bytes)
    except Exception:
        return ModelReviewResult("error", (), (), elapsed_ms)

    kept, dropped = validate(decoded, packet, known=known_dismissed)
    dropped.extend(["invalid_finding"] * bad_count)
    if bad_count and not kept:
        return ModelReviewResult("error", (), tuple(dropped), elapsed_ms)
    return ModelReviewResult("done", tuple(kept), tuple(dropped), elapsed_ms)


# --- Section 3.6 Calibration Switch-On Harness ---


class CalibrationCase(Struct, frozen=True):
    """One benchmark case for the O16 §3.6 switch-on test."""

    case_id: str
    packet: Packet
    packet_text: str
    expected_rule: Rule | None = None  # None = clean packet; Rule = planted error
    expected_quote_substring: str | None = None


class CalibrationThresholds(Struct, frozen=True):
    """Default O16 §3.6 switch-on acceptance limits."""

    min_total_cases: int = 60
    min_planted_cases: int = 30
    min_clean_cases: int = 30
    min_per_rule: int = 2
    min_planted_found: int = 24
    max_clean_false_positives: int = 2
    max_latency_ms: float = 5000.0
    min_under_latency_fraction: float = 0.95


class CalibrationCaseResult(Struct, frozen=True):
    case_id: str
    expected_rule: str | None
    detected: bool
    false_positive: bool
    llm_status: str
    latency_ms: float
    kept_rules: tuple[str, ...]
    dropped: tuple[str, ...]


class CalibrationReport(Struct, frozen=True):
    passed: bool
    reasons: tuple[str, ...]
    total_cases: int
    planted_cases: int
    clean_cases: int
    planted_found: int
    clean_false_positives: int
    under_5s_fraction: float
    p95_latency_ms: float
    rule_coverage: dict[str, int]
    results: tuple[CalibrationCaseResult, ...]
    clean_timeouts: int = 0
    clean_errors: int = 0


CalibrationInvoke = Callable[[CalibrationCase, str, bytes, float], Awaitable[tuple[bytes, float]]]


async def run_calibration(
    cases: Sequence[CalibrationCase],
    invoke: CalibrationInvoke,
    *,
    thresholds: CalibrationThresholds = CalibrationThresholds(),
    system_prompt: str | None = None,
) -> CalibrationReport:
    """Execute the O16 §3.6 switch-on benchmark against a reviewer model/prompt.

    `invoke(case, system_prompt, schema_bytes, timeout_s)` returns `(raw_json_bytes, latency_ms)`.
    All model responses pass through `decode_review()` and `validate()` before scoring.
    Timeouts and errors on clean cases are tracked separately from clean passes.
    """
    prompt = system_prompt if system_prompt is not None else load_prompt()
    timeout_s = thresholds.max_latency_ms / 1000.0

    rule_coverage: dict[str, int] = {r: 0 for r in ALL_RULES}
    planted_cases = 0
    clean_cases = 0
    for c in cases:
        if c.expected_rule is None:
            clean_cases += 1
        else:
            planted_cases += 1
            rule_coverage[c.expected_rule] = rule_coverage.get(c.expected_rule, 0) + 1

    results: list[CalibrationCaseResult] = []
    latencies: list[float] = []
    planted_found = 0
    clean_false_positives = 0
    clean_timeouts = 0
    clean_errors = 0

    for c in cases:
        llm_status = "done"
        kept: list[Finding] = []
        dropped: list[str] = []
        try:
            raw_bytes, lat_ms = await invoke(c, prompt, REVIEW_OUT_SCHEMA_BYTES, timeout_s)
            latencies.append(float(lat_ms))
            try:
                out, bad_count = decode_review(raw_bytes)
                kept, dropped = validate(out, c.packet)
                dropped.extend(["invalid_finding"] * bad_count)
                if bad_count and not kept:
                    llm_status = "error"
            except Exception:
                llm_status = "error"
        except (TimeoutError, asyncio.TimeoutError):
            lat_ms = thresholds.max_latency_ms
            latencies.append(lat_ms)
            llm_status = "timeout"
        except Exception:
            lat_ms = thresholds.max_latency_ms
            latencies.append(lat_ms)
            llm_status = "error"

        detected = False
        false_positive = False
        if c.expected_rule is not None:
            if llm_status == "done":
                for f in kept:
                    if f.rule != c.expected_rule:
                        continue
                    if c.expected_quote_substring is None or norm(c.expected_quote_substring) in norm(f.quote):
                        detected = True
                        break
                if detected:
                    planted_found += 1
        else:
            if llm_status == "timeout":
                clean_timeouts += 1
            elif llm_status != "done":
                clean_errors += 1
            elif any(f.severity in ("blocker", "major_methodological") for f in kept):
                false_positive = True
                clean_false_positives += 1

        results.append(
            CalibrationCaseResult(
                case_id=c.case_id,
                expected_rule=c.expected_rule,
                detected=detected,
                false_positive=false_positive,
                llm_status=llm_status,
                latency_ms=float(lat_ms),
                kept_rules=tuple(f.rule for f in kept),
                dropped=tuple(dropped),
            )
        )

    total = len(cases)
    sorted_lat = sorted(latencies)
    if sorted_lat:
        p95_idx = min(len(sorted_lat) - 1, max(0, math.ceil(0.95 * len(sorted_lat)) - 1))
        p95_latency_ms = sorted_lat[p95_idx]
        under_5s_fraction = sum(1 for x in sorted_lat if x < thresholds.max_latency_ms) / total
    else:
        p95_latency_ms = 0.0
        under_5s_fraction = 0.0

    clean_completed = clean_cases - clean_timeouts - clean_errors
    reasons: list[str] = []
    if total < thresholds.min_total_cases:
        reasons.append(f"total_cases {total} < {thresholds.min_total_cases}")
    if planted_cases < thresholds.min_planted_cases:
        reasons.append(f"planted_cases {planted_cases} < {thresholds.min_planted_cases}")
    if clean_cases < thresholds.min_clean_cases:
        reasons.append(f"clean_cases {clean_cases} < {thresholds.min_clean_cases}")
    elif clean_completed < thresholds.min_clean_cases:
        reasons.append(
            f"clean_completed {clean_completed} < {thresholds.min_clean_cases} "
            f"(timeouts={clean_timeouts}, errors={clean_errors})"
        )
    missing_rules = [r for r in ALL_RULES if rule_coverage.get(r, 0) < thresholds.min_per_rule]
    if missing_rules:
        reasons.append(f"rule_coverage below {thresholds.min_per_rule} for: {', '.join(missing_rules)}")
    if planted_found < thresholds.min_planted_found:
        reasons.append(f"planted_found {planted_found} < {thresholds.min_planted_found}")
    if clean_false_positives > thresholds.max_clean_false_positives:
        reasons.append(f"clean_false_positives {clean_false_positives} > {thresholds.max_clean_false_positives}")
    if under_5s_fraction < thresholds.min_under_latency_fraction:
        reasons.append(
            f"under_{int(thresholds.max_latency_ms)}ms_fraction {under_5s_fraction:.3f} "
            f"< {thresholds.min_under_latency_fraction:.2f}"
        )

    return CalibrationReport(
        passed=not reasons,
        reasons=tuple(reasons),
        total_cases=total,
        planted_cases=planted_cases,
        clean_cases=clean_cases,
        planted_found=planted_found,
        clean_false_positives=clean_false_positives,
        under_5s_fraction=under_5s_fraction,
        p95_latency_ms=p95_latency_ms,
        rule_coverage=rule_coverage,
        results=tuple(results),
        clean_timeouts=clean_timeouts,
        clean_errors=clean_errors,
    )
