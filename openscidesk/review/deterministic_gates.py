"""Zero-model-token checks for references, artifacts, and scientific prose."""

from __future__ import annotations

import csv
import hashlib
import re
import time
import zlib
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict
from xml.etree import ElementTree as ET
from zipfile import BadZipFile

from openai4s.artifact_paths import (
    is_internal_plumbing_artifact as is_internal_plumbing_artifact,
)

from .readonly_probes import (
    _word_namespace,
    docx_fields,
    docx_paragraph_texts,
    extract_pptx_slides,
    extract_xlsx_sheets,
    open_workspace_file,
    read_docx_parts,
    scan_table,
)
from .style_lint import lint_scientific_style

# Printable ASCII only, so full-width punctuation ends a DOI. Brackets are part
# of many real ones and are closed by `_doi_text`; Markdown and LaTeX marks are not.
_DOI = re.compile(
    # No IGNORECASE: with it, the non-ASCII range below also excludes "s", "k", "i".
    r"""(?<![^\W_])10\.\d{4,9}/"""
    r"""(?:[^\s\];,"'`*|{}\\\x7f-\U0010ffff]|\\_|(?<=\.CO);(?=2-)|(?<=\.co);(?=2-))+"""
)
_URL_BEFORE = re.compile(r"https?://[^\s<>\"']*$", re.IGNORECASE)
# What publishers append to the DOI in the address of an article page.
_URL_TAIL = re.compile(
    r"[?#].*"
    r"|/(?:full|abstract|e?pdf|html|meta)(?:/.*)?$"
    r"|(?<=\d)(?:v\d+)?(?:\.(?:full|abstract|pdf|full-text|article-info))+$"
    r"|(?<=\d)v\d+$",
    re.IGNORECASE,
)
_PMID = re.compile(r"\bPMID:\s*(\d{5,9})(?!\d)", re.IGNORECASE)
_N = re.compile(r"(?<!\w)N\s*=\s*(\d{1,3}(?:,\d{3}){1,4}|\d{1,15})(?!\d|[.,]\d)")

# L0 placeholder proofs. A delivered deck or sheet that still says
# "［奖项名称］" is not a draft the user can act on, so the exact span is
# reported with the slide/cell it lives in instead of a model guess.
_EXCERPT_LIMIT = 120
_FENCED_CODE = re.compile(r"(?ms)^[ \t]*(```+|~~~+)[^\n]*\n.*?^[ \t]*\1[ \t]*$")
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
_ARTIFACT_MARKER = re.compile(r"\{\{artifact:[^{}\n]*\}\}")
# A language annotation such as `python` opens a fence; a bare ``` does not.
_FENCE_OPEN = re.compile(r"(?m)^[ \t]*(?:```+|~~~+)[ \t]*[A-Za-z0-9_+-]+[ \t]*$")
_ARRAY_SLICE = re.compile(
    r"\[\s*(?:\d+|:\s*\d*|[A-Za-z_]\w*(?:\s*[,:](?:\s*[A-Za-z0-9_]+)?)*)\s*\]"
)
_TEXT_DOC_EXTS = frozenset({".md", ".markdown", ".tex", ".txt", ".rst"})
_TEXT_DOC_READ_LIMIT = 2 * 1024 * 1024
_INSPECTED_FORMATS = frozenset({".csv", ".tsv", ".docx", ".pptx", ".xlsx"}) | _TEXT_DOC_EXTS
_NON_BLOCKING_L0_CATEGORIES = frozenset({"citation_unverified", "scientific_style"})
_OOXML_ERRORS = (
    BadZipFile,
    ET.ParseError,
    KeyError,
    OSError,
    RuntimeError,
    ValueError,
    LookupError,
    zlib.error,
)
_PLACEHOLDER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Full-width brackets are unambiguous placeholders: ［奖项名称］.
    ("full_width_bracket", re.compile(r"［[^］\n]{1,60}］")),
    # CJK square-bracket templates. The first alternative is an explicit
    # "to be filled" prefix; the second requires a template noun.
    (
        "bracket_template",
        re.compile(
            r"\[(?:待[填补写定查核][^\]\n]{0,30}"
            r"|[^\]\n]*(?:名称|题目|日期|单位|作者|项目|基金|奖项|课题"
            r"|placeholder|tbd|todo)[^\]\n]*)\]",
            re.IGNORECASE,
        ),
    ),
    ("angle_template", re.compile(r"<(?:待补|待填|TBD|TODO)>", re.IGNORECASE)),
    (
        "brace_template",
        re.compile(
            r"\{\{\s*(?:TODO|TBD|placeholder|待[填补写])[^}\n]*\}\}"
            r"|\{待[^}\n]{1,30}\}",
            re.IGNORECASE,
        ),
    ),
    ("standalone_marker", re.compile(r"(?<![A-Za-z0-9_])(?:TODO|TBD|FIXME|XXX)(?![A-Za-z0-9_])")),
)


