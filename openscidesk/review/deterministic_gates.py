"""Zero-model-token checks for references, artifacts, and scientific prose."""

from __future__ import annotations

import csv
import hashlib
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypedDict
from xml.etree import ElementTree as ET
from zipfile import BadZipFile

from .readonly_probes import (
    docx_fields,
    open_workspace_file,
    read_docx_parts,
    scan_table,
)
from .style_lint import lint_scientific_style

_DOI = re.compile(r"""\b10\.\d{4,9}/[^\s)\];,"']+""", re.IGNORECASE)
_PMID = re.compile(r"\bPMID:\s*(\d{5,9})(?!\d)", re.IGNORECASE)
_N = re.compile(r"(?<!\w)N\s*=\s*(\d{1,3}(?:,\d{3}){1,4}|\d{1,15})(?!\d|[.,]\d)")


class GateReceipt(TypedDict):
    passed: bool
    tokens_used: int
    findings: list[dict]
    artifacts: list[dict]
    table_summaries: list[dict]
    citation_checks: list[dict]
    docx_checks: list[dict]
    style_violations: list[dict]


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
) -> None:
    receipt["findings"].append(
        {
            "severity": severity,
            "category": category,
            "claim_ref": claim_ref,
            "evidence": evidence,
            "anchor": {"kind": kind, "target": target, "index": index},
        }
    )


def _check_citations(
    text: str, resolver: Callable | None, receipt: GateReceipt
) -> None:
    references: dict[tuple[str, str], int] = {}
    for line_number, line in enumerate(text.splitlines(), start=1):
        for match in _DOI.finditer(line):
            identifier = match.group().rstrip(".。!?：；，）").lower()
            references.setdefault(("doi", identifier), line_number)
        for match in _PMID.finditer(line):
            references.setdefault(("pmid", match.group(1)), line_number)
    if not references:
        return
    resolver = resolver if resolver is not None else _default_resolver()
    for (kind, identifier), line_number in references.items():
        try:
            result = resolver(kind, identifier) if resolver is not None else None
        except Exception as exc:
            # The Crossref adapter raises a connector error chained from HTTP 404.
            missing = any(
                getattr(error, "status", None) == 404
                or getattr(error, "code", None) == 404
                for error in (exc, exc.__cause__)
            )
            result = {"exists": False} if missing else None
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
                kind="markdown_line",
                target="candidate",
                index=line_number,
            )


def _check_artifacts(
    workspace: Path | None, artifacts: list[str], receipt: GateReceipt
) -> None:
    for path in dict.fromkeys(artifacts):
        suffix = Path(path).suffix.lower()
        if workspace is None:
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
                    _check_docx(path, stream, receipt)
        except (OSError, RuntimeError, ValueError):
            _finding(
                receipt,
                "artifact_unavailable",
                path,
                "The file could not be read within the workspace",
                kind="markdown_line",
                target="candidate",
                index=1,
            )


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


def _check_counts(text: str, receipt: GateReceipt) -> None:
    tables = receipt["table_summaries"]
    for line_number, line in enumerate(text.splitlines(), start=1):
        counts = {int(match.group(1).replace(",", "")) for match in _N.finditer(line)}
        if len(counts) != 1:
            continue
        count = counts.pop()
        named = [
            table
            for table in tables
            if table["path"] in line or Path(table["path"]).name in line
        ]
        candidates = named or tables
        if len(candidates) == 1 and count != candidates[0]["row_count"]:
            table = candidates[0]
            _finding(
                receipt,
                "row_count_mismatch",
                f"{table['path']}:N",
                f"Declared N={count}, but {table['path']} "
                f"has {table['row_count']} rows",
                kind="markdown_line",
                target="candidate",
                index=line_number,
            )


def _check_docx(path: str, stream, receipt: GateReceipt) -> None:
    parts = []
    error = None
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
    except (BadZipFile, ET.ParseError, KeyError, OSError, RuntimeError, ValueError):
        error = "Word XML could not be read"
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
        "style_violations": lint_scientific_style(
            candidate_text, domain_pack, custom_banned
        ),
    }
    _check_citations(candidate_text, citation_resolver, receipt)
    _check_artifacts(workspace_dir, declared_artifacts or [], receipt)
    _check_counts(candidate_text, receipt)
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
