"""Locate formulaic wording and suggest plain scientific phrasing."""

from __future__ import annotations

import re

_BANNED = {
    "总而言之": "直接陈述结论",
    "综上所述": "直接陈述结论",
    "值得注意的是": "删去引导语，直接写观察结果",
    "不难发现": "写出观察结果及其依据",
    "铁证": "支持该结论的证据",
    "震撼": "写明变化幅度或观察结果",
    "赋能": "说明具体用途",
    "抓手": "写明实施措施",
    "delve into": "examine",
    "it is worth noting": "State the observation directly",
    "🟢": "Use a plain-text status",
    "🟡": "Use a plain-text status",
    "🔴": "Use a plain-text status",
}


_FENCED_CODE_RE = re.compile(
    r"(?ms)^[ \t]*(```+|~~~+)[^\n]*\n.*?^[ \t]*\1[ \t]*$"
)
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")
_QUOTED_SPAN_RE = re.compile(r'"[^"\n]{1,400}"|“[^”\n]{1,400}”')


def _mask_preserving_lines(text: str, pattern: re.Pattern[str]) -> str:
    return pattern.sub(
        lambda m: "".join("\n" if ch == "\n" else " " for ch in m.group(0)),
        text,
    )


def _mask_non_prose(text: str) -> str:
    """Replace code blocks, inline code, and verbatim quotes with spaces, keeping byte offsets intact."""
    masked = _mask_preserving_lines(text, _FENCED_CODE_RE)
    masked = _mask_preserving_lines(masked, _INLINE_CODE_RE)
    return _mask_preserving_lines(masked, _QUOTED_SPAN_RE)


def lint_scientific_style(
    text: str,
    domain_pack: str = "general_science",
    custom_banned: list[str] | None = None,
) -> list[dict]:
    phrases = dict(_BANNED)
    for phrase in custom_banned or []:
        if phrase.strip() and phrase not in phrases:
            phrases[phrase] = "Use specific, factual wording"
    patterns = [
        (
            re.compile(
                rf"\b{re.escape(phrase)}\b" if phrase.isascii() else re.escape(phrase),
                re.IGNORECASE,
            ),
            suggestion,
        )
        for phrase, suggestion in phrases.items()
    ]
    masked_text = _mask_non_prose(text)
    findings = []
    paragraph, new_paragraph, offset = -1, True, 0
    for line_number, line in enumerate(masked_text.splitlines(keepends=True), start=1):
        if line.strip():
            if new_paragraph:
                paragraph += 1
            new_paragraph = False
            for pattern, suggestion in patterns:
                for match in pattern.finditer(line):
                    findings.append(
                        {
                            "phrase": match.group(),
                            "suggestion": suggestion,
                            "domain_pack": domain_pack,
                            "line": line_number,
                            "paragraph": paragraph,
                            "column": match.start() + 1,
                            "offset": offset + match.start(),
                        }
                    )
        else:
            new_paragraph = True
        offset += len(line)
    return sorted(findings, key=lambda row: row["offset"])