class GateReceipt(TypedDict):
    passed: bool
    tokens_used: int
    findings: list[dict]
    artifacts: list[dict]
    table_summaries: list[dict]
    citation_checks: list[dict]
    docx_checks: list[dict]
    pptx_checks: list[dict]
    xlsx_checks: list[dict]
    style_violations: list[dict]
    coverage: dict


#: Seconds that failed lookups may hold up one check. After that the service is
#: taken as unreachable, and the remaining references are reported unverified
#: instead of waiting for a timeout on each.
_FAILED_LOOKUP_BUDGET = 45.0


def blocks_review(receipt: GateReceipt) -> bool:
    """Whether L0 found a defect to repair before an independent review.

    A reference that could not be looked up and soft prose style suggestions
    are not defects that should suppress independent scientific review.
    """
    findings = receipt.get("findings") or ()
    return not receipt.get("passed", True) and (
        not findings
        or any(
            item.get("category") not in _NON_BLOCKING_L0_CATEGORIES
            for item in findings
        )
    )


def _default_resolver() -> Callable | None:
    from openscidesk import connectors

    resolver = getattr(connectors, "verify_citation", None)
    if callable(resolver):
        return resolver
    try:
        from openscidesk.connectors import unified_search
    except ImportError:
        return None
    resolver = getattr(unified_search, "verify_citation", None)
    if callable(resolver):
        return resolver
    connector = getattr(unified_search, "UnifiedScienceConnector", None)
    return (
        connector().verify_citation
        if connector is not None and hasattr(connector, "verify_citation")
        else None
    )


def _finding(
    receipt: GateReceipt,
    category: str,
    claim_ref: str,
    evidence: str,
    *,
    kind: str,
    target: str,
    index: int,
    severity: str = "high",
    repairability: str = "actionable_fix",
) -> None:
    receipt["findings"].append(
        {
            "severity": severity,
            "category": category,
            "claim_ref": claim_ref,
            "evidence": evidence,
            "anchor": {"kind": kind, "target": target, "index": index},
            # A formatter can fix a broken field or a wrong total; only the
            # author can supply the award name a placeholder stands for.
            "repairability": repairability,
        }
    )


def _doi_text(match: re.Match[str]) -> str:
    """The DOI in ``match`` without the text that only surrounds it."""
    raw = match.group().replace("\\_", "_")
    before = _URL_BEFORE.search(match.string, max(0, match.start() - 300), match.start())
    if before:
        raw = _URL_TAIL.sub("", raw)
    # 10.1016/S0140-6736(20)30566-3 keeps its brackets; "(doi 10.1000/x)" and
    # "<https://doi.org/10.1000/x>" lose the closing one.
    opened: list[str] = []
    for index, char in enumerate(raw):
        if char == "<" and not raw[index + 1 : index + 2].isdigit():
            raw = raw[:index]  # A tag such as <br>; SICI DOIs contain <1661::AID>.
            break
        if char in "(<":
            opened.append(char)
        elif char in ")>":
            if not opened or opened.pop() != {")": "(", ">": "<"}[char]:
                raw = raw[:index]
                break
    return raw.rstrip("_(")


