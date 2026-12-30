"""Deterministic Python/R reproducibility and scientific-rigor script auditor.

The module is deliberately dependency-free and uses only the Python standard
library.  Python scripts are inspected with :mod:`ast` (with a safe fallback
for syntax errors), while R scripts are scanned line-by-line in linear time
without backtracking-prone regular expressions.  Every finding carries
bilingual Chinese/English explanations and remediation guidance so the result
can be rendered directly in the OpenSciDesk review UI.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from bisect import bisect_right
from typing import Any

__all__ = [
    "audit_python_script",
    "audit_r_script",
    "audit_script",
]

_SEVERITY_DEDUCTION = {"high": 25, "medium": 15, "low": 5}

_MESSAGES: dict[str, tuple[str, str, str, str]] = {
    "syntax_error": (
        "Python 语法解析失败，无法完成脚本审计。",
        "Python syntax parsing failed; the script could not be audited.",
        "修复语法错误后重新运行审计。",
        "Fix the syntax error and rerun the audit.",
    ),
    "missing_random_seed": (
        "检测到随机性调用，但脚本未设置全局随机种子或该调用未固定 random_state，结果可能不可复现。",
        "Stochastic call detected without an earlier global random seed or a fixed random_state on the call; results may be irreproducible.",
        "在脚本开头设置随机种子（如 random.seed / np.random.seed / torch.manual_seed / set.seed），或为调用传入固定的 random_state/seed。",
        "Set a global random seed near the top of the script (e.g. random.seed / np.random.seed / torch.manual_seed / set.seed) or pass a fixed random_state/seed to the call.",
    ),
    "hardcoded_absolute_path": (
        "检测到硬编码的用户目录绝对路径，换机或换用户后将无法运行。",
        "Hardcoded user-directory absolute path detected; the script will break under another machine or user account.",
        "改用相对路径、命令行参数或环境变量（如 PROJECT_ROOT），不要写死本机目录。",
        "Use relative paths, command-line arguments, or environment variables (e.g. PROJECT_ROOT) instead of a machine-specific directory.",
    ),
    "pdf_svg_font_embedding": (
        "保存 PDF/SVG 图件时未设置可编辑字体嵌入选项，可能导致期刊投稿字体嵌入不合规。",
        "Saving a PDF/SVG figure without the required editable-font embedding option may violate journal submission requirements.",
        "保存前设置 rcParams['pdf.fonttype'] = 42 与 rcParams['svg.fonttype'] = 'none'。",
        "Set rcParams['pdf.fonttype'] = 42 and rcParams['svg.fonttype'] = 'none' before saving figures.",
    ),
    "pdf_font_dingbats": (
        "PDF 设备未禁用 Dingbats 字体，可能造成字体嵌入或期刊投稿检查问题。",
        "The PDF device does not disable the Dingbats font, which can cause font-embedding or journal submission problems.",
        "在 pdf() 调用中加入 useDingbats = FALSE。",
        "Add useDingbats = FALSE to the pdf() call.",
    ),
    "silent_row_drop": (
        "检测到删行操作，但附近没有记录样本量变化，可能悄然丢失数据。",
        "Row-dropping call detected without nearby sample-count logging, which can silently discard observations.",
        "在删行前后打印或记录样本量（len/shape/nrow/dim），或添加 '# audit:' / '# dropped' 注释说明删除行数。",
        "Log or record the sample count before and after dropping rows (len/shape/nrow/dim) or add an '# audit:' / '# dropped' comment documenting how many rows were removed.",
    ),
    "bare_pvalue_threshold": (
        "仅报告 p 值阈值而缺少效应量或置信区间，统计结论不完整。",
        "Reports a bare p-value threshold without an effect size or confidence interval, leaving the statistical claim incomplete.",
        "同时报告效应量与置信区间（如 HR/OR/RR、beta、Cohen's d、95% CI）。",
        "Report an effect size and confidence interval alongside the p value (e.g. HR/OR/RR, beta, Cohen's d, 95% CI).",
    ),
    "cross_sectional_causal_claim": (
        "横截面设计中出现了因果性表述，超出研究设计可支持的推断范围。",
        "Causal wording appears alongside a cross-sectional design, exceeding what the study design can support.",
        "将表述改为关联性语言（如 associated with / related to），避免因果推断。",
        "Rephrase as an association (e.g. associated with / related to) instead of a causal claim.",
    ),
}

_P_VALUE_RE = re.compile(
    r"\bp\s*(?:<=|<|==|=)\s*0?\.(?:05|0*1|0+)\b", re.IGNORECASE
)
_EFFECT_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:ci|confidence|effect|hr|(?-i:OR)|odds|rr|beta|cohen|hedges|smd|fold|rho|r2|auc)(?![A-Za-z])"
    r"|置信区间|效应量"
)
_PY_REPORT_RE = re.compile(
    r"\b(?:print|log|logging|logger|warn|warning|display|show)\b"
)
_R_REPORT_RE = re.compile(
    r"\b(?:print|cat|message|sprintf|warning|stop|display|log|logger)\s*\("
)

_CROSS_SECTIONAL_MARKERS = ("cross-sectional", "横截面")
_CAUSAL_MARKERS = (
    "proves causality",
    "proved causality",
    "causal driver",
    "因果驱动",
    "证明因果",
    "证明了因果",
)
_CAUSAL_NEGATION_RE = re.compile(
    r"(?:\b(?:not|never|no|without|neither|nor|cannot|can't|doesn't|does\s+not|"
    r"did\s+not|didn't|unlikely\s+to|fail(?:s|ed)?\s+to|lack(?:s|ed)?|non-)\b"
    r"|并非|不是|不构成|不能|无法|没有|未|非)",
    re.IGNORECASE,
)
_CLAUSE_BREAK_RE = re.compile(r"[.!?;:\n,，。；：！？]")
_MIN_OK_SCORE = 60

_WIN_USER_PATH_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]Users[\\/]", re.IGNORECASE)
_POSIX_USER_PATH_RE = re.compile(r"(?<![\w.])/(?:Users|home|root)/")
_USER_PATH_RES = (_WIN_USER_PATH_RE, _POSIX_USER_PATH_RE)

# set.seed(NULL) re-randomises the generator instead of fixing it.
_R_SET_SEED_RE = re.compile(r"\bset\.seed\s*\((?!\s*(?:NULL\s*)?\))")
# Seurat's RunUMAP (seed.use = 42) and FindClusters (random.seed = 0) are seeded by default.
_R_STOCHASTIC_RE = re.compile(
    r"\b(?:sample|rnorm|runif|rbinom|kmeans)\s*\("
)
_R_SETWD_RE = re.compile(r"\bsetwd\s*\(")
_R_DROP_RE = re.compile(r"\b(?:na\.omit|drop_na)\s*\(")
_R_LOG_RE = re.compile(r"\b(?:nrow|dim|message|cat|print|sprintf)\s*\(")
_R_PDF_RE = re.compile(r"\bpdf\s*\(")
_R_DINGBATS_RE = re.compile(
    r"useDingbats\s*=\s*(?:FALSE|F)\b", re.IGNORECASE
)

_DROP_LOG_RE = re.compile(
    r"len\(|\.shape|print\(|logging\.|logger\.|\bwarn(?:ing)?\("
    r"|(?<![a-z])counts?(?![a-z])|# audit:|# dropped"
)


def _excerpt(text: str, limit: int = 240) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _make_finding(
    code: str, severity: str, line: int, excerpt: str
) -> dict[str, Any]:
    message_zh, message_en, fix_zh, fix_en = _MESSAGES[code]
    return {
        "code": code,
        "severity": severity,
        "line": int(line),
        "excerpt": _excerpt(excerpt),
        "message_zh": message_zh,
        "message_en": message_en,
        "fix_zh": fix_zh,
        "fix_en": fix_en,
    }


def _summaries_zh(
    count: int, high: int, medium: int, low: int, score: int, syntax: bool
) -> str:
    if syntax:
        return "脚本存在语法错误，无法完成审计（评分 0）。"
    if count == 0:
        return "未发现可重复性或科学严谨性风险。"
    return (
        f"发现 {count} 项风险（高 {high}、中 {medium}、低 {low}），"
        f"评分 {score}。"
    )


def _summaries_en(
    count: int, high: int, medium: int, low: int, score: int, syntax: bool
) -> str:
    if syntax:
        return "Script has a syntax error and could not be audited (score 0)."
    if count == 0:
        return "No reproducibility or scientific-rigor risks found."
    return (
        f"Found {count} risk(s) (high {high}, medium {medium}, low {low}); "
        f"score {score}."
    )


def _build_result(
    language: str,
    filename: str,
    findings: list[dict[str, Any]],
    *,
    force_score: int | None = None,
    force_ok: bool | None = None,
) -> dict[str, Any]:
    ordered = sorted(
        findings, key=lambda f: (f["line"], f["code"], f["excerpt"])
    )
    count = len(ordered)
    high = sum(1 for f in ordered if f["severity"] == "high")
    medium = sum(1 for f in ordered if f["severity"] == "medium")
    low = sum(1 for f in ordered if f["severity"] == "low")
    if force_score is not None:
        score = force_score
    else:
        deduction = sum(
            _SEVERITY_DEDUCTION[f["severity"]] for f in ordered
        )
        score = max(0, min(100, 100 - deduction))
    has_syntax = any(f["code"] == "syntax_error" for f in ordered)
    if force_ok is not None:
        ok = force_ok
    else:
        ok = high == 0 and not has_syntax and score >= _MIN_OK_SCORE
    return {
        "ok": ok,
        "language": language,
        "filename": filename,
        "score": score,
        "summary_zh": _summaries_zh(
            count, high, medium, low, score, has_syntax
        ),
        "summary_en": _summaries_en(
            count, high, medium, low, score, has_syntax
        ),
        "findings": ordered,
    }


def _dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        return ".".join(reversed(parts))
    return None


def _call_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return _dotted_name(call.func)
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """What each imported name stands for: ``{"npr": "numpy.random"}``."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.asname:
                    aliases[item.asname] = item.name
                else:
                    top = item.name.split(".", 1)[0]
                    aliases[top] = top
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for item in node.names:
                aliases[item.asname or item.name] = f"{node.module}.{item.name}"
    return aliases


