"""Read a table, PDF page, Word paragraph, slide, or cell within a workspace."""

from __future__ import annotations

import codecs
import csv
import io
import json
import math
import os
import posixpath
import re
import stat
import zlib
from collections import Counter
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Iterator
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DOCUMENT_PARTS = ("word/document.xml", "word/footnotes.xml", "word/endnotes.xml")
# Office Open XML parts share one format: a zip of XML documents. Every reader
# below caps the declared uncompressed size and refuses a document type
# declaration, so a crafted deck or workbook cannot expand without bound or
# resolve an external entity.
_OOXML_PART_LIMIT = 16 * 1024 * 1024
_PRESENTATION_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_SPREADSHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_OFFICE_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PACKAGE_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_SLIDE_PART = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_WORKSHEET_PART = re.compile(r"^xl/worksheets/sheet(\d+)\.xml$")
_CELL_REF = re.compile(r"^([A-Z]{1,3})(\d{1,7})$")
_SLIDE_TEXT_LIMIT = 20_000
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


def read_text_excerpt(
    workspace_dir: Path, rel_path: str, start_line: int = 1, end_line: int = 160
) -> dict:
    """Return a bounded, 1-based line range from a UTF-8 workspace file."""
    if type(start_line) is not int or type(end_line) is not int:
        raise ValueError("line numbers must be integers")
    if start_line < 1 or end_line < start_line:
        raise ValueError("expected an ordered, positive line range")

    line_limit = min(end_line, start_line + 199)
    budget = 8000
    parts: list[str] = []
    last_returned = 0
    chars_truncated = False
    total_lines = 0
    line_number = 1
    try:
        with open_workspace_file(workspace_dir, rel_path) as stream:
            with io.TextIOWrapper(stream, encoding="utf-8", errors="replace") as text:
                # A single line can exceed the entire excerpt budget.
                while chunk := text.readline(8192):
                    total_lines = line_number
                    if start_line <= line_number <= line_limit and not chars_truncated:
                        part = chunk[:budget]
                        if part:
                            parts.append(part)
                            last_returned = line_number
                            budget -= len(part)
                        chars_truncated = len(part) < len(chunk)
                    if chunk.endswith("\n"):
                        line_number += 1
    except (OSError, RuntimeError) as exc:
        raise ValueError("could not read the requested workspace file") from exc

    return {
        "path": rel_path,
        "total_lines": total_lines,
        "start_line": start_line,
        "end_line": last_returned,
        "truncated": chars_truncated or (
            start_line <= total_lines and last_returned < min(end_line, total_lines)
        ),
        "text": "".join(parts),
    }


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


def _table_encoding(stream: BinaryIO) -> str:
    """UTF-8 unless the bytes say otherwise, as Excel saves GB18030 or UTF-16."""
    start = stream.tell()
    try:
        if stream.read(2) in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
            return "utf-16"
        stream.seek(start)
        decoder = codecs.getincrementaldecoder("utf-8")()
        while block := stream.read(1024 * 1024):
            decoder.decode(block)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return "gb18030"
    finally:
        stream.seek(start)
    return "utf-8-sig"


def _table_delimiter(text: io.TextIOWrapper, suffix: str) -> str:
    """Comma, or the semicolon Excel writes where the comma is the decimal mark."""
    if suffix == ".tsv":
        return "\t"
    first = text.readline()
    text.seek(0)
    if "," in first:
        return ","
    return next((mark for mark in (";", "\t") if mark in first), ",")


def scan_table(
    stream: BinaryIO, suffix: str, columns: list[str] | None = None, limit: int = 0
) -> dict:
    text = io.TextIOWrapper(stream, encoding=_table_encoding(stream), newline="")
    try:
        reader = csv.reader(
            text, delimiter=_table_delimiter(text, suffix), strict=True
        )
        header = next(reader, [])
        first_row = next((row for row in reader if row), None)
        # The row names pandas `to_csv` and R `write.csv` save by default have an
        # empty header; R `write.table` leaves that header cell out.
        if header and first_row is not None and len(first_row) == len(header) + 1:
            header = ["", *header]
        if len(header) > 1 and not header[0].strip():
            name = "Unnamed: 0"  # The name pandas gives it on reading.
            while name in header:
                name += ".1"
            header[0] = name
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
        for row in chain([first_row or []], reader):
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


def _read_ooxml_part(doc: ZipFile, part: str) -> ET.Element:
    """Parse one OOXML part after a bounded, declaration-free read."""
    info = doc.getinfo(part)
    if info.file_size > _OOXML_PART_LIMIT:
        raise ValueError("Office XML exceeds size limit")
    try:
        xml = doc.read(info)
    except (zlib.error, EOFError, BadZipFile, RuntimeError, OSError) as exc:
        raise ValueError("Office XML part could not be decompressed") from exc
    # Reject declarations, including in UTF-16/32 documents.
    if b"<!DOCTYPE" in xml.replace(b"\x00", b""):
        raise ValueError("Office XML contains a document type declaration")
    try:
        return ET.fromstring(xml)
    except (ET.ParseError, LookupError) as exc:
        raise ValueError("Office XML could not be parsed") from exc