def _check_citations(
    text: str,
    resolver: Callable | None,
    receipt: GateReceipt,
    extra_units: list[tuple[str, str, int, str]] | None = None,
) -> None:
    references: dict[tuple[str, str], tuple[str, str, int]] = {}
    for line_number, line in enumerate(text.splitlines(), start=1):
        for match in _DOI.finditer(line):
            identifier = _doi_text(match).rstrip(".。!?：；，）").lower()
            references.setdefault(("doi", identifier), ("markdown_line", "candidate", line_number))
        for match in _PMID.finditer(line):
            references.setdefault(("pmid", match.group(1)), ("markdown_line", "candidate", line_number))
    for anchor_kind, target, index, unit_text in extra_units or ():
        for match in _DOI.finditer(unit_text):
            identifier = _doi_text(match).rstrip(".。!?：；，）").lower()
            references.setdefault(("doi", identifier), (anchor_kind, target, index))
        for match in _PMID.finditer(unit_text):
            references.setdefault(("pmid", match.group(1)), (anchor_kind, target, index))
    if not references:
        return
    used_default = resolver is None
    resolver = resolver if resolver is not None else _default_resolver()
    if used_default and resolver is not None:
        pmids = [ident for (kind, ident) in references if kind == "pmid" and ident.isdigit()]
        if len(pmids) >= 2:
            try:
                from openscidesk.connectors import unified_search as _us

                if resolver is _us.verify_citation:
                    _us.prefetch_pmids(pmids)
            except Exception:
                pass
    failed_wait = 0.0
    for (kind, identifier), (anchor_kind, anchor_target, anchor_index) in references.items():
        started = time.monotonic()
        try:
            result = (
                resolver(kind, identifier)
                if resolver is not None and failed_wait < _FAILED_LOOKUP_BUDGET
                else None
            )
        except Exception as exc:
            # The Crossref adapter raises a connector error chained from HTTP 404.
            missing = any(
                getattr(error, "status", None) == 404
                or getattr(error, "code", None) == 404
                for error in (exc, exc.__cause__)
            )
            result = {"exists": False} if missing else None
            if not missing:
                failed_wait += time.monotonic() - started
        result = result if isinstance(result, dict) else {}
        exists = result.get("exists")
        if exists is None:
            if result.get("verified") is True:
                exists = True
            elif kind == "pmid" and result.get("error") == "PMID not found":
                exists = False
        retracted = result.get("is_retracted")
        category, evidence = "", ""
        if retracted is True:
            category, evidence = (
                "retracted_citation",
                "The reference is marked as retracted",
            )
        elif exists is False:
            category, evidence = "nonexistent_citation", "The reference was not found"
        elif exists is not True:
            category, evidence = (
                "citation_unverified",
                "The citation resolver could not verify the reference",
            )
        receipt["citation_checks"].append(
            {
                "id_type": kind,
                "identifier": identifier,
                "exists": exists if type(exists) is bool else None,
                "is_retracted": retracted if type(retracted) is bool else None,
                "status": category or "verified",
            }
        )
        if category:
            _finding(
                receipt,
                category,
                f"{kind}:{identifier}",
                evidence,
                kind=anchor_kind,
                target=anchor_target,
                index=anchor_index,
            )


def _compact_pptx_summary(deck: dict[str, Any]) -> dict[str, Any]:
    """Keep deck shape/counts without embedding full slide bodies in gate receipts."""
    return {
        "slide_count": deck.get("slide_count", 0),
        "slides_read": deck.get("slides_read", 0),
        "partial_check": bool(deck.get("partial_check")),
        "truncated": bool(deck.get("truncated")),
        "slides": [
            {
                "slide": slide["slide"],
                "chars": len(slide.get("text") or ""),
                "truncated": bool(slide.get("truncated")),
            }
            for slide in deck.get("slides") or ()
        ],
    }


