"""openscidesk/review/gates.py - Stage 1 deterministic pre-gates (G1-G16).

Pure functions: no LLM calls, no network, no disk scan, strictly linear-time regexes.
"""
from __future__ import annotations

import bisect
from collections.abc import Mapping, Sequence
import math
import re
from statistics import NormalDist
import time
from typing import Any
from msgspec import Struct

# Unambiguous, strictly linear-time numeric and statistical claim patterns (zero ReDoS).
# Rule: never place adjacent optional whitespace quantifiers (\s* ... \s*) across emptyable groups.
NUM = r"[-+\u2212]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][-+\u2212]?\d{1,3}(?!\d))?"
N = rf"({NUM})"
SEP = r"[ \t]*(?:,|;|to|\u2013|\u2014|-|\u2212)[ \t]*"
RATIO = r"(?-i:[acs]?(?:HR|OR|RR|IRR|SHR))|hazard ratio|odds ratio|risk ratio|rate ratio"
DIFF = r"mean difference|risk difference|difference|(?-i:S?MD)|\u03b2|beta"
CI = (
    r"[ \t]*%[ \t]*(?:CI|CrI|confidence intervals?|credible intervals?)"
    r"(?:[ \t]*[:,=\uff1a\uff1d])?(?:[ \t]*[\[(])?[ \t]*"
)
_SUP_CHARS = r"\u2070\u00b9\u00b2\u00b3\u2074-\u2079"
_SUP = str.maketrans(
    "\u207b\u207a\u2212\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079",
    "-+-0123456789",
)
_OP_NORM = {"\uff1d": "=", "\uff1c": "<", "\uff1e": ">"}

P_RE = re.compile(
    rf"(?<![\w.])[pP](?:[*_]{{1,2}}(?=[ \t=<>\u2264\u2265\uff1d\uff1c\uff1e-]|值))?"
    rf"(?:[ _]?adj)?(?:(?:[ \t]*-[ \t]*|[ \t]+)values?|值)?"
    rf"(?:[ \t]+(?:was|of|is|为))?[ \t]*(<=|>=|=|<|>|\u2264|\u2265|\uff1d|\uff1c|\uff1e)[ \t]*{N}(?!\d|\.\d)"
    rf"(?:"
    rf"[ \t]*(?:[\u00d7xX*\u00b7]|\\times|\\cdot)[ \t]*10[ \t]*\^?[ \t]*\{{?[ \t]*"
    rf"([-+\u2212\u207b\u207a]?[\d{_SUP_CHARS}]{{1,3}})\}}?"
    rf"|"
    rf"(?:[ \t]*\^[ \t]*\{{?[ \t]*([-+\u2212]?\d{{1,3}})\}}?|[ \t]*([\u207b\u207a]?[{_SUP_CHARS}]{{1,3}}))"
    rf")?"
)
CI_RE = re.compile(rf"(?<![\w.])(\d{{2}}(?:\.\d+)?){CI}{N}%?{SEP}{N}(?:[ \t]*%)?")
EST_CI_RE = re.compile(
    rf"\b({RATIO}|{DIFF})\b"
    rf"(?:[ \t]*[=:,\uff1d\uff1a]|[ \t]+(?:of|was|is)\b)?[ \t]*{N}"
    rf"(?:[ \t]*[\[(,;]{{1,3}})?[ \t]*(\d{{2}}(?:\.\d+)?){CI}{N}%?{SEP}{N}(?:[ \t]*%)?",
    re.I,
)
FRAC_RE = re.compile(
    rf"(?<![\w./,])(\d{{1,3}}(?:,\d{{3}})+|\d+)"
    rf"[ \t]*(?:/|\bof\b|\bout[ \t]+of\b)[ \t]*"
    rf"(\d{{1,3}}(?:,\d{{3}})+|\d+)"
    rf"(?:[ \t]+[a-z]+){{0,2}}[ \t]*[\[(][ \t]*{N}[ \t]*%(?=[ \t]*[\]),;])"
)
PCT_FRAC_RE = re.compile(
    rf"(?<![\w.,]){N}[ \t]*%[ \t]*[\[(][ \t]*"
    rf"(\d{{1,3}}(?:,\d{{3}})+|\d+)[ \t]*(?:/|\bof\b)[ \t]*"
    rf"(\d{{1,3}}(?:,\d{{3}})+|\d+)[ \t]*[\])]"
)
_ZH_EST = r"风险比|比值比|相对危险度|均数差|均值差|灵敏度|敏感度|特异度|准确率"
EST_RE = re.compile(
    rf"(?:\b({RATIO}|{DIFF}|AUC|AUROC|R\u00b2|R2|accuracy|sensitivity|specificity|incidence|prevalence)\b"
    rf"|(?<![A-Za-z0-9_])({_ZH_EST}))"
    rf"(?:(?:[ \t]*[=:\uff1d\uff1a]|[ \t]+(?:of|was|is|为)\b)[ \t]*|[ \t]*(?=[-+\u2212]?\d*\.\d|\d+[ \t]*%)){N}[ \t]*(%?)",
    re.I,
)
_ANY = re.compile(
    r"(?<![\w.])[-+\u2212]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?:[eE][-+\u2212]?\d{1,3}(?!\d))?"
)
_RATIO_RE = re.compile(rf"\A(?:{RATIO}|风险比|比值比|相对危险度)\Z", re.I)