def read_docx_parts(
    stream: BinaryIO, *, main_only: bool = False
) -> Iterator[tuple[str, ET.Element]]:
    with ZipFile(stream) as doc:
        parts = _DOCUMENT_PARTS[:1] if main_only else _DOCUMENT_PARTS
        names = set(doc.namelist())
        for part in parts:
            if part != _DOCUMENT_PARTS[0] and part not in names:
                continue
            yield part, _read_ooxml_part(doc, part)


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


def docx_paragraph_texts(stream: BinaryIO) -> list[str]:
    """Paragraph text of the main Word part, in document order."""
    _, root = next(read_docx_parts(stream, main_only=True))
    word = _word_namespace(root)
    return [
        "".join(node.text or "" for node in paragraph.iter(word + "t"))
        for paragraph in root.iter(word + "p")
    ]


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


def _slide_parts(doc: ZipFile) -> list[tuple[int, str]]:
    parts = []
    for name in doc.namelist():
        match = _SLIDE_PART.match(name)
        if match:
            parts.append((int(match.group(1)), name))
    return sorted(parts)


def _slide_text(root: ET.Element) -> str:
    """Paragraph text of one slide, joining runs so a split placeholder survives."""
    paragraphs = []
    for paragraph in root.iter(_DRAWING_NS + "p"):
        paragraphs.append(
            "".join(run.text or "" for run in paragraph.iter(_DRAWING_NS + "t"))
        )
    return "\n".join(paragraphs)


def extract_pptx_slides(stream: BinaryIO, *, max_slides: int = 100) -> dict:
    """Bounded, read-only text of each slide, in numeric slide order."""
    if type(max_slides) is not int or max_slides < 1:
        raise ValueError("max_slides must be a positive integer")
    slides = []
    partial = False
    with ZipFile(stream) as doc:
        parts = _slide_parts(doc)
        for number, name in parts[:max_slides]:
            text = _slide_text(_read_ooxml_part(doc, name))
            truncated = len(text) > _SLIDE_TEXT_LIMIT
            if truncated:
                text = text[:_SLIDE_TEXT_LIMIT]
                partial = True
            slides.append({"slide": number, "text": text, "truncated": truncated})
        if len(parts) > max_slides:
            partial = True
    return {
        "slide_count": len(parts),
        "slides_read": len(slides),
        "slides": slides,
        "partial_check": partial,
        "truncated": len(parts) > len(slides),
    }


def inspect_pptx_slide(workspace_dir: Path, rel_path: str, slide: int = 1) -> dict:
    if type(slide) is not int or slide < 1:
        return {"error": "slide must be a positive 1-based integer"}
    if not isinstance(rel_path, str) or Path(rel_path).suffix.lower() != ".pptx":
        return {"error": "select a PPTX workspace file"}
    try:
        with open_workspace_file(workspace_dir, rel_path) as stream:
            with ZipFile(stream) as doc:
                parts = dict(_slide_parts(doc))
                count = len(parts)
                if slide not in parts:
                    return {"error": "slide is outside the presentation"}
                text = _slide_text(_read_ooxml_part(doc, parts[slide]))
        truncated = len(text) > _SLIDE_TEXT_LIMIT
        return {
            "slide": slide,
            "slide_count": count,
            "text": text[:_SLIDE_TEXT_LIMIT],
            "truncated": truncated,
        }
    except (BadZipFile, ET.ParseError, KeyError, OSError, RuntimeError, ValueError):
        return {"error": "could not read the requested workspace slide"}


def _xlsx_sheet_targets(doc: ZipFile) -> list[tuple[str, str]]:
    """(name, worksheet part) for each workbook sheet, in workbook order."""
    names = set(doc.namelist())
    targets: dict[str, str] = {}
    if "xl/_rels/workbook.xml.rels" in names:
        rels = _read_ooxml_part(doc, "xl/_rels/workbook.xml.rels")
        for rel in rels.iter(_PACKAGE_REL_NS + "Relationship"):
            target = (rel.get("Target") or "").lstrip("/")
            if not target:
                continue
            part = target if target.startswith("xl/") else posixpath.normpath("xl/" + target)
            targets[rel.get("Id") or ""] = part
    sheets = []
    if "xl/workbook.xml" in names:
        workbook = _read_ooxml_part(doc, "xl/workbook.xml")
        seen = set()
        for index, sheet in enumerate(workbook.iter(_SPREADSHEET_NS + "sheet"), start=1):
            part = targets.get(sheet.get(_OFFICE_REL_NS + "id") or "")
            if part is None or part not in names:
                part = f"xl/worksheets/sheet{index}.xml"
            if part not in names or part in seen:
                continue
            seen.add(part)
            sheets.append((sheet.get("name") or f"Sheet{index}", part))
    if not sheets:
        # No usable workbook metadata: fall back to numeric part order.
        for name in sorted(
            (n for n in names if _WORKSHEET_PART.match(n)),
            key=lambda n: int(_WORKSHEET_PART.match(n).group(1)),
        ):
            sheets.append((Path(name).stem, name))
    return sheets