def _compact_xlsx_summary(workbook: dict[str, Any]) -> dict[str, Any]:
    """Keep workbook shape/counts without embedding raw cell arrays in gate receipts."""
    return {
        "sheet_count": workbook.get("sheet_count", 0),
        "sheets_read": workbook.get("sheets_read", 0),
        "partial_check": bool(workbook.get("partial_check")),
        "truncated": bool(workbook.get("truncated")),
        "sheets": [
            {
                "name": sheet.get("name", ""),
                "part": sheet.get("part", ""),
                "rows": sheet.get("rows", 0),
                "columns": sheet.get("columns", 0),
                "populated_cells": sheet.get("populated_cells", 0),
                "numeric_cells": sheet.get("numeric_cells", 0),
                "cells_truncated": bool(sheet.get("cells_truncated")),
                "partial_check": bool(sheet.get("partial_check")),
            }
            for sheet in workbook.get("sheets") or ()
        ],
    }


def _check_artifacts(
    workspace: Path | None, artifacts: list[str], receipt: GateReceipt
) -> dict[str, list[tuple[str, str, int, str]]]:
    """Hash and inspect artifacts once, returning extracted text units by role."""
    uninspected: set[str] = set()
    uninspected_formats: set[str] = set()
    citation_units: list[tuple[str, str, int, str]] = []
    placeholder_units: list[tuple[str, str, int, str]] = []
    count_units: list[tuple[str, str, int, str]] = []
    for path in dict.fromkeys(artifacts):
        if is_internal_plumbing_artifact(path):
            continue
        suffix = Path(path).suffix.lower()
        if workspace is None:
            uninspected.add(path)
            _finding(
                receipt,
                "artifact_unavailable",
                path,
                "No workspace was supplied",
                kind="markdown_line",
                target="candidate",
                index=1,
            )
            continue
        artifact: dict[str, Any] = {"path": path}
        try:
            with open_workspace_file(workspace, path) as stream:
                digest = hashlib.sha256()
                size = 0
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    size += len(block)
                    digest.update(block)
                artifact.update(size=size, sha256=digest.hexdigest())
                receipt["artifacts"].append(artifact)
                if not size:
                    _finding(
                        receipt,
                        "empty_artifact",
                        path,
                        "The artifact contains zero bytes",
                        kind="markdown_line",
                        target="candidate",
                        index=1,
                    )
                elif suffix in {".csv", ".tsv"}:
                    stream.seek(0)
                    try:
                        table = scan_table(stream, suffix)
                    except (ValueError, csv.Error):
                        _finding(
                            receipt,
                            "corrupt_table",
                            path,
                            "The table could not be parsed",
                            kind="csv_cell",
                            target=path,
                            index=1,
                        )
                        continue
                    for key in ("stats", "rows"):
                        del table[key]
                    receipt["table_summaries"].append({**artifact, **table})
                    _check_table(path, table, receipt)
                elif suffix == ".docx":
                    stream.seek(0)
                    ok, docx_units = _check_docx(path, stream, receipt)
                    if not ok:
                        uninspected.add(path)
                    else:
                        citation_units.extend(docx_units)
                        placeholder_units.extend(docx_units)
                        count_units.extend(docx_units)
                elif suffix == ".pptx":
                    stream.seek(0)
                    ok, pptx_units = _check_pptx(path, stream, receipt)
                    if not ok:
                        uninspected.add(path)
                    else:
                        citation_units.extend(pptx_units)
                        placeholder_units.extend(pptx_units)
                        count_units.extend(pptx_units)
                elif suffix == ".xlsx":
                    stream.seek(0)
                    ok, xlsx_units = _check_xlsx(path, stream, receipt)
                    if not ok:
                        uninspected.add(path)
                    else:
                        citation_units.extend(xlsx_units)
                        placeholder_units.extend(xlsx_units)
                elif suffix in _TEXT_DOC_EXTS:
                    stream.seek(0)
                    raw = stream.read(_TEXT_DOC_READ_LIMIT + 1)
                    if len(raw) > _TEXT_DOC_READ_LIMIT:
                        raw = raw[:_TEXT_DOC_READ_LIMIT]
                        receipt["coverage"]["partial_checks"].append(path)
                    doc_text = raw.decode("utf-8", errors="replace")
                    placeholder_units.append(("markdown_line", path, 1, doc_text))
                    for line_no, line in enumerate(doc_text.splitlines(), start=1):
                        citation_units.append(("markdown_line", path, line_no, line))
                        count_units.append(("markdown_line", path, line_no, line))
                else:
                    uninspected_formats.add(path)
        except (OSError, RuntimeError, ValueError):
            uninspected.add(path)
            _finding(
                receipt,
                "artifact_unavailable",
                path,
                "The file could not be read within the workspace",
                kind="markdown_line",
                target="candidate",
                index=1,
            )
    inspected = [
        item["path"] for item in receipt["artifacts"] if item["path"] not in uninspected
    ]
    receipt["coverage"]["files_checked"] = len(inspected)
    receipt["coverage"]["files_uninspected"] = len(uninspected)
    # Every declared file had its bytes and its content read, nothing was cut
    # short, and no office part failed to parse.
    receipt["coverage"]["file_integrity"] = not uninspected
    receipt["coverage"]["content_inspected"] = (
        not uninspected
        and not uninspected_formats
        and not receipt["coverage"]["partial_checks"]
    )
    return {
        "citations": citation_units,
        "placeholders": placeholder_units,
        "counts": count_units,
    }