def _resolved_name(call: ast.Call, aliases: dict[str, str]) -> str | None:
    """``_call_name`` with the imported name spelled out."""
    name = _call_name(call)
    if not name:
        return None
    first, dot, rest = name.partition(".")
    return aliases.get(first, first) + dot + rest


def _function_scopes(tree: ast.AST) -> dict[int, int]:
    """Map ``id(call)`` to the ``id`` of its innermost function, or of ``tree``."""
    scopes: dict[int, int] = {}
    pending: list[tuple[ast.AST, int]] = [(tree, id(tree))]
    while pending:
        node, scope = pending.pop()
        if isinstance(node, ast.Call):
            scopes[id(node)] = scope
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            scope = id(node)
        pending.extend((child, scope) for child in ast.iter_child_nodes(node))
    return scopes


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _keyword(call: ast.Call, name: str) -> ast.AST | None:
    for keyword in call.keywords:
        if keyword.arg == name:
            return keyword.value
    return None


def _has_seed_value(call: ast.Call) -> bool:
    """True when the call receives a seed; ``f()`` and ``f(None)`` draw from the OS."""
    values = call.args[:1] or [
        keyword.value for keyword in call.keywords if keyword.arg in {"seed", "a", "x"}
    ]
    return any(not _is_none(value) for value in values)


