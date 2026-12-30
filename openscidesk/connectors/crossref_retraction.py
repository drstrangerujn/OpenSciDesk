"""CrossRef DOI verification and deterministic BibTeX generation."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any, Iterable, Mapping

from . import ConnectorError, ConnectorHTTPError, Transport, request_json

__all__ = [
    "bibtex_from_record",
    "doi_to_bibtex",
    "is_doi",
    "normalize_doi",
    "registration_agency",
    "verify_doi",
]

_CROSSREF = "https://api.crossref.org/works"
_DEFAULT_TIMEOUT = 30.0
# Crossref names the notice under `updated-by` of the article it withdraws, and
# the article under `update-to` of the notice.
_WITHDRAWN = frozenset({"retraction", "retracted", "withdrawal", "removal"})
_WITHDRAWN_TITLE = re.compile(r"(?:RETRACTED|WITHDRAWN)(?: ARTICLE)?\s*:", re.IGNORECASE)
_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_DOI_EXACT = re.compile(r"^10\.\d{4,9}/\S+$", re.IGNORECASE)


def _strip_doi_tail(text: str) -> str:
    """Strip trailing sentence punctuation and unmatched closing parens."""
    cleaned = text.rstrip(".,;: \t\r\n")
    if not cleaned.endswith(")"):
        return cleaned
    balance = cleaned.count("(") - cleaned.count(")")
    while balance < 0 and cleaned.endswith(")"):
        cleaned = cleaned[:-1].rstrip(".,;: \t\r\n")
        balance += 1
    return cleaned


def normalize_doi(value: Any) -> str:
    text = str(value or "").strip()
    text = _DOI_PREFIX.sub("", text)
    return _strip_doi_tail(text.strip()).lower()


def is_doi(value: Any) -> bool:
    """Return True when ``value`` normalizes to a single DOI token."""
    return bool(_DOI_EXACT.fullmatch(normalize_doi(value)))


def _first(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


def _year(message: Mapping[str, Any]) -> str:
    for key in ("published-print", "published-online", "issued", "created"):
        parts = ((message.get(key) or {}).get("date-parts") or [[]])[0]
        if parts and parts[0]:
            return str(parts[0])
    return ""


def _authors(message: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for author in message.get("author") or []:
        if not isinstance(author, Mapping):
            continue
        name = str(author.get("name") or "").strip()
        if not name:
            family = str(author.get("family") or "").strip()
            given = str(author.get("given") or "").strip()
            name = f"{family}, {given}".strip(", ") if family else given
        if name:
            names.append(name)
    return names


def _retraction(message: Mapping[str, Any], title: str) -> tuple[bool, str]:
    """Whether this work is retracted, and why.

    ``(False, reason)`` with a reason is the notice that retracts *another*
    work. It is a valid publication and may be cited.
    """
    relation = message.get("relation")
    relation = relation if isinstance(relation, Mapping) else {}
    own = normalize_doi(message.get("DOI"))
    notice = ""
    for update in message.get("updated-by") or []:
        if not isinstance(update, Mapping):
            continue
        kind = str(update.get("type") or "").strip().lower()
        if kind in _WITHDRAWN:
            doi = normalize_doi(update.get("DOI"))
            return True, f"updated-by {kind}{f' ({doi})' if doi else ''}"
    for update in message.get("update-to") or []:
        if not isinstance(update, Mapping):
            continue
        kind = str(update.get("type") or "").strip().lower()
        if kind in _WITHDRAWN:
            doi = normalize_doi(update.get("DOI"))
            if doi and doi == own:  # the notice replaced the article in place
                return True, f"update-to {kind} ({doi})"
            notice = notice or f"notice of {kind}{f' of {doi}' if doi else ''}"
    for key in ("is-retracted-by", "is-retraction-of"):
        related = relation.get(key) or []
        if related:
            first = related[0] if isinstance(related, list) else related
            doi = normalize_doi((first or {}).get("id") if isinstance(first, Mapping) else first)
            if key == "is-retracted-by":
                return True, f"{key}{f' ({doi})' if doi else ''}"
            notice = notice or f"notice of retraction{f' of {doi}' if doi else ''}"
    # Some journals title the notice itself "RETRACTED: <title of the article>".
    if notice:
        return False, notice
    prefix = _WITHDRAWN_TITLE.match(str(title or "").strip())
    if prefix:
        return True, f"title prefix {prefix.group().upper()}"
    return False, ""


def verify_doi(
    doi: str,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Resolve a DOI through CrossRef and normalize its metadata."""

    normalized = normalize_doi(doi)
    if not normalized:
        raise ConnectorError("a DOI is required")
    url = f"{_CROSSREF}/{urllib.parse.quote(normalized, safe='')}"
    try:
        payload = request_json(url, transport=transport, timeout=timeout)
    except ConnectorHTTPError as exc:
        if exc.status == 404:
            raise ConnectorError(f"DOI not found: {normalized}") from exc
        raise
    message = payload.get("message") if isinstance(payload, Mapping) else None
    if not isinstance(message, Mapping):
        raise ConnectorError("CrossRef returned an unexpected schema")

    title = " ".join(_first(message.get("title")).split())
    container = _first(message.get("container-title"))
    is_retracted, detail = _retraction(message, title)
    return {
        "id": normalized,
        "doi": normalized,
        "title": title or normalized,
        "authors": _authors(message),
        "year": _year(message),
        "container_title": container,
        "journal": container,
        "type": str(message.get("type") or "work"),
        "is_referenced_by_count": int(message.get("is-referenced-by-count") or 0),
        "is_retracted": is_retracted,
        "is_retraction_notice": bool(detail) and not is_retracted,
        "retraction_detail": detail,
        "publisher": str(message.get("publisher") or ""),
        "url": str(message.get("URL") or f"https://doi.org/{normalized}"),
        "source": "crossref",
    }