def _check_pptx(
    path: str, stream, receipt: GateReceipt
) -> tuple[bool, list[tuple[str, str, int, str]]]:
    """Inspect a deck; return ``(ok, slide_units)``."""
    try:
        deck = extract_pptx_slides(stream)
    except _OOXML_ERRORS:
        _finding(
            receipt,
            "corrupt_presentation",
            path,
            "The presentation XML could not be read",
            kind="pptx_slide",
            target=path,
            index=1,
        )
        return False, []
    receipt["pptx_checks"].append({"path": path, **_compact_pptx_summary(deck)})
    if deck["partial_check"]:
        receipt["coverage"]["partial_checks"].append(path)
    if not deck["slides"]:
        _finding(
            receipt,
            "empty_presentation",
            path,
            "The presentation contains no readable slides",
            kind="pptx_slide",
            target=path,
            index=1,
        )
    units = [
        ("pptx_slide", path, slide["slide"], slide["text"])
        for slide in deck["slides"]
    ]
    return True, units


def _check_xlsx(
    path: str, stream, receipt: GateReceipt
) -> tuple[bool, list[tuple[str, str, int, str]]]:
    """Inspect a workbook; return ``(ok, cell_units)``."""
    try:
        workbook = extract_xlsx_sheets(stream)
    except _OOXML_ERRORS:
        _finding(
            receipt,
            "corrupt_workbook",
            path,
            "The workbook XML could not be read",
            kind="xlsx_cell",
            target=path,
            index=1,
        )
        return False, []
    receipt["xlsx_checks"].append({"path": path, **_compact_xlsx_summary(workbook)})
    if workbook["partial_check"]:
        receipt["coverage"]["partial_checks"].append(path)
    if not workbook["sheets"]:
        _finding(
            receipt,
            "empty_workbook",
            path,
            "The workbook contains no readable worksheets",
            kind="xlsx_cell",
            target=path,
            index=1,
        )
    units = [
        ("xlsx_cell", path, cell["row"], cell["text"])
        for sheet in workbook["sheets"]
        for cell in sheet["cells"]
    ]
    return True, units


def _check_table(path: str, table: dict, receipt: GateReceipt) -> None:
    if not table["row_count"]:
        _finding(
            receipt,
            "empty_table",
            path,
            "The table has headers and zero data rows",
            kind="csv_cell",
            target=path,
            index=1,
        )
    for name in table["all_nan_columns"]:
        _finding(
            receipt,
            "all_nan_columns",
            f"{path}:{name}",
            f"Column {name} has no non-missing values",
            kind="csv_cell",
            target=path,
            index=1,
        )
    if table["inf_count"]:
        _finding(
            receipt,
            "infinite_values",
            path,
            f"The table contains {table['inf_count']} infinite values",
            kind="csv_cell",
            target=path,
            index=1,
        )