_ALL_RNGS = frozenset({"random", "numpy", "torch"})
_SEED_CALLS: dict[str, frozenset[str]] = {
    "random.seed": frozenset({"random"}),
    "np.random.seed": frozenset({"numpy"}),
    "numpy.random.seed": frozenset({"numpy"}),
    "torch.manual_seed": frozenset({"torch"}),
    "torch.random.manual_seed": frozenset({"torch"}),
    "torch.cuda.manual_seed": frozenset({"torch"}),
    "torch.cuda.manual_seed_all": frozenset({"torch"}),
}
# These build a private generator, which no global seed can fix.
_RNG_CONSTRUCTORS = frozenset(
    {
        "default_rng", "RandomState", "SeedSequence", "PCG64", "PCG64DXSM",
        "MT19937", "Philox", "SFC64", "Random",
    }
)
_RNG_STATE_CALLS = frozenset(
    {"seed", "getstate", "setstate", "get_state", "set_state", "Generator"}
)


def _seeded_rngs(call: ast.Call, name: str | None = None) -> frozenset[str]:
    """Return which global generators this call fixes."""
    name = name or _call_name(call)
    if not name:
        return frozenset()
    if name.rsplit(".", 1)[-1] in {"seed_everything", "set_seed"}:
        return _ALL_RNGS  # helpers carry their own default seed
    return _SEED_CALLS.get(name, frozenset()) if _has_seed_value(call) else frozenset()