def _xlsx_shared_strings(doc: ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in doc.namelist():
        return []
    root = _read_ooxml_part(doc, "xl/sharedStrings.xml")
    strings = []
    for item in root.iter(_SPREADSHEET_NS + "si"):
        strings.append("".join(node.text or "" for node in item.iter(_SPREADSHEET_NS + "t")))
    return strings


def _column_index(letters: str) -> int:
    value = 0
    for char in letters:
        value = value * 26 + (ord(char) - 64)
    return value


def _xlsx_cells(root: ET.Element, shared: list[str], limit: int) -> dict:
    """Count the whole sheet but keep text for at most ``limit`` non-empty cells."""
    cells: list[dict] = []
    rows = 0
    row_number = 0
    columns = 0
    populated = 0
    numeric = 0
    truncated = False
    for row in root.iter(_SPREADSHEET_NS + "row"):
        rows += 1
        try:
            row_number = int(row.get("r") or row_number + 1)
        except ValueError:
            row_number += 1
        for cell in row.iter(_SPREADSHEET_NS + "c"):
            populated += 1
            reference = cell.get("r") or ""
            match = _CELL_REF.match(reference)
            if match:
                columns = max(columns, _column_index(match.group(1)))
            kind = cell.get("t")
            value = cell.find(_SPREADSHEET_NS + "v")
            if kind == "inlineStr":
                text = "".join(
                    node.text or "" for node in cell.iter(_SPREADSHEET_NS + "t")
                )
            elif value is None or value.text is None:
                text = ""
            elif kind == "s":
                try:
                    text = shared[int(value.text)]
                except (ValueError, IndexError):
                    text = ""
            else:
                text = value.text
            if kind == "n" or (kind is None and text and _is_number(text)):
                numeric += 1
            if not text.strip():
                continue
            if len(cells) >= limit:
                truncated = True
                continue
            cells.append(
                {
                    "ref": reference,
                    "row": row_number,
                    "column": match.group(1) if match else "",
                    "text": text,
                }
            )
    return {
        "rows": rows,
        "columns": columns,
        "populated_cells": populated,
        "numeric_cells": numeric,
        "cells": cells,
        "cells_truncated": truncated,
    }


def _is_number(value: str) -> bool:
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


def extract_xlsx_sheets(
    stream: BinaryIO,
    *,
    max_sheets: int = 32,
    max_cells_per_sheet: int = 5000,
) -> dict:
    """Bounded, read-only workbook summary: names, shape, and cell text."""
    for value, name in (
        (max_sheets, "max_sheets"),
        (max_cells_per_sheet, "max_cells_per_sheet"),
    ):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    sheets = []
    partial = False
    with ZipFile(stream) as doc:
        targets = _xlsx_sheet_targets(doc)
        shared = _xlsx_shared_strings(doc)
        for name, part in targets[:max_sheets]:
            summary = _xlsx_cells(
                _read_ooxml_part(doc, part), shared, max_cells_per_sheet
            )
            partial = partial or summary["cells_truncated"]
            sheets.append(
                {
                    "name": name,
                    "part": part,
                    **summary,
                    "partial_check": summary["cells_truncated"],
                }
            )
        if len(targets) > max_sheets:
            partial = True
    return {
        "sheet_count": len(targets),
        "sheets_read": len(sheets),
        "sheets": sheets,
        "partial_check": partial,
        "truncated": len(targets) > len(sheets),
    }


def inspect_xlsx_sheet(
    workspace_dir: Path, rel_path: str, sheet: str | int | None = None
) -> dict:
    if sheet is not None and not isinstance(sheet, (str, int)):
        return {"error": "sheet must be a name or a 1-based index"}
    if isinstance(sheet, bool) or (isinstance(sheet, int) and sheet < 1):
        return {"error": "sheet must be a name or a 1-based index"}
    if not isinstance(rel_path, str) or Path(rel_path).suffix.lower() != ".xlsx":
        return {"error": "select an XLSX workspace file"}
    try:
        with open_workspace_file(workspace_dir, rel_path) as stream:
            with ZipFile(stream) as doc:
                targets = _xlsx_sheet_targets(doc)
                if not targets:
                    return {"error": "the workbook contains no worksheets"}
                if sheet is None:
                    index = 0
                elif isinstance(sheet, int):
                    index = sheet - 1
                    if index >= len(targets):
                        return {"error": "sheet is outside the workbook"}
                else:
                    index = next(
                        (i for i, (name, _) in enumerate(targets) if name == sheet), -1
                    )
                    if index < 0:
                        return {"error": "sheet is outside the workbook"}
                name, part = targets[index]
                summary = _xlsx_cells(
                    _read_ooxml_part(doc, part),
                    _xlsx_shared_strings(doc),
                    5000,
                )
        return {
            "sheet": name,
            "sheet_index": index + 1,
            "sheet_count": len(targets),
            "part": part,
            "truncated": summary["cells_truncated"],
            **summary,
        }
    except (BadZipFile, ET.ParseError, KeyError, OSError, RuntimeError, ValueError):
        return {"error": "could not read the requested worksheet"}