def _check_counts(
    text: str,
    receipt: GateReceipt,
    extra_units: list[tuple[str, str, int, str]] | None = None,
) -> None:
    tables = receipt["table_summaries"]
    sources: list[tuple[str, str, int, str]] = [
        ("markdown_line", "candidate", line_number, line)
        for line_number, line in enumerate(text.splitlines(), start=1)
    ]
    if extra_units:
        sources.extend(extra_units)
    for anchor_kind, anchor_target, line_number, line in sources:
        counts = {int(match.group(1).replace(",", "")) for match in _N.finditer(line)}
        if len(counts) != 1:
            continue
        count = counts.pop()
        named = [
            table
            for table in tables
            if table["path"] in line or Path(table["path"]).name in line
        ]
        # A line that names no table may mean the study, not the one file delivered:
        # "N = 312 patients" is right next to a ten-row result table. Without a
        # name, compare only a table that can hold one row per subject.
        candidates = named or [
            table
            for table in tables
            if len(tables) == 1 and count <= 2 * table["row_count"] <= 4 * count
        ]
        if len(candidates) == 1 and count != candidates[0]["row_count"]:
            table = candidates[0]
            _finding(
                receipt,
                "row_count_mismatch",
                f"{table['path']}:N",
                f"Declared N={count}, but {table['path']} "
                f"has {table['row_count']} rows",
                kind=anchor_kind,
                target=anchor_target,
                index=line_number,
            )


def _check_docx(
    path: str, stream, receipt: GateReceipt
) -> tuple[bool, list[tuple[str, str, int, str]]]:
    """Inspect Word citation fields; return ``(readable, paragraph_units)``."""
    parts = []
    units: list[tuple[str, str, int, str]] = []
    error = None
    readable = True
    try:
        for name, root in read_docx_parts(stream):
            counts, problems = docx_fields(root)
            parts.append(
                {
                    "part": name,
                    "citation_fields": sum(counts.values()),
                    "errors": problems,
                }
            )
            if name == "word/document.xml":
                word = _word_namespace(root)
                for paragraph_index, paragraph in enumerate(root.iter(word + "p")):
                    p_text = "".join(
                        node.text or "" for node in paragraph.iter(word + "t")
                    )
                    if p_text:
                        units.append(("docx_paragraph", path, paragraph_index, p_text))
    except _OOXML_ERRORS:
        error = "Word XML could not be read"
        readable = False
    if error is None and any(part["errors"] for part in parts):
        error = "Word citation fields are unbalanced or malformed"
    receipt["docx_checks"].append(
        {"path": path, "parts": parts, "passed": error is None, "error": error}
    )
    if error:
        _finding(
            receipt,
            "broken_docx_field",
            path,
            error,
            kind="docx_paragraph",
            target=path,
            index=0,
        )
    return readable, units


def _mask_prose(text: str) -> str:
    """Blank fenced code, inline code, and artifact markers without moving lines."""
    def blank(match: re.Match[str]) -> str:
        return "".join("\n" if char == "\n" else " " for char in match.group(0))

    masked = _FENCED_CODE.sub(blank, text)
    # A fence the author never closed still holds code: mask the opener and
    # everything after it so its TODOs are not read as prose.
    open_fence = _FENCE_OPEN.search(masked)
    if open_fence is not None:
        masked = masked[: open_fence.start()] + blank(open_fence) + "".join(
            "\n" if char == "\n" else " " for char in masked[open_fence.end() :]
        )
    masked = _INLINE_CODE.sub(blank, masked)
    return _ARTIFACT_MARKER.sub(blank, masked)