def _unseeded_rng(call: ast.Call, name: str | None) -> str | None:
    """Return the generator a stochastic call draws from, or None when it is fixed.

    ``"own"`` marks a private generator created without a seed.
    """
    if not name:
        return None
    module, _, last = name.rpartition(".")
    in_random_module = module in {"random", "np.random", "numpy.random"}
    if last in _RNG_CONSTRUCTORS and (in_random_module or not module):
        return None if _has_seed_value(call) else "own"
    if in_random_module:
        if last in _RNG_STATE_CALLS:
            return None
        return "random" if module == "random" else "numpy"

    random_state = _keyword(call, "random_state")
    if random_state is not None and not _is_none(random_state):
        return None
    if name in {"sc.tl.umap", "sc.tl.leiden", "scanpy.tl.umap", "scanpy.tl.leiden"}:
        # scanpy defaults to random_state=0; only an explicit None is random.
        return "numpy" if random_state is not None else None
    if last in {"UMAP", "TSNE"}:
        return "numpy"
    shuffle = _keyword(call, "shuffle")
    shuffle_off = isinstance(shuffle, ast.Constant) and shuffle.value is False
    if last == "train_test_split":
        return None if shuffle_off else "numpy"
    if last in {"KFold", "StratifiedKFold"}:
        # Folds are contiguous and deterministic unless shuffle=True.
        return None if shuffle is None or shuffle_off else "numpy"
    if name.startswith("torch.") and last.startswith("rand"):
        generator = _keyword(call, "generator")
        return "torch" if generator is None or _is_none(generator) else None
    return None


def _find_user_path(text: str) -> str | None:
    for token in re.finditer(r"\S+", text):
        word = token.group(0)
        scheme = word.find("://")
        limit = len(word) if scheme < 0 else scheme + 2
        hits = [match for pattern in _USER_PATH_RES if (match := pattern.search(word))]
        if hits:
            first = min(hits, key=lambda match: match.start())
            if first.start() < limit:
                return first.group(0)
    return None


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef),
        ):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _string_line_numbers(tree: ast.AST) -> set[int]:
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            start = getattr(node, "lineno", 0)
            end = getattr(node, "end_lineno", None) or start
            for line in range(start, end + 1):
                lines.add(line)
    return lines


def _strip_hash_comment(line: str) -> str:
    quote: str | None = None
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote is not None:
            if char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#":
            return line[:index]
    return line