def registration_agency(
    doi: str,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> str:
    """Name the agency a DOI is registered with, or "" if there is no such DOI.

    Crossref has no metadata for the DOIs of the other agencies, and answers
    404 for them: arXiv, Zenodo, Dryad and Figshare register with DataCite.
    """

    url = f"{_CROSSREF}/{urllib.parse.quote(normalize_doi(doi), safe='')}/agency"
    try:
        payload = request_json(url, transport=transport, timeout=timeout)
    except ConnectorHTTPError as exc:
        if exc.status == 404:
            return ""
        raise
    message = payload.get("message") if isinstance(payload, Mapping) else None
    agency = message.get("agency") if isinstance(message, Mapping) else None
    name = str(agency.get("id") or "").strip() if isinstance(agency, Mapping) else ""
    if not name:
        raise ConnectorError("CrossRef returned an unexpected schema")
    return name


def _clean_field(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return (
        text.replace("\\", "")
        .replace("{", "")
        .replace("}", "")
        .replace("\n", " ")
    )


_LATEX_SPECIAL = re.compile(r"[&%#_$]")


def _text_field(value: Any) -> str:
    """Text that LaTeX prints as it is: ``%`` would start a comment."""
    return _LATEX_SPECIAL.sub(r"\\\g<0>", _clean_field(value)).replace("^", r"\^{}")


_COLLECTIVE_AND_RE = re.compile(r"\s+and\s+", re.IGNORECASE)


def _author_field(authors: Any, collective: Iterable[str] = ()) -> str:
    collective_set = {_clean_field(c).casefold() for c in (collective or ()) if c}
    values: list[str] = []
    for author in authors or []:
        is_collective = False
        if isinstance(author, Mapping):
            family = str(author.get("family") or "").strip()
            given = str(author.get("given") or "").strip()
            if family:
                name = f"{family}, {given}".strip(", ")
            else:
                name = str(author.get("name") or given).strip()
                is_collective = bool(author.get("collective")) or bool(
                    name and not given and _COLLECTIVE_AND_RE.search(name)
                )
        else:
            name = str(author or "").strip()
            cleaned_key = _clean_field(name).casefold()
            if cleaned_key in collective_set or (
                "," not in name and _COLLECTIVE_AND_RE.search(name)
            ):
                is_collective = True
        if name:
            rendered = _text_field(name)
            if is_collective:
                rendered = f"{{{rendered}}}"
            values.append(rendered)
    return " and ".join(values)


def bibtex_key(record: Mapping[str, Any]) -> str:
    """The citation key of one record. Different records can have the same."""
    authors = record.get("authors") or []
    first = ""
    if authors:
        candidate = authors[0]
        if isinstance(candidate, Mapping):
            candidate = candidate.get("family") or candidate.get("name") or ""
        first = _clean_field(candidate).split(",")[0]
    token = re.sub(r"[^a-z0-9]", "", first.lower()) or "anon"
    year = re.sub(r"[^0-9]", "", str(record.get("year") or "")) or "0000"
    title = re.sub(r"[^a-z0-9]", "", str(record.get("title") or "work").lower())
    return f"{token}{year}{title[:24] or 'work'}"


def bibtex_from_record(record: Mapping[str, Any], *, key: str = "") -> str:
    """Render one normalized record as a clean, deterministic BibTeX entry."""

    kind = str(record.get("type") or "article").lower()
    entry_type = "article" if kind in {"article", "journal-article", "work"} else "misc"
    fields: list[tuple[str, str]] = [
        ("title", _text_field(record.get("title"))),
        ("author", _author_field(record.get("authors"), record.get("collective_authors") or ())),
        (
            "journal",
            _text_field(record.get("container_title") or record.get("journal") or record.get("venue")),
        ),
        ("year", _clean_field(record.get("year"))),
        ("doi", normalize_doi(record.get("doi"))),
        ("url", _clean_field(record.get("url"))),
    ]
    if record.get("is_retracted"):
        fields.append(("note", "Retracted"))
    elif record.get("is_retraction_notice"):
        fields.append(("note", "Retraction notice"))
    rendered = [f"  {name} = {{{value}}}," for name, value in fields if value]
    return (
        f"@{entry_type}{{{key or bibtex_key(record)},\n"
        + "\n".join(rendered)
        + "\n}\n"
    )


def doi_to_bibtex(
    record_or_doi: str | Mapping[str, Any],
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> str:
    """Fetch (when given a DOI) and render a BibTeX entry."""

    if isinstance(record_or_doi, Mapping):
        return bibtex_from_record(record_or_doi)
    return bibtex_from_record(verify_doi(str(record_or_doi), transport=transport, timeout=timeout))
