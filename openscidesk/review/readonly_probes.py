"""Read a table, PDF page, or Word paragraph within a workspace."""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import stat
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Iterator
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DOCUMENT_PARTS = ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml")
_CITATION_FIELD = re.compile(
    r"\b(?:ADDIN\s+ZOTERO_ITEM(?:\s+CSL_CITATION)?|CSL_CITATION)\b"
)
_EN_CITE_FIELD = re.compile(r"\bADDIN\s+EN\.CITE\b")
_WORD_CITATION_FIELD = re.compile(r"\bCITATION\s+\S+")
_MISSING = {"", "na", "n/a", "nan", "null"}


@contextmanager
def open_workspace_file(workspace_dir: Path, rel_path: str) -> Iterator[BinaryIO]:
    """Open a regular file below the workspace, closing each descriptor on exit."""
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path:
        raise ValueError("a relative workspace path is required")
    path = Path(rel_path)
    if path.is_absolute() or PureWindowsPath(rel_path).drive or ".." in path.parts:
        raise ValueError("path must stay within the workspace")
    root = Path(workspace_dir).resolve(strict=True)
    file_path = (root / path).resolve(strict=True)
    relative = file_path.relative_to(root)
    if not relative.parts:
        raise ValueError("path must identify a workspace file")

    with ExitStack() as stack:
        if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
            # Resolve in-tree symlinks once, then walk the canonical path by
            # descriptor so a concurrent symlink swap cannot redirect the open.
            dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            parent = os.open(root, dir_flags)
            stack.callback(os.close, parent)
            for part in relative.parts[:-1]:
                parent = os.open(part, dir_flags, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(
                relative.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent,
            )
            stack.callback(os.close, fd)
            stream = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
        else:
            if not file_path.is_file():
                raise ValueError("path must identify a regular file")
            stream = stack.enter_context(file_path.open("rb"))
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("path must identify a regular file")
        yield stream


@dataclass
class _ColumnStats:
    present: int = 0
    nan_count: int = 0
    count: int = 0
    mean: float = 0.0
    squared_deviations: float = 0.0
    minimum: float = math.inf
    maximum: float = -math.inf

    def add(self, cell: str) -> bool:
        value = cell.strip().lower()
        if value in _MISSING:
            self.nan_count += 1
            return False
        try:
            number = float(value)
        except ValueError:
            self.present += 1
            return False
        if math.isnan(number):
            self.nan_count += 1
            return False
        self.present += 1
        if math.isinf(number):
            return True
        self.count += 1
        delta = number - self.mean
        self.mean += delta / self.count
        self.squared_deviations += delta * (number - self.mean)
        self.minimum = min(number, self.minimum)
        self.maximum = max(number, self.maximum)
        return False

    def public(self) -> dict:
        variance = (
            self.squared_deviations / (self.count - 1) if self.count > 1 else None
        )
        return {
            "count": self.count,
            "mean": self.mean if self.count and math.isfinite(self.mean) else None,
            "std": math.sqrt(max(0.0, variance))
            if variance is not None and math.isfinite(variance)
            else None,
            "min": self.minimum if self.count else None,
            "max": self.maximum if self.count else None,
            "nan_count": self.nan_count,
        }


def scan_table(
    stream: BinaryIO, suffix: str, columns: list[str] | None = None, limit: int = 0
) -> dict:
    text = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    try:
        reader = csv.reader(
            text, delimiter="\t" if suffix == ".tsv" else ",", strict=True
        )
        header = next(reader, [])
        if (
            not header
            or any(not name.strip() for name in header)
            or len(set(header)) != len(header)
        ):
            raise ValueError("table needs distinct, non-empty column headers")
        if columns is not None and any(name not in header for name in columns):
            raise ValueError("requested column is absent")
        indices = {
            name: header.index(name)
            for name in (header if columns is None else columns)
        }
        stats = [_ColumnStats() for _ in header]
        rows = []
        row_count = inf_count = 0
        for row in reader:
            if not row:
                continue
            if len(row) != len(header):
                raise ValueError("table row width differs from its header")
            row_count += 1
            inf_count += sum(column.add(cell) for column, cell in zip(stats, row))
            if len(rows) < limit:
                rows.append({name: row[index] for name, index in indices.items()})
        return {
            "row_count": row_count,
            "columns": header,
            "all_nan_columns": [
                name
                for name, col in zip(header, stats)
                if row_count and not col.present
            ],
            "inf_count": inf_count,
            "stats": {name: stats[index].public() for name, index in indices.items()},
            "rows": rows,
        }
    finally:
        text.detach()


def inspect_table_slice(
    workspace_dir: Path,
    rel_path: str,
    columns: list[str] | None = None,
    limit: int = 10,
) -> dict:
    if type(limit) is not int or not 0 <= limit <= 100:
        return {"error": "limit must be an integer from 0 to 100"}
    if columns is not None and (
        not isinstance(columns, list)
        or not all(isinstance(name, str) for name in columns)
    ):
        return {"error": "columns must be a list of names"}
    suffix = Path(rel_path).suffix.lower() if isinstance(rel_path, str) else ""
    if suffix not in {".csv", ".tsv"}:
        return {"error": "select a CSV or TSV workspace file"}
    try:
        with open_workspace_file(workspace_dir, rel_path) as stream:
            return scan_table(stream, suffix, columns, limit)
    except (OSError, RuntimeError, ValueError, csv.Error):
        return {"error": "could not read the requested workspace table and columns"}


def quote_pdf_page(workspace_dir: Path, rel_path: str, page: int) -> dict:
    if type(page) is not int or page < 1:
        return {"error": "page must be a positive 1-based integer"}
    if not isinstance(rel_path, str) or Path(rel_path).suffix.lower() != ".pdf":
        return {"error": "select a PDF workspace file"}
    try:
        with open_workspace_file(workspace_dir, rel_path) as stream:
            try:
                from pypdf import PdfReader
            except ImportError:
                return {
                    "error": "PDF text extraction requires pypdf",
                    "code": "pdf_reader_unavailable",
                }
            pages = PdfReader(stream).pages
            if page > len(pages):
                return {"error": "page is outside the document"}
            return {"page": page, "text": pages[page - 1].extract_text() or ""}
    except Exception:
        return {"error": "could not read the requested workspace PDF page"}


def read_docx_parts(
    stream: BinaryIO, *, main_only: bool = False
) -> Iterator[tuple[str, ET.Element]]:
    with ZipFile(stream) as doc:
        parts = _DOCUMENT_PARTS[:1] if main_only else _DOCUMENT_PARTS
        for part in parts:
            if part != _DOCUMENT_PARTS[0] and part not in doc.namelist():
                continue
            info = doc.getinfo(part)
            if info.file_size > 16 * 1024 * 1024:
                raise ValueError("Word XML exceeds size limit")
            xml = doc.read(info)
            # Reject declarations, including in UTF-16/32 Word documents.
            if b"<!DOCTYPE" in xml.replace(b"\x00", b""):
                raise ValueError("Word XML contains a document type declaration")
            yield part, ET.fromstring(xml)


def _word_namespace(root: ET.Element) -> str:
    namespace, separator, _ = root.tag.partition("}")
    if not separator or namespace + "}" not in {
        _WORD_NS,
        "{http://purl.oclc.org/ooxml/wordprocessingml/main}",
    }:
        raise ValueError("invalid Word XML namespace")
    return namespace + "}"


@dataclass
class _Field:
    paragraph: int
    instruction: str = ""
    separated: bool = False


def _is_citation_instruction(instruction: str) -> bool:
    """True for any supported Word citation field (Zotero/Mendeley/EndNote/Word)."""
    return bool(
        _CITATION_FIELD.search(instruction)
        or _EN_CITE_FIELD.search(instruction)
        or _WORD_CITATION_FIELD.search(instruction)
    )


def docx_fields(root: ET.Element) -> tuple[Counter[int], int]:
    """Scan complex fields across paragraphs and validate their citation data.

    Three families are recognized: Zotero/Mendeley CSL JSON, EndNote
    ``ADDIN EN.CITE`` XML, and Word's built-in ``CITATION`` fields. Each
    increments the paragraph's citation count; malformed instructions and
    unbalanced begin/separate/end structure are reported as problems.
    """
    word = _word_namespace(root)
    fields: list[_Field] = []
    counts: Counter[int] = Counter()
    problems = 0
    paragraph = -1

    def check(field: _Field) -> int:
        instruction = field.instruction
        zotero = _CITATION_FIELD.search(instruction)
        endnote = _EN_CITE_FIELD.search(instruction)
        builtin = _WORD_CITATION_FIELD.search(instruction)
        if zotero is None and endnote is None and builtin is None:
            return 0
        counts[field.paragraph] += 1
        if zotero is not None:
            try:
                payload = json.loads(instruction[zotero.end() :].strip())
            except (ValueError, RecursionError):
                return 1
            items = payload.get("citationItems") if isinstance(payload, dict) else None
            return int(
                not isinstance(items, list)
                or not items
                or not all(isinstance(item, dict) for item in items)
            )
        if endnote is not None:
            try:
                element = ET.fromstring(instruction[endnote.end() :].strip())
            except ET.ParseError:
                return 1
            return int(
                not any(
                    str(node.tag).rsplit("}", 1)[-1] == "Cite"
                    for node in element.iter()
                )
            )
        # Word's built-in citation field: valid once its structure is balanced.
        return int(not field.separated)

    for element in root.iter():
        if element.tag == word + "p":
            paragraph += 1
        elif element.tag == word + "fldSimple":
            problems += check(_Field(paragraph, element.get(word + "instr", "")))
        elif element.tag == word + "instrText":
            if fields and not fields[-1].separated:
                fields[-1].instruction += element.text or ""
            elif _is_citation_instruction(element.text or ""):
                problems += 1
        elif element.tag == word + "fldChar":
            kind = element.get(word + "fldCharType")
            if kind == "begin":
                fields.append(_Field(paragraph))
            elif kind == "separate" and fields and not fields[-1].separated:
                fields[-1].separated = True
            elif kind == "end" and fields:
                field = fields.pop()
                problems += check(field)
                if _is_citation_instruction(field.instruction) and not field.separated:
                    problems += 1
            else:
                problems += 1
    return counts, problems + len(fields)


def read_docx_paragraph(
    workspace_dir: Path, rel_path: str, paragraph_index: int
) -> dict:
    if type(paragraph_index) is not int or paragraph_index < 0:
        return {"error": "paragraph_index must be a nonnegative 0-based integer"}
    if not isinstance(rel_path, str) or Path(rel_path).suffix.lower() != ".docx":
        return {"error": "select a DOCX workspace file"}
    try:
        with open_workspace_file(workspace_dir, rel_path) as stream:
            _, root = next(read_docx_parts(stream, main_only=True))
        word = _word_namespace(root)
        paragraphs = list(root.iter(word + "p"))
        if paragraph_index >= len(paragraphs):
            return {"error": "paragraph is outside the document"}
        counts, _ = docx_fields(root)
        paragraph = paragraphs[paragraph_index]
        pieces = []
        for element in paragraph.iter():
            if element.tag == word + "t":
                pieces.append(element.text or "")
            elif element.tag == word + "tab":
                pieces.append("\t")
            elif element.tag in {word + "br", word + "cr"}:
                pieces.append("\n")
        return {
            "paragraph_index": paragraph_index,
            "text": "".join(pieces),
            # Kept for older callers; ``citation_field_count`` is the generic
            # name now that EndNote and Word fields are also counted.
            "zotero_field_count": counts[paragraph_index],
            "citation_field_count": counts[paragraph_index],
        }
    except (BadZipFile, ET.ParseError, KeyError, OSError, RuntimeError, ValueError):
        return {"error": "could not read the requested workspace Word paragraph"}
