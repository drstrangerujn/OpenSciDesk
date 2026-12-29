"""Offline BibTeX/RIS parsing, auditing, cross-checking, and deduplication.

The parser is a linear-time, standard-library-only state machine.  It does not
depend on third-party bibliography packages and is safe to import in isolated
``python -I -S`` environments.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from typing import Any, Iterable

__all__ = [
    "parse_bibtex",
    "parse_ris",
    "extract_manuscript_citations",
    "audit_bibliography",
    "deduplicate_entries",
]


_BIB_BARE_STOP = " \t\r\n\f\v,=#{}()\""
_DOI_PREFIX = re.compile(
    r"^\s*(?:(?:https?://(?:dx\.)?doi\.org/|doi:)\s*)+",
    re.IGNORECASE,
)
_DOI_VALID = re.compile(r"^10\.\d{4,}/\S+$")
_YEAR_VALID = re.compile(r"^\d{4}$")
_PLACEHOLDER = re.compile(
    r"(?<![A-Za-z0-9])(?:TBD|XXXX)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9./])0000(?![A-Za-z0-9./])"
    r"|\?\?\?",
    re.IGNORECASE,
)
# "todo" is a Spanish and Portuguese word, so it only counts alone or in the
# capitals of a note, and not in a title that is all capitals.
_TODO_WORD = re.compile(r"(?<!\w)TODO(?!\w)(\s?[:.,;}\])-])?")
_NON_WORD = re.compile(r"[^\w\s]+", re.UNICODE)
_WHITESPACE = re.compile(r"\s+")
# The hyphen of a tag line is set off by white space; "ER-positive" is prose.
_RIS_LINE = re.compile(r"^\s*([A-Z][A-Z0-9])\s+-(?:\s(.*))?$")
_RIS_BOOK_PARTS = frozenset({"CONF", "CPAPER", "CHAP"})

_LATEX_CITE_ARGS = (
    # Bounded, so an unclosed "[" cannot rescan the rest of the file.
    r"(?:\s*\[[^\]]{0,2000}\]){0,2}\s*\{([^{}]*)\}"
)
_LATEX_CITE = re.compile(
    r"\\((?:foot|footfull|full|super|[Pp]aren|[Tt]ext|[Aa]uto|[Ss]mart|short|no)?"
    r"[Cc]ite(?:al[pt]|author|date|num|title|url|yearpar|year|p|t)?(s?))\*?"
    + _LATEX_CITE_ARGS
)
_LATEX_CITE_MORE = re.compile(_LATEX_CITE_ARGS)
_LATEX_SOURCE = re.compile(
    r"\\(?:documentclass|usepackage|begin\s*\{document\}|chapter|section|bibliography)\b"
)
_LATEX_COMMENT = re.compile(r"(?<!\\)((?:\\\\)*)%.*")
_COMMENT_LINE = re.compile(r"^[ \t]*%.*", re.MULTILINE)
_LATEX_SINGLE_QUOTE = re.compile(r"`[^`'\n(){}=\\]{1,200}'(?!\w)")
_CITE_KEY = r"([A-Za-z0-9_][A-Za-z0-9_.:+/-]*)"
# "user@example.org" and LaTeX's "\@ifnextchar" are not citations.
_PANDOC_KEY = re.compile(r"(?<![\w.+\-/@\\])-?@(?:" + _CITE_KEY + r"|\{([^{}\s][^{}]*)\})")
# pandoc-crossref (@fig:x) and Quarto (@fig-x) labels.
_CROSS_REFERENCE = re.compile(r"(?:fig|tbl|eq|sec|lst|thm|lem|cor|def|exm)[:-]", re.I)
_BACKTICKS = re.compile(r"`+")
_PARAGRAPH_END = re.compile(r"\n[ \t]*\n")
_FENCE_START = re.compile(r"(`{3,}|~{3,})")

_UNIVERSAL_REQUIRED = ("title", "author", "year")
# BibLaTeX spellings of the classic BibTeX field names.
_FIELD_ALIASES = {"journal": "journaltitle", "year": "date"}
_RECORD_IDS = frozenset({"id", "an", "sp", "ep"})  # RIS bookkeeping of one record
_EDITED_TYPES = frozenset({"book", "collection", "proceedings", "mvbook", "edbook"})
_TYPE_REQUIRED: dict[str, tuple[str, ...]] = {
    "article": ("journal",),
    "jour": ("journal",),
    "inproceedings": ("booktitle",),
    "conf": ("booktitle",),
    "book": ("publisher",),
}


class _Scanner:
    """Character scanner that tracks 1-indexed line numbers."""

    __slots__ = ("text", "length", "pos", "line", "unbalanced_quotes")

    def __init__(self, text: str) -> None:
        self.text = text
        self.length = len(text)
        self.pos = 0
        self.line = 1
        self.unbalanced_quotes = False

    def peek(self) -> str:
        if self.pos >= self.length:
            return ""
        return self.text[self.pos]

    def advance(self) -> str:
        if self.pos >= self.length:
            return ""
        ch = self.text[self.pos]
        self.pos += 1
        if ch == "\n":
            self.line += 1
        return ch

    def skip_ws(self) -> None:
        while self.pos < self.length and self.text[self.pos] in " \t\r\n\f\v":
            self.advance()

    def skip_inline_ws(self) -> None:
        while self.pos < self.length and self.text[self.pos] in " \t\r\f\v":
            self.advance()

    def skip_line(self) -> None:
        while self.pos < self.length:
            if self.advance() == "\n":
                break

    def read_bare(self) -> str:
        out: list[str] = []
        while self.pos < self.length:
            ch = self.text[self.pos]
            if ch in _BIB_BARE_STOP:
                break
            out.append(self.advance())
        return "".join(out)

    def read_braced_content(self) -> str:
        # Consumes the opening '{' and matching closing '}', returning inner text.
        self.advance()
        depth = 1
        out: list[str] = []
        while self.pos < self.length:
            ch = self.advance()
            if ch == "\\":
                out.append(ch)
                if self.pos < self.length:
                    out.append(self.advance())
                continue
            if ch == "{":
                depth += 1
                out.append(ch)
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
                out.append(ch)
            else:
                out.append(ch)
        return "".join(out)

    def read_quoted(self) -> str:
        # Consumes the opening '"' and the matching one.  Inside braces a '"'
        # is ordinary text: "a {"}quoted{"} word".
        self.advance()
        out: list[str] = []
        depth = 0
        first_inner: tuple[int, int, int] | None = None
        while self.pos < self.length:
            ch = self.advance()
            if ch == "\\":
                out.append(ch)
                if self.pos < self.length:
                    out.append(self.advance())
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            elif ch == '"':
                if depth <= 0 or self.unbalanced_quotes:
                    return "".join(out)
                if first_inner is None:
                    first_inner = (self.pos, self.line, len(out))
            out.append(ch)
        if first_inner is not None:
            # A missing "}" must not swallow the rest of the file.  Remember
            # it, so a file full of them is still read in linear time.
            self.unbalanced_quotes = True
            self.pos, self.line, length = first_inner
            del out[length:]
        return "".join(out)

    def read_block_content(self, open_ch: str) -> str:
        if open_ch == "{":
            return self.read_braced_content()
        self.advance()
        depth = 1
        out: list[str] = []
        while self.pos < self.length:
            ch = self.advance()
            if ch == "\\":
                out.append(ch)
                if self.pos < self.length:
                    out.append(self.advance())
                continue
            if ch == '"':
                out.append(ch)
                while self.pos < self.length:
                    inner = self.advance()
                    out.append(inner)
                    if inner == "\\":
                        if self.pos < self.length:
                            out.append(self.advance())
                        continue
                    if inner == '"':
                        break
                continue
            if ch == "{":
                out.append(ch)
                brace_depth = 1
                while self.pos < self.length and brace_depth:
                    inner = self.advance()
                    out.append(inner)
                    if inner == "\\":
                        if self.pos < self.length:
                            out.append(self.advance())
                        continue
                    if inner == "{":
                        brace_depth += 1
                    elif inner == "}":
                        brace_depth -= 1
                continue
            if ch == "(":
                depth += 1
                out.append(ch)
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
                out.append(ch)
            else:
                out.append(ch)
        return "".join(out)

    def skip_block(self, open_ch: str) -> None:
        self.read_block_content(open_ch)


def _parse_bib_value(scanner: _Scanner, macros: dict[str, str]) -> str:
    parts: list[str] = []
    while True:
        scanner.skip_ws()
        ch = scanner.peek()
        if ch == "{":
            parts.append(scanner.read_braced_content())
        elif ch == '"':
            parts.append(scanner.read_quoted())
        elif ch and ch not in ",}#)=":
            token = scanner.read_bare()
            if not token:
                break
            parts.append(macros.get(token.lower(), token))
        else:
            break
        scanner.skip_ws()
        if scanner.peek() == "#":
            scanner.advance()
            continue
        break
    return "".join(parts)


def parse_bibtex(text: str) -> list[dict[str, Any]]:
    """Parse BibTeX entries with a linear-time brace-depth state machine."""
    if not isinstance(text, str):
        text = str(text)
    scanner = _Scanner(text)
    entries: list[dict[str, Any]] = []
    macros: dict[str, str] = {}

    while scanner.pos < scanner.length:
        if scanner.advance() != "@":
            continue
        start_line = scanner.line
        scanner.skip_ws()
        type_chars: list[str] = []
        while True:
            ch = scanner.peek()
            if not ch or not (ch.isalnum() or ch in "-_"):
                break
            type_chars.append(scanner.advance())
        entry_type = "".join(type_chars).lower()
        if not entry_type:
            continue

        if entry_type in ("comment", "preamble"):
            scanner.skip_inline_ws()
            if scanner.peek() in ("{", "("):
                scanner.skip_block(scanner.peek())
            else:
                scanner.skip_line()
            continue

        if entry_type == "string":
            scanner.skip_ws()
            if scanner.peek() in ("{", "("):
                content = scanner.read_block_content(scanner.peek())
                if "=" in content:
                    name, _, raw_value = content.partition("=")
                    name = name.strip().lower()
                    if name:
                        sub = _Scanner(raw_value)
                        macros[name] = _parse_bib_value(sub, macros)
            else:
                scanner.skip_line()
            continue

        scanner.skip_ws()
        open_ch = scanner.peek()
        if open_ch not in ("{", "("):
            if open_ch != "@":  # else the next entry starts right here
                scanner.skip_line()
            continue
        scanner.advance()
        close_ch = "}" if open_ch == "{" else ")"

        scanner.skip_ws()
        key_chars: list[str] = []
        while scanner.pos < scanner.length:
            ch = scanner.peek()
            if ch in (",", close_ch, "@"):
                break
            key_chars.append(scanner.advance())
        citekey = "".join(key_chars).strip()
        fields: dict[str, str] = {}

        ch = scanner.peek()
        if ch == ",":
            scanner.advance()
        elif ch == close_ch:
            scanner.advance()
            entries.append(
                {
                    "format": "bibtex",
                    "entry_type": entry_type,
                    "citekey": citekey,
                    "fields": fields,
                    "line": start_line,
                }
            )
            continue
        else:
            entries.append(
                {
                    "format": "bibtex",
                    "entry_type": entry_type,
                    "citekey": citekey,
                    "fields": fields,
                    "line": start_line,
                }
            )
            continue

        while scanner.pos < scanner.length:
            scanner.skip_ws()
            while scanner.peek() == ",":
                scanner.advance()
                scanner.skip_ws()
            ch = scanner.peek()
            if not ch:
                break
            if ch == close_ch:
                scanner.advance()
                break
            if ch == "@":
                break

            name_chars: list[str] = []
            while scanner.pos < scanner.length:
                ch = scanner.peek()
                if not ch or ch in "=, \t\r\n\f\v" or ch == close_ch or ch == "@":
                    break
                name_chars.append(scanner.advance())
            name = "".join(name_chars).strip().lower()
            scanner.skip_ws()
            ch = scanner.peek()
            if ch != "=":
                if ch == close_ch:
                    scanner.advance()
                    break
                if ch == ",":
                    scanner.advance()
                    continue
                if ch == "@" or not ch:
                    break
                if not name:
                    scanner.advance()
                    continue
                while scanner.pos < scanner.length and scanner.peek() not in (
                    ",",
                    close_ch,
                    "@",
                ):
                    scanner.advance()
                continue

            scanner.advance()
            value = _parse_bib_value(scanner, macros).strip()
            if name:
                fields[name] = value

            scanner.skip_ws()
            ch = scanner.peek()
            if ch == ",":
                scanner.advance()
                continue
            if ch == close_ch:
                scanner.advance()
                break
            if not ch or ch == "@":
                break
            while scanner.pos < scanner.length and scanner.peek() not in (
                ",",
                close_ch,
                "@",
            ):
                scanner.advance()
            if scanner.peek() == ",":
                scanner.advance()

        entries.append(
            {
                "format": "bibtex",
                "entry_type": entry_type,
                "citekey": citekey,
                "fields": fields,
                "line": start_line,
            }
        )

    return entries


def _extract_year(value: str) -> str:
    match = re.search(r"\d{4}", value)
    if match:
        return match.group(0)
    return value.strip()


def _generated_citekey(
    generated: dict[str, dict[str, str]], base: str, title: str
) -> str:
    """Name an RIS record that has no ID of its own.

    Two Smith 2020 papers are two papers: only a repeated title may reuse the
    first key.  Later ones become ``smith2020-2``, ``smith2020-3``, ...
    """
    known = generated.setdefault(base, {})
    # An untitled record cannot be recognised as a repeat.
    identity = _normalize_title(title) or f"\0{len(known)}"
    if identity not in known:
        known[identity] = f"{base}-{len(known) + 1}" if known else base
    return known[identity]


def parse_ris(text: str) -> list[dict[str, Any]]:
    """Parse RIS records into normalized bibliography entries."""
    if not isinstance(text, str):
        text = str(text)
    if text.startswith("\ufeff"):
        text = text[1:]

    entries: list[dict[str, Any]] = []
    # Generated "surname+year" keys: base -> {normalized title: citekey}.
    generated: dict[str, dict[str, str]] = {}
    current_type = ""
    start_line = 0
    fields: dict[str, str] = {}
    authors: list[str] = []
    start_page = ""
    end_page = ""

    def flush() -> None:
        nonlocal current_type, start_line, fields, authors, start_page, end_page
        if not current_type and not fields and not authors:
            return
        record = dict(fields)
        if current_type.upper() in _RIS_BOOK_PARTS and "journal" in record:
            record.setdefault("booktitle", record["journal"])
        if "booktitle" in record:  # BT is the title of a whole book
            record.setdefault("title", record["booktitle"])
        if authors:
            record["author"] = " and ".join(authors)
        if start_page:
            record["sp"] = start_page
        if end_page:
            record["ep"] = end_page
        if start_page and end_page:
            record["pages"] = f"{start_page}-{end_page}"
        elif start_page:
            record["pages"] = start_page
        elif end_page:
            record["pages"] = end_page
        citekey = record.get("id") or record.get("an") or ""
        if not citekey:
            surname = ""
            if authors:
                first = authors[0]
                if "," in first:
                    surname = first.split(",", 1)[0].strip()
                else:
                    parts = first.split()
                    surname = parts[-1] if parts else ""
            cleaned = re.sub(r"[^A-Za-z0-9_-]+", "", surname).lower()
            year = record.get("year", "")
            if cleaned or year:
                citekey = _generated_citekey(
                    generated, f"{cleaned}{year}", record.get("title", "")
                )
            else:
                citekey = f"ris-{len(entries) + 1}"
        entries.append(
            {
                "format": "ris",
                "entry_type": current_type.lower(),
                "citekey": citekey,
                "fields": record,
                "line": start_line,
            }
        )
        current_type = ""
        start_line = 0
        fields = {}
        authors = []
        start_page = ""
        end_page = ""

    wrapped = ""  # field that an untagged continuation line belongs to
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\r")
        match = _RIS_LINE.match(line)
        if not match:
            if wrapped in fields and line.strip():
                fields[wrapped] += " " + line.strip()
            continue
        tag, value = match.group(1), (match.group(2) or "").strip()
        wrapped = {"TI": "title", "T1": "title", "AB": "ab", "N2": "n2"}.get(tag, "")

        if tag == "TY":
            if current_type or fields or authors:
                flush()
            current_type = value
            start_line = line_number
            continue
        if not current_type and not fields and not authors:
            continue
        if tag == "ER":
            flush()
            continue

        if tag in ("AU", "A1"):
            if value:
                authors.append(value)
        elif tag in ("TI", "T1"):
            if value:
                fields["title"] = value
        elif tag in ("JO", "T2", "JF"):
            if value:
                fields["journal"] = value
        elif tag in ("PY", "Y1"):
            if value:
                fields["year"] = _extract_year(value)
        elif tag == "PB":
            if value:
                fields["publisher"] = value
        elif tag == "BT":
            if value:
                fields["booktitle"] = value
        elif tag == "VL":
            if value:
                fields["volume"] = value
        elif tag == "IS":
            if value:
                fields["issue"] = value
        elif tag == "SP":
            if value:
                start_page = value
        elif tag == "EP":
            if value:
                end_page = value
        elif tag == "DO":
            if value:
                fields["doi"] = value
        elif tag == "AN":
            if value:
                fields["an"] = value
        elif tag == "ID":
            if value:
                fields["id"] = value
        elif value:
            fields.setdefault(tag.lower(), value)

    if current_type or fields or authors:
        flush()

    return entries


def _strip_code(text: str) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in lines:
        stripped = line.lstrip()
        if not in_fence:
            match = _FENCE_START.match(stripped)
            if match:
                in_fence = True
                marker = match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                if line.endswith("\n"):
                    out.append("\n")
                continue
            out.append(line)
        else:
            is_closer = stripped.startswith(fence_char * fence_len)
            if is_closer and stripped[len(fence_char * fence_len) :].strip(" \t\r\n") == "":
                in_fence = False
                fence_char = ""
                fence_len = 0
            if line.endswith("\n"):
                out.append("\n")
    cleaned = "".join(out)

    runs: dict[int, list[int]] = {}
    for run in _BACKTICKS.finditer(cleaned):
        runs.setdefault(run.end() - run.start(), []).append(run.start())
    paragraph_ends = [match.start() for match in _PARAGRAPH_END.finditer(cleaned)]

    result: list[str] = []
    index = 0
    for run in _BACKTICKS.finditer(cleaned):
        start, end = run.span()
        if start < index:
            continue
        size = end - start
        # A code span ends at the next run of exactly this length, in the same
        # paragraph; anything else is a literal backtick.
        starts = runs[size]
        following = bisect_right(starts, start)
        paragraph = bisect_right(paragraph_ends, start)
        if following == len(starts) or (
            paragraph < len(paragraph_ends)
            and starts[following] > paragraph_ends[paragraph]
        ):
            continue
        closing = starts[following]
        # ``LaTeX'' and `LaTeX' quotation marks are not code either.
        if size == 2 and cleaned.find("''", end, closing) != -1:
            continue
        if size == 1 and _LATEX_SINGLE_QUOTE.match(cleaned, start, closing):
            continue
        result.append(cleaned[index:start])
        result.append(" ")
        index = closing + size
    result.append(cleaned[index:])
    return "".join(result)


def _find_citations(text: str) -> tuple[list[str], bool]:
    """Return unique citekeys in first-seen order and whether all are cited."""
    cleaned = _strip_code(text)
    is_latex = _LATEX_SOURCE.search(cleaned) is not None
    # A bare "%" in Markdown is a percentage; a line of it is a comment anywhere.
    cleaned = (
        _LATEX_COMMENT.sub(r"\1", cleaned)
        if is_latex
        else _COMMENT_LINE.sub("", cleaned)
    )
    events: list[tuple[int, str]] = []
    cites_all = False

    for command in _LATEX_CITE.finditer(cleaned):
        match: re.Match[str] | None = command
        group = 3
        while match is not None:
            for raw_key in match.group(group).split(","):
                key = raw_key.strip()
                if key == "*":
                    cites_all = True  # \nocite{*}
                elif key:
                    events.append((match.start(group), key))
            if not command.group(2):
                break
            # \cites[1]{a}[2]{b} takes any number of keys.
            match = _LATEX_CITE_MORE.match(cleaned, match.end())
            group = 1

    if not is_latex:
        for found in _PANDOC_KEY.finditer(cleaned):
            key = found.group(2) or found.group(1).rstrip(".,;:")
            if key and not _CROSS_REFERENCE.match(key):
                events.append((found.start(), key))

    events.sort(key=lambda item: item[0])
    return list(dict.fromkeys(key for _, key in events)), cites_all


def extract_manuscript_citations(text: str) -> list[str]:
    """Extract unique LaTeX and Pandoc/Markdown citekeys in first-seen order."""
    return _find_citations(text if isinstance(text, str) else str(text))[0]


def _normalize_doi(value: str) -> str:
    return _DOI_PREFIX.sub("", value, count=1).strip().lower()


def _normalize_title(value: str) -> str:
    text = value.strip().lower()
    text = text.replace("{", "").replace("}", "")
    text = _NON_WORD.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()


def _field_text(fields: dict[str, Any], name: str) -> str:
    value = fields.get(name)
    if value is None:
        return ""
    return str(value).strip()


def _required_text(fields: dict[str, Any], entry_type: str, name: str) -> str:
    """Return a required field under its BibTeX or its BibLaTeX name."""
    value = _field_text(fields, name)
    if not value and name in _FIELD_ALIASES:
        value = _field_text(fields, _FIELD_ALIASES[name])
        if name == "year" and value:
            value = _extract_year(value)
    if not value and name == "author" and entry_type in _EDITED_TYPES:
        value = _field_text(fields, "editor")
    return value


def _entry_citekey(entry: dict[str, Any]) -> str:
    value = entry.get("citekey")
    if value is None:
        return ""
    return str(value)


def _entry_fields(entry: dict[str, Any]) -> dict[str, Any]:
    fields = entry.get("fields")
    if isinstance(fields, dict):
        return fields
    return {}


def _is_placeholder(text: str) -> bool:
    if _PLACEHOLDER.search(text) or text.strip(" \t\r\n{}[]().:!").lower() == "todo":
        return True
    notes = list(_TODO_WORD.finditer(text))
    return bool(notes) and (text != text.upper() or any(note.group(1) for note in notes))


def audit_bibliography(
    entries: Iterable[dict[str, Any]],
    *,
    manuscript_text: str | None = None,
) -> dict[str, Any]:
    """Audit bibliography entries and optionally cross-check a manuscript."""
    items = list(entries)
    duplicate_keys: list[str] = []
    duplicate_dois: list[str] = []
    duplicate_titles: list[str] = []
    missing_fields: list[dict[str, Any]] = []
    malformed_years: list[dict[str, Any]] = []
    malformed_dois: list[dict[str, Any]] = []
    placeholder_entries: list[dict[str, Any]] = []

    key_counts: dict[str, int] = {}
    doi_counts: dict[str, int] = {}
    title_year_counts: dict[tuple[str, str], int] = {}

    for entry in items:
        fields = _entry_fields(entry)
        citekey = _entry_citekey(entry)
        entry_type = str(entry.get("entry_type") or "").lower()
        line = entry.get("line")

        if citekey:
            key_counts[citekey] = key_counts.get(citekey, 0) + 1

        required = list(_UNIVERSAL_REQUIRED)
        required.extend(_TYPE_REQUIRED.get(entry_type, ()))
        missing = [
            name for name in required if not _required_text(fields, entry_type, name)
        ]
        if missing:
            missing_fields.append(
                {
                    "citekey": citekey,
                    "entry_type": entry_type,
                    "missing": missing,
                    "fields": missing,
                    "line": line,
                }
            )

        year = _required_text(fields, entry_type, "year").strip("{} ")
        if year:
            if not _YEAR_VALID.fullmatch(year) or not (1800 <= int(year) <= 2100):
                malformed_years.append(
                    {"citekey": citekey, "year": year, "value": year, "line": line}
                )

        doi_raw = _field_text(fields, "doi")
        if doi_raw:
            normalized_doi = _normalize_doi(doi_raw)
            doi_counts[normalized_doi] = doi_counts.get(normalized_doi, 0) + 1
            if not _DOI_VALID.fullmatch(normalized_doi):
                malformed_dois.append(
                    {
                        "citekey": citekey,
                        "doi": normalized_doi,
                        "value": normalized_doi,
                        "line": line,
                    }
                )

        title_raw = _field_text(fields, "title")
        title = _normalize_title(title_raw) if title_raw else ""
        if title:
            pair = (title, year)
            title_year_counts[pair] = title_year_counts.get(pair, 0) + 1

        for field_name, field_value in fields.items():
            if field_value is None:
                continue
            text_value = str(field_value)
            if _is_placeholder(text_value):
                placeholder_entries.append(
                    {
                        "citekey": citekey,
                        "field": field_name,
                        "value": text_value,
                        "line": line,
                    }
                )

    duplicate_keys = [key for key, count in key_counts.items() if count > 1]
    duplicate_dois = [doi for doi, count in doi_counts.items() if count > 1]
    seen_titles: set[str] = set()
    for (title, _year), count in title_year_counts.items():
        if count > 1 and title not in seen_titles:
            seen_titles.add(title)
            duplicate_titles.append(title)

    if manuscript_text is not None:
        cited, cites_all = _find_citations(str(manuscript_text))
        bib_keys: list[str] = []
        seen_keys: set[str] = set()
        for entry in items:
            key = _entry_citekey(entry)
            if key and key not in seen_keys:
                seen_keys.add(key)
                bib_keys.append(key)
        cited_set = set(cited)
        bib_set = set(bib_keys)
        missing_in_bib = [key for key in cited if key not in bib_set]
        uncited_in_manuscript = [
            key for key in bib_keys if key not in cited_set and not cites_all
        ]
    else:
        missing_in_bib = []
        uncited_in_manuscript = []

    ok = not any(
        (
            duplicate_keys,
            duplicate_dois,
            duplicate_titles,
            missing_fields,
            malformed_years,
            malformed_dois,
            placeholder_entries,
            missing_in_bib,
            uncited_in_manuscript,
        )
    )

    return {
        "total_entries": len(items),
        "duplicate_keys": duplicate_keys,
        "duplicate_dois": duplicate_dois,
        "duplicate_titles": duplicate_titles,
        "missing_fields": missing_fields,
        "malformed_years": malformed_years,
        "malformed_dois": malformed_dois,
        "placeholder_entries": placeholder_entries,
        "missing_in_bib": missing_in_bib,
        "uncited_in_manuscript": uncited_in_manuscript,
        "ok": ok,
    }


def _populated_count(entry: dict[str, Any]) -> int:
    fields = _entry_fields(entry)
    count = 0
    for value in fields.values():
        if value is not None and str(value).strip():
            count += 1
    return count


def _missing_fields_from(
    fields: dict[str, Any], donor: dict[str, Any]
) -> dict[str, Any]:
    """Usable fields of ``donor`` that ``fields`` lacks under either name."""

    def usable(source: dict[str, Any], name: str) -> bool:
        text = _field_text(source, name)
        return bool(text) and not _is_placeholder(text)

    other_name = {**_FIELD_ALIASES, **{v: k for k, v in _FIELD_ALIASES.items()}}
    return {
        name: value
        for name, value in donor.items()
        if name not in _RECORD_IDS
        and usable(donor, name)
        and not usable(fields, name)
        and not usable(fields, other_name.get(name, name))
        and (name != "doi" or _DOI_VALID.fullmatch(_normalize_doi(str(value))))
    }


def deduplicate_entries(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Remove entries that are provably the same work.

    Two entries are duplicates when they share a valid DOI, or when they share
    a citekey *and* nothing contradicts it: neither their DOIs nor their titles
    differ.  A citekey reused for two different works is an error to report
    (``audit_bibliography`` lists it), never a reason to delete one of them.

    Within each connected duplicate group the entry with the most populated
    fields is kept; ties are resolved by earliest input index.  Fields that
    only a removed entry has, such as the DOI, are copied into the kept one and
    listed in ``merged_fields``.  The input entries are not changed.
    """
    items = list(entries)
    parent = list(range(len(items)))
    dois: list[str] = []
    titles: list[str] = []
    for entry in items:
        fields = _entry_fields(entry)
        doi = _normalize_doi(_field_text(fields, "doi"))
        # "n/a", "-" and "TODO" are shared by unrelated entries.
        dois.append(doi if _DOI_VALID.fullmatch(doi) else "")
        titles.append(_normalize_title(_field_text(fields, "title")))
    component_doi = list(dois)

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        left_root = find(left)
        right_root = find(right)
        left_doi, right_doi = component_doi[left_root], component_doi[right_root]
        if left_root == right_root or (left_doi and right_doi and left_doi != right_doi):
            return
        parent[right_root] = left_root
        component_doi[left_root] = left_doi or right_doi

    doi_first: dict[str, int] = {}
    for index, doi in enumerate(dois):
        if doi:
            union(doi_first.setdefault(doi, index), index)

    # Same citekey and same title.  Entries with a DOI are compared with that
    # DOI's group first, so one without a DOI cannot bridge two different DOIs.
    same_title: dict[tuple[str, str], int] = {}
    key_first: dict[str, int] = {}
    for index, entry in enumerate(items):
        citekey = _entry_citekey(entry)
        if citekey and titles[index]:
            key_first.setdefault(citekey, index)
            union(same_title.setdefault((citekey, titles[index]), index), index)

    # An untitled stub contradicts nothing: fold it into its key's first entry.
    for index, entry in enumerate(items):
        citekey = _entry_citekey(entry)
        if citekey and not titles[index]:
            union(key_first.setdefault(citekey, index), index)

    components: dict[int, list[int]] = {}
    for index in range(len(items)):
        root = find(index)
        components.setdefault(root, []).append(index)

    keep_indices: set[int] = set()
    duplicate_groups: list[list[str]] = []
    completed: dict[int, dict[str, Any]] = {}
    merged_fields: list[dict[str, Any]] = []
    for indices in sorted(components.values(), key=lambda group: group[0]):
        if len(indices) == 1:
            keep_indices.add(indices[0])
            continue
        best = max(indices, key=lambda idx: (_populated_count(items[idx]), -idx))
        keep_indices.add(best)
        duplicate_groups.append([_entry_citekey(items[idx]) for idx in indices])
        fields = dict(_entry_fields(items[best]))
        added: dict[str, Any] = {}
        for idx in indices:
            if idx != best:
                extra = _missing_fields_from(fields, _entry_fields(items[idx]))
                fields.update(extra)
                added.update(extra)
        if added:
            completed[best] = {**items[best], "fields": fields}
            merged_fields.append(
                {"citekey": _entry_citekey(items[best]), "fields": sorted(added)}
            )

    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    for index, entry in enumerate(items):
        if index in keep_indices:
            kept.append(completed.get(index, entry))
        else:
            removed.append(entry)

    return {
        "kept": kept,
        "removed": removed,
        "duplicate_groups": duplicate_groups,
        "merged_fields": merged_fields,
    }