def _is_value_42(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            return value == 42
        if isinstance(value, str):
            return value.strip() == "42"
    return False


def _is_value_none(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.strip().lower() == "none"
    )


def _collect_rcparams(tree: ast.AST) -> tuple[bool, bool]:
    pdf_set = False
    svg_set = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if not (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                ):
                    continue
                lowered = key.value.strip().lower()
                if lowered == "pdf.fonttype" and _is_value_42(value):
                    pdf_set = True
                elif lowered == "svg.fonttype" and _is_value_none(value):
                    svg_set = True
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            if isinstance(node, ast.Assign):
                targets = node.targets
            else:
                targets = [node.target]
            assigned = node.value
            if assigned is None:
                continue
            for target in targets:
                if not isinstance(target, ast.Subscript):
                    continue
                slice_node = target.slice
                if not (
                    isinstance(slice_node, ast.Constant)
                    and isinstance(slice_node.value, str)
                ):
                    continue
                lowered = slice_node.value.strip().lower()
                if lowered == "pdf.fonttype" and _is_value_42(assigned):
                    pdf_set = True
                elif lowered == "svg.fonttype" and _is_value_none(assigned):
                    svg_set = True
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            if name not in {
                "plt.rc",
                "pyplot.rc",
                "matplotlib.rc",
                "mpl.rc",
            }:
                continue
            if not (
                node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                continue
            kind = node.args[0].value.strip().lower()
            for keyword in node.keywords:
                if keyword.arg != "fonttype":
                    continue
                if kind == "pdf" and _is_value_42(keyword.value):
                    pdf_set = True
                if kind == "svg" and _is_value_none(keyword.value):
                    svg_set = True
    return pdf_set, svg_set


def _string_expr_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        pieces: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(
                value.value, str
            ):
                pieces.append(value.value)
        return "".join(pieces)
    return None


def _savefig_format(call: ast.Call) -> str | None:
    fname_node: ast.AST | None = call.args[0] if call.args else None
    format_nodes: list[ast.AST] = []
    for keyword in call.keywords:
        if keyword.arg == "fname" and fname_node is None:
            fname_node = keyword.value
        elif keyword.arg == "format":
            format_nodes.append(keyword.value)
    if fname_node is not None:
        text = _string_expr_text(fname_node)
        if text:
            lowered = text.lower()
            if ".pdf" in lowered:
                return "pdf"
            if ".svg" in lowered:
                return "svg"
    for node in format_nodes:
        text = _string_expr_text(node)
        if not text:
            continue
        lowered = text.strip().lower()
        if lowered == "pdf" or lowered.endswith(".pdf"):
            return "pdf"
        if lowered == "svg" or lowered.endswith(".svg"):
            return "svg"
    return None


def _python_text_segments(
    source: str, tree: ast.AST
) -> list[tuple[int, str]]:
    segments: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            segments.append((node.lineno, node.value))
    try:
        for token in tokenize.generate_tokens(
            io.StringIO(source).readline
        ):
            if token.type == tokenize.COMMENT:
                segments.append((token.start[0], token.string))
    except (tokenize.TokenError, IndentationError):
        pass
    return segments


def _is_negated_causal(lowered: str, match_index: int) -> bool:
    window_start = max(0, match_index - 40)
    prefix = lowered[window_start:match_index]
    breaks = list(_CLAUSE_BREAK_RE.finditer(prefix))
    if breaks:
        prefix = prefix[breaks[-1].end() :]
    return _CAUSAL_NEGATION_RE.search(prefix) is not None


def _causal_lines(segments: list[tuple[int, str]]) -> list[int]:
    lines: set[int] = set()
    for base_line, text in segments:
        lowered = text.lower()
        for marker in _CAUSAL_MARKERS:
            needle = marker.lower()
            start = 0
            counted = 0
            line = base_line
            while True:
                index = lowered.find(needle, start)
                if index < 0:
                    break
                line += lowered.count("\n", counted, index)
                counted = index
                if not _is_negated_causal(lowered, index):
                    lines.add(line)
                start = index + max(1, len(needle))
    return sorted(lines)


def audit_python_script(
    source: str, *, filename: str = "analysis.py"
) -> dict[str, Any]:
    """Audit a Python analysis script for reproducibility hazards."""
    if not isinstance(source, str):
        raise ValueError("source must be a str")
    # Python itself only ends lines here; splitlines() also splits on form feeds.
    lines = re.split(r"\r\n?|\n", source)
    try:
        tree = ast.parse(source, filename=filename)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        lineno = getattr(exc, "lineno", None)
        line_number = lineno if isinstance(lineno, int) and lineno > 0 else 1
        source_line = (
            lines[line_number - 1]
            if 0 < line_number <= len(lines)
            else ""
        )
        finding = _make_finding(
            "syntax_error", "high", line_number, source_line
        )
        return _build_result(
            "python",
            filename,
            [finding],
            force_score=0,
            force_ok=False,
        )

    findings: list[dict[str, Any]] = []

    def line_text(line_number: int) -> str:
        if 0 < line_number <= len(lines):
            return lines[line_number - 1]
        return ""

    calls = [
        node for node in ast.walk(tree) if isinstance(node, ast.Call)
    ]
    calls.sort(
        key=lambda node: (
            getattr(node, "lineno", 0),
            getattr(node, "col_offset", 0),
        )
    )

    # 1. Missing random seed.
    # Calls are in source order. Inside one function (or the module body) a seed
    # must come before the draw; across functions the order is not known.
    aliases = _import_aliases(tree)
    scopes = _function_scopes(tree)
    seed_scopes: dict[str, set[int]] = {}
    for call in calls:
        for rng_name in _seeded_rngs(call, _resolved_name(call, aliases)):
            seed_scopes.setdefault(rng_name, set()).add(scopes[id(call)])
    seeded_here: set[tuple[str, int]] = set()
    for call in calls:
        name, scope = _resolved_name(call, aliases), scopes[id(call)]
        seeded_here.update((rng, scope) for rng in _seeded_rngs(call, name))
        drawn = _unseeded_rng(call, name)
        if (
            drawn is None
            or (drawn, scope) in seeded_here
            or seed_scopes.get(drawn, set()) - {scope}
        ):
            continue
        line_number = getattr(call, "lineno", 1)
        findings.append(
            _make_finding(
                "missing_random_seed",
                "high",
                line_number,
                line_text(line_number),
            )
        )

    # 2. Hardcoded absolute user paths in string literals.
    docstring_ids = _docstring_node_ids(tree)
    string_nodes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstring_ids
    ]
    string_nodes.sort(
        key=lambda node: (
            getattr(node, "lineno", 0),
            getattr(node, "col_offset", 0),
        )
    )
    for node in string_nodes:
        if (
            not isinstance(node.value, str)
            or _find_user_path(node.value) is None
        ):
            continue
        line_number = getattr(node, "lineno", 1)
        findings.append(
            _make_finding(
                "hardcoded_absolute_path",
                "medium",
                line_number,
                line_text(line_number),
            )
        )

    # 3. PDF/SVG font embedding settings.
    pdf_font_set, svg_font_set = _collect_rcparams(tree)
    for call in calls:
        is_savefig = (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "savefig"
        ) or (
            isinstance(call.func, ast.Name)
            and call.func.id == "savefig"
        )
        if not is_savefig:
            continue
        fmt = _savefig_format(call)
        if fmt == "pdf" and not pdf_font_set:
            line_number = getattr(call, "lineno", 1)
            findings.append(
                _make_finding(
                    "pdf_svg_font_embedding",
                    "medium",
                    line_number,
                    line_text(line_number),
                )
            )
        elif fmt == "svg" and not svg_font_set:
            line_number = getattr(call, "lineno", 1)
            findings.append(
                _make_finding(
                    "pdf_svg_font_embedding",
                    "medium",
                    line_number,
                    line_text(line_number),
                )
            )

    # 4. Silent row drops.
    drop_lines: dict[int, bool] = {}
    for call in calls:
        is_dropna = (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "dropna"
        ) or (
            isinstance(call.func, ast.Name)
            and call.func.id == "dropna"
        )
        if not is_dropna:
            continue
        line_number = getattr(call, "lineno", 1)
        start = max(0, line_number - 1 - 3)
        end = min(len(lines), line_number + 3)
        if line_number not in drop_lines:
            window = "\n".join(lines[start:end]).lower()
            drop_lines[line_number] = _DROP_LOG_RE.search(window) is not None
        if drop_lines[line_number]:
            continue
        findings.append(
            _make_finding(
                "silent_row_drop",
                "medium",
                line_number,
                line_text(line_number),
            )
        )

    # 5. Bare p-value threshold reporting.
    string_lines = _string_line_numbers(tree)
    for index, raw_line in enumerate(lines):
        code_line = _strip_hash_comment(raw_line)
        if not _P_VALUE_RE.search(code_line):
            continue
        line_number = index + 1
        reports = (
            line_number in string_lines
            or '"' in code_line
            or "'" in code_line
            or bool(_PY_REPORT_RE.search(code_line))
        )
        if not reports:
            continue
        start = max(0, index - 2)
        end = min(len(lines), index + 3)
        window = "\n".join(lines[start:end])
        if _EFFECT_RE.search(window):
            continue
        findings.append(
            _make_finding(
                "bare_pvalue_threshold",
                "low",
                line_number,
                raw_line,
            )
        )

    # 6. Cross-sectional design with causal claims.
    lowered_source = source.lower()
    has_cross_sectional = (
        "cross-sectional" in lowered_source or "横截面" in source
    )
    if has_cross_sectional:
        segments = _python_text_segments(source, tree)
        for line_number in _causal_lines(segments):
            findings.append(
                _make_finding(
                    "cross_sectional_causal_claim",
                    "high",
                    line_number,
                    line_text(line_number),
                )
            )

    return _build_result("python", filename, findings)


_R_RAW_STRING_RE = re.compile(r"[rR]([\"'])(-*)([(\[{])")
_R_RAW_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _scan_r_lines(source: str, *, multiline: bool = True) -> list[dict[str, Any]]:
    """Split R source into code, strings and comments, line by line.

    Strings may span lines. When one is still open at the end of the file the
    quote was a typo, so every line is read on its own instead.
    """
    records: list[dict[str, Any]] = []
    closing = ""  # what ends the string the previous line left open
    for line_number, raw in enumerate(source.splitlines(), start=1):
        code_chars: list[str] = []
        masked_chars: list[str] = []
        strings: list[str] = []
        comments: list[str] = []
        length = len(raw)
        index = 0
        while index < length or closing:
            begin = index
            if not closing:
                char = raw[index]
                if char == "#":
                    comments.append(raw[index:])
                    remaining = length - index
                    code_chars.extend(" " * remaining)
                    masked_chars.extend(" " * remaining)
                    break
                raw_string = (
                    _R_RAW_STRING_RE.match(raw, index)
                    if char in "rR" and not (index and re.match(r"[\w.]", raw[index - 1]))
                    else None
                )
                if raw_string:
                    quote, dashes, bracket = raw_string.groups()
                    closing = _R_RAW_CLOSE[bracket] + dashes + quote
                    index = raw_string.end()
                elif char in ("'", '"', "`"):
                    closing = char
                    index += 1
                else:
                    code_chars.append(char)
                    masked_chars.append(char)
                    index += 1
                    continue
            if len(closing) > 1:
                found = raw.find(closing, index)
                end = found + len(closing) if found >= 0 else -1
            else:
                end = index
                while end < length and raw[end] != closing:
                    end += 2 if raw[end] == "\\" else 1
                end = end + 1 if end < length else -1
            literal = raw[begin:end] if end >= 0 else raw[begin:]
            code_chars.extend(literal)
            if closing == "`":  # a quoted name is code
                masked_chars.extend(literal)
            else:
                strings.append(literal)
                masked_chars.extend(" " * len(literal))
            if end < 0:
                if not multiline:
                    closing = ""
                break
            closing = ""
            index = end
        records.append(
            {
                "line": line_number,
                "raw": raw,
                "code": "".join(code_chars),
                "masked": "".join(masked_chars),
                "strings": strings,
                "comments": comments,
            }
        )
    if closing:
        return _scan_r_lines(source, multiline=False)
    return records


_R_FUNCTION_RE = re.compile(r"\bfunction\s*\(|\\\(")


def _r_function_spans(masked_text: str, pairs: dict[int, int]) -> list[tuple[int, int]]:
    """Offsets of every outermost R function body, in order."""
    braces: list[int] = []
    closes: dict[int, int] = {}
    for index, char in enumerate(masked_text):
        if char == "{":
            braces.append(index)
        elif char == "}" and braces:
            closes[braces.pop()] = index
    spans: list[tuple[int, int]] = []
    for match in _R_FUNCTION_RE.finditer(masked_text):
        close = pairs.get(match.end() - 1)
        if close is None:
            continue
        start = close + 1
        while start < len(masked_text) and masked_text[start].isspace():
            start += 1
        if spans and start <= spans[-1][1]:
            continue  # inside the previous body
        if start in closes:
            spans.append((start, closes[start]))
        else:
            newline = masked_text.find("\n", start)
            spans.append((start, newline if newline >= 0 else len(masked_text)))
    return spans


def _paren_pairs(text: str) -> dict[int, int]:
    stack: list[int] = []
    pairs: dict[int, int] = {}
    for index, char in enumerate(text):
        if char == "(":
            stack.append(index)
        elif char == ")" and stack:
            pairs[stack.pop()] = index
    return pairs


def _line_at_offset(line_starts: list[int], offset: int) -> int:
    if not line_starts:
        return 1
    return bisect_right(line_starts, offset)


def audit_r_script(
    source: str, *, filename: str = "analysis.R"
) -> dict[str, Any]:
    """Audit an R analysis script using a linear-time line scanner."""
    if not isinstance(source, str):
        raise ValueError("source must be a str")
    records = _scan_r_lines(source)
    findings: list[dict[str, Any]] = []

    def raw_excerpt(line_number: int) -> str:
        if 0 < line_number <= len(records):
            return records[line_number - 1]["raw"]
        return ""

    masked_lines = [record["masked"] for record in records]
    masked_text = "\n".join(masked_lines)
    line_starts: list[int] = []
    offset = 0
    for masked_line in masked_lines:
        line_starts.append(offset)
        offset += len(masked_line) + 1

    # 1. Missing random seed.
    # The first seed must come before the draw, unless either one sits in a
    # function body, whose call order is not known.
    pairs = _paren_pairs(masked_text)
    draws = [match.start() for match in _R_STOCHASTIC_RE.finditer(masked_text)]
    seeds = [match.start() for match in _R_SET_SEED_RE.finditer(masked_text)]
    if draws and (not seeds or draws[0] < seeds[0]):
        spans = _r_function_spans(masked_text, pairs) if seeds else []
        starts = [start for start, _end in spans]

        def in_function(position: int) -> bool:
            index = bisect_right(starts, position) - 1
            return index >= 0 and position <= spans[index][1]

        seeded_from = 0 if any(map(in_function, seeds)) else min(seeds, default=None)
        unseeded_lines = {
            _line_at_offset(line_starts, position)
            for position in draws
            if seeded_from is None
            or (position < seeded_from and not in_function(position))
        }
        for line_number in sorted(unseeded_lines):
            findings.append(
                _make_finding(
                    "missing_random_seed",
                    "high",
                    line_number,
                    raw_excerpt(line_number),
                )
            )

    # 2. Hardcoded absolute paths and setwd().
    path_lines: set[int] = set()
    for record in records:
        if _R_SETWD_RE.search(record["masked"]):
            path_lines.add(record["line"])
        for literal in record["strings"]:
            candidate = literal.replace("\\\\", "\\")
            if _find_user_path(candidate) is not None:
                path_lines.add(record["line"])
                break
    for line_number in sorted(path_lines):
        findings.append(
            _make_finding(
                "hardcoded_absolute_path",
                "medium",
                line_number,
                raw_excerpt(line_number),
            )
        )

    # 3. Silent row drops.
    for record in records:
        if not _R_DROP_RE.search(record["masked"]):
            continue
        line_number = record["line"]
        start = max(0, line_number - 1 - 3)
        end = min(len(records), line_number + 3)
        window = "\n".join(
            records[index]["masked"] for index in range(start, end)
        )
        if _R_LOG_RE.search(window):
            continue
        findings.append(
            _make_finding(
                "silent_row_drop",
                "medium",
                line_number,
                raw_excerpt(line_number),
            )
        )

    # 4. PDF device missing useDingbats = FALSE.
    pdf_lines: set[int] = set()
    for match in _R_PDF_RE.finditer(masked_text):
        open_index = match.end() - 1
        close_index = pairs.get(open_index)
        if close_index is None:
            next_newline = masked_text.find("\n", open_index)
            close_index = (
                next_newline if next_newline != -1 else len(masked_text)
            ) - 1
        call_text = masked_text[open_index : close_index + 1]
        if _R_DINGBATS_RE.search(call_text):
            continue
        pdf_lines.add(_line_at_offset(line_starts, match.start()))
    for line_number in sorted(pdf_lines):
        findings.append(
            _make_finding(
                "pdf_font_dingbats",
                "low",
                line_number,
                raw_excerpt(line_number),
            )
        )

    # 5. Bare p-value threshold reporting.
    for index, record in enumerate(records):
        code_line = record["code"]
        if not _P_VALUE_RE.search(code_line):
            continue
        reports = (
            '"' in code_line
            or "'" in code_line
            or bool(_R_REPORT_RE.search(code_line))
        )
        if not reports:
            continue
        start = max(0, index - 2)
        end = min(len(records), index + 3)
        window = "\n".join(
            records[position]["raw"] for position in range(start, end)
        )
        if _EFFECT_RE.search(window):
            continue
        findings.append(
            _make_finding(
                "bare_pvalue_threshold",
                "low",
                record["line"],
                record["raw"],
            )
        )

    # 6. Cross-sectional design with causal claims.
    lowered_source = source.lower()
    has_cross_sectional = (
        "cross-sectional" in lowered_source or "横截面" in source
    )
    if has_cross_sectional:
        r_segments: list[tuple[int, str]] = []
        for record in records:
            for text in list(record["strings"]) + list(record["comments"]):
                r_segments.append((record["line"], text))
        for line_number in _causal_lines(r_segments):
            findings.append(
                _make_finding(
                    "cross_sectional_causal_claim",
                    "high",
                    line_number,
                    raw_excerpt(line_number),
                )
            )

    return _build_result("r", filename, findings)


def audit_script(
    source: str,
    *,
    filename: str = "analysis.py",
    language: str | None = None,
) -> dict[str, Any]:
    """Audit a Python or R script, auto-detecting language when omitted."""
    if not isinstance(source, str):
        raise ValueError("source must be a str")
    if not isinstance(filename, str):
        raise ValueError("filename must be a str")
    if language is not None:
        if not isinstance(language, str):
            raise ValueError("language must be 'python' or 'r'")
        normalized = language.strip().lower()
        if normalized not in {"python", "r"}:
            raise ValueError(
                f"unsupported language {language!r}; expected 'python' or 'r'"
            )
        resolved = normalized
    else:
        lowered = filename.lower()
        if lowered.endswith(".py"):
            resolved = "python"
        elif lowered.endswith(".r"):
            resolved = "r"
        else:
            raise ValueError(
                f"cannot detect language from filename {filename!r}; "
                "pass language='python' or language='r'"
            )
    if resolved == "python":
        return audit_python_script(source, filename=filename)
    return audit_r_script(source, filename=filename)
