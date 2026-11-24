"""CrossRef DOI verification and deterministic BibTeX generation."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any, Mapping

from . import ConnectorError, ConnectorHTTPError, Transport, request_json

__all__ = [
    "bibtex_from_record",
    "doi_to_bibtex",
    "normalize_doi",
    "verify_doi",
]

_CROSSREF = "https://api.crossref.org/works"
_DEFAULT_TIMEOUT = 30.0
_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)


def normalize_doi(value: Any) -> str:
    text = str(value or "").strip()
    text = _DOI_PREFIX.sub("", text)
    return text.strip().lower()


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
    for update in message.get("update-to") or []:
        if not isinstance(update, Mapping):
            continue
        kind = str(update.get("type") or "").strip().lower()
        if kind in {"retraction", "retracted"}:
            doi = normalize_doi(update.get("DOI"))
            return True, f"update-to retraction{f' ({doi})' if doi else ''}"
    relation = message.get("relation") or {}
    if isinstance(relation, Mapping):
        for key in ("is-retracted-by", "is-retraction-of"):
            related = relation.get(key) or []
            if related:
                first = related[0] if isinstance(related, list) else related
                doi = normalize_doi((first or {}).get("id") if isinstance(first, Mapping) else first)
                return True, f"{key}{f' ({doi})' if doi else ''}"
    if str(title or "").strip().upper().startswith("RETRACTED:"):
        return True, "title prefix RETRACTED:"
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
        "retraction_detail": detail,
        "publisher": str(message.get("publisher") or ""),
        "url": str(message.get("URL") or f"https://doi.org/{normalized}"),
        "source": "crossref",
    }


def _clean_field(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return (
        text.replace("\\", "")
        .replace("{", "")
        .replace("}", "")
        .replace("\n", " ")
    )


def _author_field(authors: Any) -> str:
    values: list[str] = []
    for author in authors or []:
        if isinstance(author, Mapping):
            family = str(author.get("family") or "").strip()
            given = str(author.get("given") or "").strip()
            name = f"{family}, {given}" if family else str(author.get("name") or given)
        else:
            name = str(author or "")
        if name.strip():
            values.append(_clean_field(name))
    return " and ".join(values)


def _key(record: Mapping[str, Any]) -> str:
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


def bibtex_from_record(record: Mapping[str, Any]) -> str:
    """Render one normalized record as a clean, deterministic BibTeX entry."""

    kind = str(record.get("type") or "article").lower()
    entry_type = "article" if kind in {"article", "journal-article", "work"} else "misc"
    fields: list[tuple[str, str]] = [
        ("title", _clean_field(record.get("title"))),
        ("author", _author_field(record.get("authors"))),
        (
            "journal",
            _clean_field(record.get("container_title") or record.get("journal") or record.get("venue")),
        ),
        ("year", _clean_field(record.get("year"))),
        ("doi", normalize_doi(record.get("doi"))),
        ("url", _clean_field(record.get("url"))),
    ]
    if record.get("is_retracted"):
        fields.append(("note", "Retracted"))
    rendered = [f"  {name} = {{{value}}}," for name, value in fields if value]
    return (
        f"@{entry_type}{{{_key(record)},\n"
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
