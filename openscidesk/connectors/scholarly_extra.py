"""Normalized Semantic Scholar and bioRxiv/medRxiv preprint adapters."""

from __future__ import annotations

import os
import urllib.parse
from typing import Any, Mapping

from . import ConnectorError, Transport, request_json

__all__ = [
    "search_biorxiv",
    "search_medrxiv",
    "search_semanticscholar",
]

_S2 = "https://api.semanticscholar.org/graph/v1/paper/search"
_EUROPEPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_DEFAULT_TIMEOUT = 30.0


def _clean(value: Any, limit: int = 0) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] if limit else text


def _journal_name(value: Any) -> str:
    """Unwrap Europe PMC journal/bookOrReportDetails values without dict reprs."""

    if isinstance(value, Mapping):
        for key in ("name", "title", "publisher", "medlineAbbreviation"):
            candidate = _clean(value.get(key))
            if candidate:
                return candidate
        return ""
    if isinstance(value, (list, tuple)):
        for item in value:
            candidate = _journal_name(item)
            if candidate:
                return candidate
        return ""
    return _clean(value)


def _s2_year(row: Mapping[str, Any]) -> str:
    value = row.get("year")
    return str(value) if value else ""


def _s2_authors(row: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for author in row.get("authors") or []:
        name = _clean((author or {}).get("name")) if isinstance(author, Mapping) else _clean(author)
        if name:
            names.append(name)
    return names


def search_semanticscholar(
    query: str,
    limit: int = 10,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    text = _clean(query)
    if not text:
        raise ConnectorError("Semantic Scholar query must not be empty")
    if not 1 <= int(limit) <= 100:
        raise ConnectorError("Semantic Scholar limit must be between 1 and 100")
    params = urllib.parse.urlencode(
        {
            "query": text,
            "limit": int(limit),
            "fields": (
                "title,abstract,year,venue,authors,externalIds,"
                "citationCount,isRetracted,publicationTypes"
            ),
        }
    )
    api_key = str(os.environ.get("SEMANTIC_SCHOLAR_API_KEY") or "").strip()
    headers = {"x-api-key": api_key} if api_key else None
    payload = request_json(
        f"{_S2}?{params}", transport=transport, headers=headers, timeout=timeout
    )
    rows = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise ConnectorError("Semantic Scholar returned an unexpected schema")
    records: list[dict[str, Any]] = []
    for row in rows[: int(limit)]:
        if not isinstance(row, Mapping):
            continue
        external = row.get("externalIds") or {}
        doi = _clean(external.get("DOI") if isinstance(external, Mapping) else "").lower()
        pmid = _clean(external.get("PubMed") if isinstance(external, Mapping) else "")
        identifier = _clean(row.get("paperId")) or doi or pmid
        if not identifier:
            continue
        retracted = row.get("isRetracted")
        records.append(
            {
                "id": identifier,
                "doi": doi,
                "pmid": pmid,
                "title": _clean(row.get("title"), 2000) or identifier,
                "authors": _s2_authors(row),
                "year": _s2_year(row),
                "venue": _clean(row.get("venue")),
                "abstract": _clean(row.get("abstract"), 8000),
                "citation_count": int(row.get("citationCount") or 0),
                "is_retracted": retracted if type(retracted) is bool else None,
                "type": "preprint"
                if "preprint" in [str(item).lower() for item in row.get("publicationTypes") or []]
                else "article",
                "source": "semanticscholar",
                "url": f"https://www.semanticscholar.org/paper/{identifier}",
            }
        )
    return records


def _europepmc(
    query: str,
    limit: int,
    server: str,
    transport: Transport | None,
    timeout: float,
) -> list[dict[str, Any]]:
    text = _clean(query)
    if not text:
        raise ConnectorError(f"{server} query must not be empty")
    if not 1 <= int(limit) <= 100:
        raise ConnectorError(f"{server} limit must be between 1 and 100")
    expression = f"({text}) AND SRC:PPR"
    if server.lower() == "medrxiv":
        expression += ' AND (PUBLISHER:"medRxiv" OR PUBLISHER:"medrxiv")'
    else:
        expression += ' AND (PUBLISHER:"bioRxiv" OR PUBLISHER:"biorxiv")'
    params = urllib.parse.urlencode(
        {
            "query": expression,
            "format": "json",
            "pageSize": int(limit),
            "resultType": "core",
        }
    )
    payload = request_json(f"{_EUROPEPMC}?{params}", transport=transport, timeout=timeout)
    result = payload.get("resultList") if isinstance(payload, Mapping) else None
    rows = result.get("result") if isinstance(result, Mapping) else None
    if not isinstance(rows, list):
        raise ConnectorError(f"{server} returned an unexpected schema")
    records: list[dict[str, Any]] = []
    for row in rows[: int(limit)]:
        if not isinstance(row, Mapping):
            continue
        doi = _clean(row.get("doi")).lower()
        pmid = _clean(row.get("pmid"))
        identifier = _clean(row.get("id")) or doi or pmid
        if not identifier:
            continue
        author_string = _clean(row.get("authorString"))
        authors = [part.strip() for part in author_string.split(",") if part.strip()]
        records.append(
            {
                "id": identifier,
                "doi": doi,
                "pmid": pmid,
                "title": _clean(row.get("title"), 2000) or identifier,
                "authors": authors,
                "year": _clean(row.get("pubYear")),
                "journal": _journal_name(row.get("journalTitle"))
                or _journal_name(row.get("bookOrReportDetails")),
                "abstract": _clean(row.get("abstractText"), 8000),
                "is_retracted": True if "retracted publication" in _clean(row.get("pubType")).lower() else None,
                "type": "preprint",
                "source": server.lower(),
                "url": f"https://www.{server.lower()}.org/content/{urllib.parse.quote(doi or identifier)}",
            }
        )
    return records


def search_biorxiv(
    query: str,
    limit: int = 10,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    return _europepmc(query, limit, "biorxiv", transport, timeout)


def search_medrxiv(
    query: str,
    limit: int = 10,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    return _europepmc(query, limit, "medrxiv", transport, timeout)