def _placeholder_hits(text: str) -> list[tuple[int, str, str]]:
    """(offset, rule, span) for placeholder-shaped text, ignoring code spans.

    ``text`` is masked as a whole so a multi-line fenced block is recognised
    across its opening and closing line, then offsets map back to each line.
    """
    masked = _mask_prose(text)
    # `[str]` in prose is a type hint and `[0]` an index; neither is a template.
    masked = _ARRAY_SLICE.sub(lambda match: " " * len(match.group(0)), masked)
    hits: list[tuple[int, str, str]] = []
    # One pattern's matches do not overlap, so of its claimed spans only the last
    # one that starts at or before a position can still contain it.
    claimed: list[tuple[list[int], list[int]]] = []
    for rule, pattern in _PLACEHOLDER_PATTERNS:
        starts: list[int] = []
        ends: list[int] = []
        claimed.append((starts, ends))
        for match in pattern.finditer(masked):
            start, end = match.span()
            # A bare sample such as `[待补]` is reported once, not again as
            # its inner TODO marker.
            if any(
                (before := bisect_right(lefts, start)) and end <= rights[before - 1]
                for lefts, rights in claimed
            ):
                continue
            starts.append(start)
            ends.append(end)
            hits.append((start, rule, match.group().strip()))
    return hits


def _line_of(text: str, offset: int) -> tuple[int, str]:
    """The 1-based line number and its text for a character offset."""
    start = text.rfind("\n", 0, offset) + 1
    end = text.find("\n", offset)
    return text.count("\n", 0, offset) + 1, text[start : end if end >= 0 else None]


