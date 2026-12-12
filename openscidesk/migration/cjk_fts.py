"""CJK bigram + unicode61 tokenization helpers for OpenSciDesk FTS5 indexes."""

from __future__ import annotations

import re

_CJK_RUN_RE = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+)")
_WORD_RE = re.compile(r"[^\W_]+")


def _segments(text: str):
    for index, part in enumerate(_CJK_RUN_RE.split(text)):
        if index % 2:
            yield part
        else:
            yield from _WORD_RE.findall(part)


def cjk_bigrams(text: str) -> list[str]:
    """Return space-ready CJK bigrams (or singletons) and other word tokens."""
    raw = str(text or "")
    out: list[str] = []
    for seg in _segments(raw):
        if _CJK_RUN_RE.fullmatch(seg):
            if len(seg) == 1:
                out.append(seg)
            else:
                for idx in range(len(seg) - 1):
                    out.append(seg[idx : idx + 2])
        else:
            out.append(seg)
    return out


def cjk_index_text(text: str, *, max_chars: int = 120_000) -> str:
    """Prepare searchable text for SQLite FTS5 ``unicode61`` with CJK bigrams.

    Split CJK runs from adjacent words before appending overlapping bigrams,
    so both parts of mixed text such as ``DESeq2差异分析`` can match.
    """
    raw = str(text or "")
    if max_chars > 0 and len(raw) > max_chars:
        raw = raw[:max_chars]
    grams: list[str] = []
    runs = _CJK_RUN_RE.findall(raw)
    for run in runs:
        if len(run) == 1:
            grams.append(run)
        else:
            for idx in range(len(run) - 1):
                grams.append(run[idx : idx + 2])
    if not grams:
        return raw
    separated = _CJK_RUN_RE.sub(r" \1 ", raw)
    return f"{separated}\n{' '.join(grams)}"


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def cjk_query_groups(query: str, *, max_groups: int = 16) -> list[str]:
    """Convert a mixed CJK/ASCII query into FTS5 MATCH sub-expressions.

    Multi-character CJK segments become AND groups of overlapping bigrams
    (e.g., ``"入会介绍书"`` -> ``("入会" AND "会介" AND "介绍" AND "绍书")``);
    single-character CJK runs and other words become quoted terms.
    """
    groups: list[str] = []
    seen: set[str] = set()
    for seg in _segments(str(query or "")[:2048]):
        if _CJK_RUN_RE.fullmatch(seg):
            if len(seg) == 1:
                expr = _fts_quote(seg)
            else:
                grams = [_fts_quote(seg[idx : idx + 2]) for idx in range(len(seg) - 1)]
                expr = "(" + " AND ".join(grams) + ")"
        else:
            expr = _fts_quote(seg)
        if expr not in seen:
            seen.add(expr)
            groups.append(expr)
            if len(groups) >= max_groups:
                break
    return groups


def cjk_match_expression(query: str, *, require_all: bool = True) -> str:
    """Build an FTS5 MATCH query string using CJK bigram groups."""
    groups = cjk_query_groups(query)
    if not groups:
        return ""
    joiner = " AND " if require_all else " OR "
    return joiner.join(groups)
