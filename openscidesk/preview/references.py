"""Offline normalized bibliography records from BibTeX, RIS and MEDLINE NBIB."""

from __future__ import annotations

import re
from pathlib import Path

from openscidesk.connectors.crossref_retraction import normalize_doi

_URL = re.compile(r"(?:\b[a-z][a-z0-9+.-]{0,31}:)?//\S+|\bwww\.\S+", re.I)


def _clean(value):
    return " ".join(_URL.sub("", value[:4096]).split())


def _entry(citekey="", title="", authors=(), year="", journal="", doi="", pmid=""):
    doi = normalize_doi(doi).split(" [doi]", 1)[0]
    year_match = re.search(r"\b\d{4}(?=\b|\d{4}\b)", year)
    pm = re.fullmatch(r"(?:PMID\s*:\s*)?(\d{1,12})", pmid.strip(), re.I)
    return dict(
        citekey=_clean(citekey),
        title=_clean(title),
        authors=[_clean(a) for a in authors[:64]],
        year=year_match[0] if year_match else "",
        journal=_clean(journal),
        doi=_clean(doi)
        if re.fullmatch(r"10\.\d{1,9}/\S+", doi) and "://" not in doi
        else "",
        pmid=pm[1] if pm else "",
    )


_BIB_START = re.compile(r"@([a-z]+)\s*([({])", re.I)
_BIB_FIELD = re.compile(r"\s*(?:,\s*)?([\w-]+)\s*=\s*")


def _bib_records(text):
    pos = 0
    while start := _BIB_START.search(text, pos):
        open_char = start[2]
        close_char = ")" if open_char == "(" else "}"
        depth = 0
        quote = escaped = False
        for end in range(start.end(), len(text)):
            char = text[end]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"' and not depth:
                quote = not quote
            elif char == "{" and not quote:
                depth += 1
            elif char == "}" and depth and not quote:
                depth -= 1
            elif not depth and not quote and char == close_char:
                break
        else:
            raise ValueError("Unterminated BibTeX entry")
        pos = end + 1
        if start[1].lower() in {"comment", "preamble", "string"}:
            continue
        content = text[start.end() : end]
        key, sep, fields = content.partition(",")
        if not sep or len(content) > 128 * 1024:
            raise ValueError("Invalid or oversized BibTeX entry")
        values = {}
        i = 0
        while field := _BIB_FIELD.match(fields, i):
            i = field.end()
            if i == len(fields):
                break
            ch = fields[i]
            if ch in '"{':
                begin = i + 1
                depth, escaped = 0, False
                for i in range(begin, len(fields)):
                    char = fields[i]
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == "{":
                        depth += 1
                    elif char == "}" and depth:
                        depth -= 1
                    elif not depth and char == ('"' if ch == '"' else "}"):
                        break
                value = fields[begin:i]
                i += 1
            else:
                stop = fields.find(",", i)
                if stop < 0:
                    stop = len(fields)
                value = fields[i:stop]
                i = stop
            values[field[1].lower()] = value.replace("{", "").replace("}", "").strip()
        yield _entry(
            key,
            values.get("title", ""),
            re.split(r" and ", re.sub(r"\s+", " ", values["author"]), flags=re.I)
            if values.get("author")
            else [],
            values.get("year", values.get("date", "")),
            values.get("journal", values.get("journaltitle", "")),
            values.get("doi", ""),
            values.get("pmid", ""),
        )


def _tagged_records(text, medline):
    fields = {}
    last = ""

    def record():
        def first(*keys):
            return next((fields[k][0] for k in keys if fields.get(k)), "")

        if medline:
            doi = next(
                (
                    v.split()[0]
                    for k in ("LID", "AID")
                    for v in fields.get(k, [])
                    if v.lower().endswith("[doi]")
                ),
                "",
            )
            return _entry(
                first("PMID"),
                first("TI"),
                fields.get("FAU") or fields.get("AU", []),
                first("DP", "DEP"),
                first("JT", "TA"),
                doi,
                first("PMID"),
            )
        # AN is not generally a PMID. Accept an unqualified accession number
        # only for records explicitly attributed to PubMed/MEDLINE.
        pmid = first("PMID", "PM")
        if not pmid:
            accession = first("AN")
            if accession.upper().startswith("PMID:") or first("DB").lower() in {
                "pubmed",
                "medline",
            }:
                pmid = accession
        if not pmid:
            pubmed = re.search(
                r"https?://(?:pubmed\.ncbi\.nlm\.nih\.gov/|(?:www\.)?ncbi\.nlm\.nih\.gov/pubmed/)(\d+)\b",
                first("UR"),
                re.I,
            )
            if pubmed:
                pmid = pubmed[1]
        return _entry(
            first("ID"),
            first("TI", "T1"),
            fields.get("AU") or fields.get("A1", []),
            first("PY", "Y1", "DA"),
            first("JO", "JF", "T2", "JA"),
            first("DO"),
            pmid,
        )

    for line in text.splitlines():
        m = re.match(r"^([A-Z0-9]{2,5})\s*-\s?(.*)$", line)
        if m:
            tag, value = m.groups()
            if tag == "ER" or (fields and tag == ("PMID" if medline else "TY")):
                if fields:
                    yield record()
                fields = {}
            last = tag
            if tag != "ER":
                fields.setdefault(tag, []).append(value[:4096].strip())
        elif line[:1].isspace() and fields.get(last):
            fields[last][-1] = (fields[last][-1] + " " + line.strip())[:4096]
    if fields:
        yield record()


def inspect_references(path, *, filename=None, limit=250):
    suffix = Path(filename or path).suffix.lower()
    if suffix not in {".bib", ".nbib", ".ris"}:
        raise ValueError("Unsupported bibliography format")
    with Path(path).open("rb") as handle:
        data = handle.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("Bibliography exceeds preview byte limit")
    text = data.decode("utf-8-sig", "replace")
    records = (
        _bib_records(text)
        if suffix == ".bib"
        else _tagged_records(text, suffix == ".nbib")
    )
    entries, warnings, seen = [], [], {}
    limit = min(500, max(1, int(limit)))
    truncated = False
    for index, entry in enumerate(records):
        if index == limit:
            truncated = True
            break
        for key in ("doi", "pmid"):
            token = key, entry[key]
            if not entry[key]:
                continue
            if token in seen:
                warnings.append(
                    f"Duplicate {key.upper()} in entries "
                    f"{seen[token] + 1} and {index + 1}"
                )
            else:
                seen[token] = index
        entries.append(entry)
    return dict(entries=entries, warnings=warnings, truncated=truncated)