class _Lines:
    """`_line_of` for many offsets of one text."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._breaks = [match.start() for match in re.finditer("\n", text)]
        self._found: dict[int, str] = {}

    def at(self, offset: int) -> tuple[int, str]:
        index = bisect_left(self._breaks, offset)
        if index not in self._found:
            start = self._breaks[index - 1] + 1 if index else 0
            end = self._breaks[index] if index < len(self._breaks) else None
            self._found[index] = self._text[start:end]
        return index + 1, self._found[index]


def _excerpt(text: str, limit: int = _EXCERPT_LIMIT) -> str:
    collapsed = " ".join(text.split())
    return collapsed[:limit] + ("…" if len(collapsed) > limit else "")


def _check_placeholders(
    text: str,
    workspace: Path | None,
    artifacts: list[str],
    receipt: GateReceipt,
    *,
    pre_extracted_units: list[tuple[str, str, int, str]] | None = None,
) -> None:
    """L0 proof scan: no delivered prose, slide, paragraph, or cell is a template."""
    seen: set[tuple[str, str, int, str]] = set()
    excerpts: dict[str, str] = {}

    def report(
        rule: str, span: str, *, kind: str, target: str, index: int, line: str
    ) -> None:
        key = (kind, target, index, span)
        if key in seen:
            return
        seen.add(key)
        if line not in excerpts:
            excerpts[line] = _excerpt(line, 200)
        _finding(
            receipt,
            "unfilled_placeholder",
            span,
            f"Unfilled template placeholder {span!r} in {excerpts[line]}",
            kind=kind,
            target=target,
            index=index,
            # No model can invent the award or fund a user never supplied, so
            # this is surfaced as pending user input rather than auto-repaired.
            repairability="needs_user_input",
        )

    lines = _Lines(text)
    for offset, rule, span in _placeholder_hits(text):
        line_number, line = lines.at(offset)
        report(
            rule, span, kind="markdown_line", target="candidate", index=line_number, line=line
        )

    if pre_extracted_units is not None:
        doc_lines_cache: dict[str, _Lines] = {}
        for kind, target, index, unit_text in pre_extracted_units:
            hits = _placeholder_hits(unit_text)
            if not hits:
                continue
            if kind == "markdown_line" and target != "candidate":
                doc_lines = doc_lines_cache.get(target)
                if doc_lines is None:
                    doc_lines = _Lines(unit_text)
                    doc_lines_cache[target] = doc_lines
                for offset, rule, span in hits:
                    line_number, line = doc_lines.at(offset)
                    report(
                        rule,
                        span,
                        kind=kind,
                        target=target,
                        index=line_number,
                        line=line,
                    )
            else:
                for _, rule, span in hits:
                    report(
                        rule,
                        span,
                        kind=kind,
                        target=target,
                        index=index,
                        line=unit_text,
                    )
        return

    if workspace is None:
        return
    for path in dict.fromkeys(artifacts):
        suffix = Path(path).suffix.lower()
        if suffix not in {".docx", ".pptx", ".xlsx"}:
            continue
        try:
            with open_workspace_file(workspace, path) as stream:
                if suffix == ".pptx":
                    _scan_pptx_placeholders(path, stream, report)
                elif suffix == ".xlsx":
                    _scan_xlsx_placeholders(path, stream, report)
                else:
                    _scan_docx_placeholders(path, stream, report)
        except _OOXML_ERRORS:
            # The artifact branch already reports an unreadable file once.
            continue


def _scan_pptx_placeholders(path: str, stream, report) -> None:
    deck = extract_pptx_slides(stream)
    for slide in deck["slides"]:
        for _, rule, span in _placeholder_hits(slide["text"]):
            report(
                rule,
                span,
                kind="pptx_slide",
                target=path,
                index=slide["slide"],
                line=slide["text"],
            )


def _scan_xlsx_placeholders(path: str, stream, report) -> None:
    workbook = extract_xlsx_sheets(stream)
    for sheet in workbook["sheets"]:
        for cell in sheet["cells"]:
            for _, rule, span in _placeholder_hits(cell["text"]):
                report(
                    rule,
                    span,
                    kind="xlsx_cell",
                    target=path,
                    index=cell["row"],
                    line=cell["text"],
                )


def _scan_docx_placeholders(path: str, stream, report) -> None:
    for paragraph_index, text in enumerate(docx_paragraph_texts(stream)):
        for _, rule, span in _placeholder_hits(text):
            report(
                rule,
                span,
                kind="docx_paragraph",
                target=path,
                index=paragraph_index,
                line=text,
            )


def run_deterministic_gates(
    candidate_text: str,
    workspace_dir: Path | None = None,
    declared_artifacts: list[str] | None = None,
    citation_resolver: Callable | None = None,
    domain_pack: str = "general_science",
    *,
    custom_banned: list[str] | None = None,
) -> GateReceipt:
    receipt: GateReceipt = {
        "passed": False,
        "tokens_used": 0,
        "findings": [],
        "artifacts": [],
        "table_summaries": [],
        "citation_checks": [],
        "docx_checks": [],
        # A delivery gate must say what it actually inspected. `passed` alone
        # would let an unread deck read like a clean one.
        "coverage": {
            "file_integrity": True,
            "content_inspected": True,
            "files_checked": 0,
            "files_uninspected": 0,
            "partial_checks": [],
            # Review tests never block delivery: a defect annotates the
            # receipt, but v1 still downloads and the turn continues.
            "allow_download": True,
        },
        "pptx_checks": [],
        "xlsx_checks": [],
        "style_violations": lint_scientific_style(
            candidate_text, domain_pack, custom_banned
        ),
    }
    units = _check_artifacts(workspace_dir, declared_artifacts or [], receipt)
    _check_citations(
        candidate_text, citation_resolver, receipt, extra_units=units["citations"]
    )
    _check_placeholders(
        candidate_text,
        workspace_dir,
        declared_artifacts or [],
        receipt,
        pre_extracted_units=units["placeholders"],
    )
    _check_counts(candidate_text, receipt, extra_units=units["counts"])
    for violation in receipt["style_violations"]:
        _finding(
            receipt,
            "scientific_style",
            violation["phrase"],
            violation["suggestion"],
            severity="medium",
            kind="markdown_line",
            target="candidate",
            index=violation["line"],
        )
    receipt["passed"] = not receipt["findings"]
    return receipt