_UNIT = re.compile(r"[ \t]{0,4}(?:[kMGThm\u00b5\u03bcn]?(?:Pa|W|V|J|N|eV|bar)|psi|atm|Torr|mmHg)\b")
_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]+`", re.S)
_NOT_COUNT = re.compile(r"(?i)\b(?:grade|stage|phase|table|figure|fig\.?|step|visit|chapter)s?[ \t]*\Z")
_THRESHOLD = re.compile(r"(?i)\b(?:considered|deemed|defined as|set (?:at|to)|threshold|cut-?off|alpha)\b")

# Markdown table cell-level label/value matchers (strictly anchored, linear-time).
_TBL_SEP_RE = re.compile(r"\A[\s|:-]+\Z")
_TBL_P_HDR_RE = re.compile(r"\A[*_]{0,2}[pP](?:[ _-]?adj|(?:[ \t]*-[ \t]*|[ \t]+)values?|值)?[*_]{0,2}\Z")
_TBL_EST_HDR_RE = re.compile(
    rf"\A[*_]{{0,2}}(?:{RATIO}|{DIFF}|AUC|AUROC|R\u00b2|R2|accuracy|sensitivity|specificity|incidence|prevalence|{_ZH_EST})[*_]{{0,2}}\Z",
    re.I,
)
_TBL_P_CELL_RE = re.compile(
    rf"\A(<=|>=|=|<|>|\u2264|\u2265|\uff1d|\uff1c|\uff1e)?[ \t]*{N}"
    rf"(?:"
    rf"[ \t]*(?:[\u00d7xX*\u00b7]|\\times|\\cdot)[ \t]*10[ \t]*\^?[ \t]*\{{?[ \t]*"
    rf"([-+\u2212\u207b\u207a]?[\d{_SUP_CHARS}]{{1,3}})\}}?"
    rf"|"
    rf"(?:[ \t]*\^[ \t]*\{{?[ \t]*([-+\u2212]?\d{{1,3}})\}}?|[ \t]*([\u207b\u207a]?[{_SUP_CHARS}]{{1,3}}))"
    rf")?\Z"
)
_TBL_NUM_CELL_RE = re.compile(rf"\A{N}[ \t]*(%?)\Z")

STAGE1_GATES: tuple[str, ...] = (
    "G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8",
    "G9", "G10", "G11", "G12", "G13", "G14", "G15", "G16",
)


class Num(Struct, frozen=True):
    """A printed number and the half-ULP rounding interval it stands for."""

    s: str
    v: float
    half: float

    def covers(self, x: float, *, signed: bool = True) -> bool:
        if not (math.isfinite(self.v) and math.isfinite(x)):
            return False
        tol = self.half * (1 + 1e-9) + 1e-12
        if signed:
            return abs(x - self.v) <= tol
        return abs(abs(x) - abs(self.v)) <= tol

    @property
    def lo(self) -> float:
        return self.v - self.half

    @property
    def hi(self) -> float:
        return self.v + self.half


def num(s: str, exp10: str | None = None) -> Num:
    """Parse a printed number string into its value and rounding half-width."""
    cleaned = s.replace(",", "").replace("\u2212", "-").lower()
    m, _, e = cleaned.partition("e")
    try:
        k_base = int(e) if e else 0
    except ValueError:
        k_base = 0
    try:
        k_extra = int(exp10.translate(_SUP)) if exp10 else 0
    except ValueError:
        k_extra = 0
    k = k_base + k_extra
    if abs(k) > 350:
        v = 0.0 if k < 0 else (math.copysign(math.inf, float(m)) if m else math.inf)
    else:
        try:
            v = float(f"{m}e{k}")
        except ValueError:
            v = float("nan")
    dec = len(m.partition(".")[2])
    exp_half = k - dec
    if exp_half < -324:
        half = 0.0
    elif exp_half > 308:
        half = math.inf
    else:
        half = 0.5 * (10.0 ** exp_half)
    return Num(s, v, half)


def numbers(text: str, cap: int = 65_536) -> list[float]:
    """Sorted signed numbers of one output. Computed once when a run or tool ends."""
    if len(text) > 2 * cap:
        text = text[:cap] + "\n" + text[-cap:]
    out: list[float] = []
    for raw in _ANY.findall(text):
        try:
            val = float(raw.replace(",", "").replace("\u2212", "-"))
        except ValueError:
            continue
        if math.isfinite(val):
            out.append(val)
        if "," in raw:  # one formatted number or adjacent CSV fields; accept both
            for part in raw.replace("\u2212", "-").split(","):
                if not part:
                    continue
                try:
                    pv = float(part)
                except ValueError:
                    continue
                if math.isfinite(pv):
                    out.append(pv)
    out.sort()
    return out


class Claim(Struct, frozen=True):
    kind: str
    quote: str
    start: int
    nums: tuple[Num, ...]
    op: str = "="
    label: str = ""


class GateFail(Struct, frozen=True):
    gate: str
    severity: str
    quote: str
    problem: str
    fix: str = ""


class Reported(Struct, frozen=True):
    name: str
    raw: str
    value: float | None
    run_id: str
    latest: bool = True


class Stage1Result(Struct, frozen=True):
    """Combined output of all Stage 1 deterministic pre-gates (G1-G16)."""

    failures: tuple[GateFail, ...]
    settled: frozenset[str]
    unverified: tuple[str, ...]
    citation_queue: tuple[str, ...]
    claims_count: int
    gate_status: str
    elapsed_ms: float


def _parse_p_num(mantissa: str, sci_exp: str | None, caret_exp: str | None, sup_exp: str | None) -> Num | None:
    if sci_exp is not None:
        return num(mantissa, sci_exp)
    direct_exp = caret_exp if caret_exp is not None else sup_exp
    if direct_exp is not None:
        if mantissa in ("10", "+10"):
            return num("1", direct_exp)
        return None
    if "." in mantissa or "e" in mantissa.lower() or mantissa in ("0", "1"):
        return num(mantissa)
    return None


def _split_md_cells(line: str, line_offset: int) -> list[tuple[str, int, int]]:
    """Return [(cell_text, start_offset, end_offset)] for a pipe-delimited Markdown table row."""
    cells: list[tuple[str, int, int]] = []
    n = len(line)
    idx = 0
    while idx < n and line[idx] in " \t":
        idx += 1
    if idx < n and line[idx] == "|":
        idx += 1
    cur_start = idx
    while idx <= n:
        if idx == n or (line[idx] == "|" and (idx == 0 or line[idx - 1] != "\\")):
            seg = line[cur_start:idx]
            ltrim = len(seg) - len(seg.lstrip(" \t"))
            rtrim = len(seg) - len(seg.rstrip(" \t"))
            s_off = line_offset + cur_start + ltrim
            e_off = line_offset + idx - rtrim
            if idx < n or seg.strip():
                cells.append((seg.strip(), s_off, max(s_off, e_off)))
            cur_start = idx + 1
        idx += 1
    return cells


def _extract_table_claims(
    text: str,
    taken: bytearray,
    out: list[Claim],
) -> None:
    """Extract statistical claims from Markdown tables (both header-driven and 2-col key/value)."""
    lines = text.splitlines(keepends=True)
    offsets: list[int] = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)

    i = 0
    n_lines = len(lines)
    while i < n_lines:
        ln = lines[i].rstrip("\r\n")
        if "|" not in ln or i + 1 >= n_lines:
            i += 1
            continue
        sep = lines[i + 1].rstrip("\r\n").strip()
        if "-" not in sep or not _TBL_SEP_RE.match(sep):
            i += 1
            continue
        hdr_cells = _split_md_cells(ln, offsets[i])
        col_roles: dict[int, tuple[str, str]] = {}
        for ci, (cell_txt, _, _) in enumerate(hdr_cells):
            if _TBL_P_HDR_RE.match(cell_txt):
                col_roles[ci] = ("p", "p")
            elif _TBL_EST_HDR_RE.match(cell_txt):
                col_roles[ci] = ("est", cell_txt.strip("*_"))

        j = i + 2
        while j < n_lines:
            row_ln = lines[j].rstrip("\r\n")
            if "|" not in row_ln or not row_ln.strip():
                break
            row_cells = _split_md_cells(row_ln, offsets[j])
            # 1) Header-driven columns (e.g. | Group | HR | p-value |)
            for ci, (role, label) in col_roles.items():
                if ci >= len(row_cells):
                    continue
                val_txt, s_off, e_off = row_cells[ci]
                if not val_txt or taken[s_off]:
                    continue
                if role == "p":
                    pm = _TBL_P_CELL_RE.match(val_txt)
                    if pm:
                        nv = _parse_p_num(pm.group(2), pm.group(3), pm.group(4), pm.group(5))
                        if nv is not None:
                            op = _OP_NORM.get(pm.group(1) or "=", pm.group(1) or "=")
                            taken[s_off:e_off] = b"\1" * (e_off - s_off)
                            out.append(Claim("p", f"{label} {op} {val_txt}" if not pm.group(1) else f"{label} {val_txt}", s_off, (nv,), op, "p"))
                else:
                    em = _TBL_NUM_CELL_RE.match(val_txt)
                    if em:
                        taken[s_off:e_off] = b"\1" * (e_off - s_off)
                        out.append(Claim("est", f"{label} = {val_txt}", s_off, (num(em.group(1)),), "=", label + em.group(2)))
            # 2) Key-value row (e.g. | HR | 0.72 | or | p-value | 0.003 |)
            if not col_roles and len(row_cells) >= 2:
                k_txt, k_off, _ = row_cells[0]
                v_txt, v_off, v_end = row_cells[1]
                if k_txt and v_txt and not taken[k_off] and not taken[v_off]:
                    if _TBL_P_HDR_RE.match(k_txt):
                        pm = _TBL_P_CELL_RE.match(v_txt)
                        if pm:
                            nv = _parse_p_num(pm.group(2), pm.group(3), pm.group(4), pm.group(5))
                            if nv is not None:
                                op = _OP_NORM.get(pm.group(1) or "=", pm.group(1) or "=")
                                taken[k_off:v_end] = b"\1" * (v_end - k_off)
                                out.append(Claim("p", text[k_off:v_end].strip(), k_off, (nv,), op, "p"))
                    elif _TBL_EST_HDR_RE.match(k_txt):
                        em = _TBL_NUM_CELL_RE.match(v_txt)
                        if em:
                            taken[k_off:v_end] = b"\1" * (v_end - k_off)
                            out.append(Claim("est", text[k_off:v_end].strip(), k_off, (num(em.group(1)),), "=", k_txt.strip("*_") + em.group(2)))
            j += 1
        i = j


def claims(text: str) -> list[Claim]:
    """Extract statistical claims only; plain counts and code blocks are left alone."""
    text = _CODE.sub(lambda m: " " * len(m.group(0)), text)
    out: list[Claim] = []
    taken = bytearray(len(text) + 1)

    def add(kind: str, m: re.Match[str], nums_seq: tuple[Num, ...], op: str = "=", label: str = "") -> None:
        if taken[m.start()]:
            return
        taken[m.start() : m.end()] = b"\1" * (m.end() - m.start())
        out.append(Claim(kind, m.group(0).strip(), m.start(), nums_seq, op, label))

    for m in EST_CI_RE.finditer(text):
        add("est_ci", m, (num(m.group(2)), num(m.group(4)), num(m.group(5)), num(m.group(3))), label=m.group(1))
    for m in CI_RE.finditer(text):
        add("ci", m, (num(m.group(2)), num(m.group(3))))
    for m in P_RE.finditer(text):
        sci_exp, caret_exp, sup_exp = m.group(3), m.group(4), m.group(5)
        has_exp = sci_exp is not None or caret_exp is not None or sup_exp is not None
        if not has_exp and _UNIT.match(text, m.end()):
            continue
        op = _OP_NORM.get(m.group(1), m.group(1))
        lo = max(text.rfind(". ", 0, m.start()), text.rfind("\n", 0, m.start())) + 1
        hi = text.find(". ", m.end())
        if op != "=" and _THRESHOLD.search(text[lo : hi if hi >= 0 else len(text)][:400]):
            continue
        nv = _parse_p_num(m.group(2), sci_exp, caret_exp, sup_exp)
        if nv is not None:
            add("p", m, (nv,), op, "p")
    for m in FRAC_RE.finditer(text):
        if _NOT_COUNT.search(text[max(0, m.start() - 16) : m.start()]):
            continue
        add("frac", m, (num(m.group(1)), num(m.group(2)), num(m.group(3))))
    for m in PCT_FRAC_RE.finditer(text):
        add("frac", m, (num(m.group(2)), num(m.group(3)), num(m.group(1))))
    for m in EST_RE.finditer(text):
        lbl = m.group(1) or m.group(2) or ""
        add("est", m, (num(m.group(3)),), label=lbl + m.group(4))

    if "|" in text:
        _extract_table_claims(text, taken, out)

    return sorted(out, key=lambda c: c.start)


class Support:
    """Every number a claim may legitimately come from."""

    def __init__(self, reported: Sequence[Reported], arrays: Sequence[list[float]]):
        self.new = [r for r in reported if r.latest and r.value is not None and math.isfinite(r.value)]
        self.old = [r for r in reported if not r.latest and r.value is not None and math.isfinite(r.value)]
        self.latest = {r.name: r for r in self.new}
        self._cache: dict[str, tuple[list[Reported], list[Reported]]] = {}
        self.arrays = [sorted(r.value for r in self.new if r.value is not None), *arrays]

    def _in(self, lo: float, hi: float) -> bool:
        if lo > hi:
            return False
        for a in self.arrays:
            i = bisect.bisect_left(a, lo - 1e-12)
            if i < len(a) and a[i] <= hi + 1e-12:
                return True
        return False

    def has(self, n: Num, op: str = "=", pct: bool = False) -> bool:
        if not math.isfinite(n.v):
            return False
        if op == "<":
            if n.v <= 0.0:
                return self._in(-math.inf, n.v - 1e-12)
            # Strictly greater than 0 and strictly less than n.v (or 0.0 for p = 0.000).
            return self._in(0.0, n.v - 1e-12)
        if op in ("\u2264", "<="):
            return self._in(0.0 if n.v >= 0.0 else -math.inf, n.v)
        if op == ">":
            return self._in(n.v + 1e-12, math.inf)
        if op in ("\u2265", ">="):
            return self._in(n.v, math.inf)
        return self._in(n.v - n.half, n.v + n.half) or (
            pct and self._in((n.v - n.half) / 100.0, (n.v + n.half) / 100.0)
        )

    def named(self, label: str) -> tuple[list[Reported], list[Reported]]:
        # "HR" ~ hr_treatment, cox.hr
        tag = label.lower().removesuffix("%").replace(" ", "_")
        if tag not in self._cache:
            def _match(r: Reported) -> bool:
                return bool(tag) and f"_{tag}_" in f"_{r.name.replace('.', '_')}_"

            self._cache[tag] = (
                [r for r in self.new if _match(r)],
                [r for r in self.old if _match(r)],
            )
        return self._cache[tag]

    def stale(self, n: Num, label: str, pct: bool = False) -> tuple[Reported, Reported] | None:
        """Return (old, newest) if an older report has this number and the newest does not.

        A matching name is decisive; without one, the number must have no other source.
        """
        def _hit(r: Reported) -> bool:
            return r.value is not None and (n.covers(r.value) or (pct and n.covers(r.value * 100.0)))

        new, old = self.named(label)
        if any(_hit(r) for r in new):
            return None
        candidates = old if any(_hit(r) for r in old) else (() if self.has(n, "=", pct) else self.old)
        for o in candidates:
            cur = self.latest.get(o.name)
            if cur is not None and _hit(o) and not _hit(cur):
                return o, cur
        return None


def _p_range(est: Num, lo: Num, hi: Num, level: float, ratio: bool) -> tuple[float, float] | None:
    """All two-sided p values the printed estimate and CI allow, with 25% slack."""
    if not (0.0 < level < 1.0):
        return None
    if not all(math.isfinite(x.v) for x in (est, lo, hi)):
        return None
    f = math.log if ratio else float
    if ratio and min(est.lo, lo.lo) <= 0.0:
        return None
    z = NormalDist().inv_cdf(0.5 + level / 2.0)
    se_min = (f(hi.lo) - f(lo.hi)) / (2.0 * z)
    se_max = (f(hi.hi) - f(lo.lo)) / (2.0 * z)
    if se_min <= 0.0 or se_max <= 0.0:
        return None
    e = sorted((abs(f(est.lo)), abs(f(est.hi))))
    e0 = 0.0 if f(est.lo) * f(est.hi) <= 0.0 else e[0]
    nd = NormalDist()

    def tail(zz: float) -> float:
        return 2.0 * (1.0 - nd.cdf(zz))

    return tail(e[1] / se_min * 1.25), tail(e0 / se_max / 1.25)


def arithmetic(cs: Sequence[Claim], text: str) -> list[GateFail]:
    """Run arithmetic consistency gates G4, G5, G6, and G7."""
    out: list[GateFail] = []

    def bad(gate: str, sev: str, c: Claim, msg: str) -> None:
        out.append(GateFail(gate, sev, c.quote, msg))

    for i, c in enumerate(cs):
        if c.kind == "p":
            if not (0.0 <= c.nums[0].v <= 1.0):
                bad("G4", "blocker", c, "A p value must lie between 0 and 1.")
        elif c.kind == "ci":
            if c.nums[0].lo > c.nums[1].hi:
                bad("G5", "blocker", c, "The lower CI limit is above the upper limit.")
        elif c.kind == "frac":
            k, n, pct = c.nums
            if n.v == 0 or k.v > n.v:
                bad("G7", "blocker", c, "The count is larger than its denominator.")
            elif abs(100.0 * k.v / n.v - pct.v) > pct.half + 1e-9:
                bad(
                    "G7",
                    "blocker",
                    c,
                    f"{k.s}/{n.s} is {100.0 * k.v / n.v:.1f} %, not {pct.s} %.",
                )
        elif c.kind == "est_ci":
            est, lo, hi, lvl = c.nums
            if lo.lo > hi.hi:
                bad("G5", "blocker", c, "The lower CI limit is above the upper limit.")
                continue
            if est.hi < lo.lo or est.lo > hi.hi:
                bad("G5", "blocker", c, "The estimate lies outside its own confidence interval.")
                continue
            p = next(
                (q for q in cs[i + 1 : i + 2] if q.kind == "p" and q.start - c.start - len(c.quote) < 30),
                None,
            )
            if p is None or "one-sided" in text[max(0, c.start - 200) : p.start + 120].lower():
                continue
            ratio = _RATIO_RE.match(c.label) is not None
            null = 1.0 if ratio else 0.0
            rng = _p_range(est, lo, hi, lvl.v / 100.0, ratio)
            alpha = 1.0 - lvl.v / 100.0
            v = p.nums[0]
            sig = v.hi <= alpha if p.op == "=" else (v.v <= alpha if p.op in ("<", "<=", "\u2264") else False)
            non = v.lo > alpha if p.op == "=" else (v.v >= alpha if p.op in (">", ">=", "\u2265") else False)
            if rng is not None and (
                (sig and lo.hi < null < hi.lo and rng[0] > alpha)
                or (non and (lo.lo > null or hi.hi < null) and rng[1] < alpha)
            ):
                bad(
                    "G6",
                    "major_methodological",
                    c,
                    f"With {p.quote}: the interval implies p between {rng[0]:.2g} and {rng[1]:.2g}, "
                    f"on the other side of {alpha:.2g}.",
                )
    return out


def grounding(cs: Sequence[Claim], sup: Support, any_ok_run: bool) -> tuple[list[GateFail], set[str]]:
    """Run grounding gates G2, G3, and G15. Returns (failures, settled_quotes)."""
    out: list[GateFail] = []
    bound: set[str] = set()  # quotes whose number comes from a latest report with a matching name

    for c in cs:
        pct = c.kind == "frac" or c.label.endswith("%") or (c.kind in ("ci", "est_ci") and c.quote.count("%") > 1)
        nums_to_check = {"est_ci": c.nums[:3], "frac": c.nums[:2]}.get(c.kind, c.nums)
        old = next((s for x in nums_to_check if c.op == "=" and (s := sup.stale(x, c.label, pct))), None)
        if old is not None:
            # If the newest value is also stated in the answer, this is likely a subgroup/second model.
            sev = (
                "major_methodological"
                if any(old[1].value is not None and x.covers(old[1].value) for o in cs for x in o.nums)
                else "blocker"
            )
            out.append(
                GateFail(
                    "G2",
                    sev,
                    c.quote,
                    f"{old[0].name} was {old[0].raw} in an earlier run; the latest run gives {old[1].raw}.",
                )
            )
        elif all(sup.has(x, c.op, pct) for x in nums_to_check):
            if any(r.value is not None and nums_to_check[0].covers(r.value) for r in sup.named(c.label)[0]):
                bound.add(c.quote)
        elif not any_ok_run:
            out.append(
                GateFail(
                    "G15",
                    "blocker",
                    c.quote,
                    "No code ran in this chat and no source contains this number.",
                )
            )
        else:
            out.append(
                GateFail(
                    "G3",
                    "major_methodological",
                    c.quote,
                    "This number is in no run output, reported value, source or user message.",
                )
            )
    return out, bound


def run_stage1(
    text: str,
    *,
    reported: Sequence[Reported] = (),
    source_arrays: Sequence[list[float]] = (),
    any_ok_run: bool = False,
    bindings: Sequence[Any] = (),
    missing_tokens: Sequence[str] = (),
    latest_rows: Mapping[str, Mapping[str, Any]] = {},
    value_rows: Mapping[int, Mapping[str, Any]] = {},
    files: Mapping[str, Mapping[str, Any] | None] = {},
    cites: Mapping[str, Any] = {},
    now_ms: int = 0,
) -> Stage1Result:
    """Execute the full Stage 1 deterministic pre-gate pipeline (G1-G16)."""
    from openscidesk.review.lookups import lookups as run_lookups

    t0 = time.perf_counter()
    cs = claims(text)
    sup = Support(reported, source_arrays)
    arith_fails = arithmetic(cs, text)
    ground_fails, settled = grounding(cs, sup, any_ok_run)
    lookup_fails, citation_queue = run_lookups(
        text, bindings, missing_tokens, latest_rows, value_rows, files, cites, now_ms
    )
    all_fails = tuple([*arith_fails, *ground_fails, *lookup_fails])
    unverified = tuple(f.quote for f in ground_fails if f.gate in ("G3", "G15"))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    gate_status = "fail" if all_fails else "pass"
    return Stage1Result(
        failures=all_fails,
        settled=frozenset(settled),
        unverified=unverified,
        citation_queue=tuple(citation_queue),
        claims_count=len(cs),
        gate_status=gate_status,
        elapsed_ms=elapsed_ms,
    )
