"""Keyless PubMed, PubMed Central, and full-text section connectors."""

from __future__ import annotations

import os
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Iterable, Mapping

from . import ConnectorError, ConnectorHTTPError, Transport, request, request_json

__all__ = ["fetch_pmc_fulltext_sections", "search_pubmed"]

_EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
_BIOC = "https://www.ncbi.nlm.nih.gov/research/bionlp/RESTful/pmcoa.cgi/BioC_json"
_DEFAULT_TIMEOUT = 30.0
_RETRACTED_TYPE = "retracted publication"
# The notice that retracts another article, under its old and its present name.
_NOTICE_TYPES = ("retraction of publication", "retraction notice")
_NCBI_RATE_LOCK = threading.Lock()
_NCBI_LAST_REQUEST_AT = 0.0
_NCBI_RETRY_DELAYS: tuple[float, ...] = (0.6, 1.2, 2.4)
_NCBI_SLEEP = time.sleep


def _pace_ncbi(url: str) -> None:
    global _NCBI_LAST_REQUEST_AT
    if not str(url).startswith(_EUTILS):
        return
    min_interval = 0.12 if _api_key() else 0.38
    with _NCBI_RATE_LOCK:
        now = time.monotonic()
        wait = (_NCBI_LAST_REQUEST_AT + min_interval) - now
        if wait > 0:
            _NCBI_SLEEP(wait)
            now = time.monotonic()
        _NCBI_LAST_REQUEST_AT = now


def _is_retryable_ncbi_error(exc: BaseException) -> bool:
    if isinstance(exc, ConnectorHTTPError):
        return exc.status in (429, 503)
    code = getattr(exc, "code", None)
    if code is None:
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
    if code in (429, 503):
        return True
    low = str(exc).lower()
    return "429" in low or "too many requests" in low or "503" in low


def _ncbi_request(
    url: str, *, transport: Transport | None, timeout: float, as_json: bool = False
) -> Any:
    is_live = transport is None or getattr(transport, "__name__", "") == "_rich_fetch"
    delays = _NCBI_RETRY_DELAYS if is_live else ()
    for attempt in range(len(delays) + 1):
        if is_live:
            _pace_ncbi(url)
        try:
            if as_json:
                return request_json(url, transport=transport, timeout=timeout, retries=0)
            return request(url, transport=transport, timeout=timeout, retries=0)
        except Exception as exc:  # noqa: BLE001
            if _is_retryable_ncbi_error(exc) and attempt < len(delays):
                _NCBI_SLEEP(delays[attempt])
                continue
            raise


def _api_key() -> str | None:
    value = str(os.environ.get("NCBI_API_KEY") or "").strip()
    return value or None


def _with_key(params: dict[str, Any]) -> str:
    key = _api_key()
    if key:
        params["api_key"] = key
    return urllib.parse.urlencode(params)


def _text(element: ET.Element | None, path: str = "", limit: int = 0) -> str:
    if element is None:
        return ""
    node = element.find(path) if path else element
    if node is None:
        return ""
    value = " ".join("".join(node.itertext()).split())
    return value[:limit] if limit else value


def _year(raw: str) -> str:
    match = re.search(r"(1[6-9]\d{2}|20\d{2}|21\d{2})", raw or "")
    return match.group(1) if match else ""


def _term(query: str, year_from: int | None, year_to: int | None) -> str:
    expression = " ".join(str(query or "").split())
    if year_from or year_to:
        start = year_from or 1000
        end = year_to or 3000
        expression += f' AND ("{start}"[PDAT] : "{end}"[PDAT])'
    return expression


def _article_ids(article: ET.Element) -> tuple[str, str]:
    doi = ""
    pmcid = ""
    for node in article.findall(".//PubmedData/ArticleIdList/ArticleId"):
        kind = (node.attrib.get("IdType") or "").lower()
        value = (node.text or "").strip()
        if kind == "doi" and not doi:
            doi = value
        elif kind == "pmc" and not pmcid:
            pmcid = value
    return doi, pmcid


def _authors_with_collective(article: ET.Element) -> tuple[list[str], list[str]]:
    names: list[str] = []
    collective_names: list[str] = []
    for author in article.findall(".//AuthorList/Author"):
        collective = _text(author, "CollectiveName")
        if collective:
            names.append(collective)
            collective_names.append(collective)
            continue
        last = _text(author, "LastName")
        initials = _text(author, "Initials")
        fore = _text(author, "ForeName")
        suffix = _text(author, "Suffix")
        if last:
            given = initials or fore
            if suffix and given:
                name = f"{last}, {suffix}, {given}"
            elif suffix:
                name = f"{last}, {suffix}"
            elif given:
                name = f"{last}, {given}"
            else:
                name = last
            names.append(name)
        elif fore:
            names.append(fore)
    return names[:100], collective_names[:100]


def _authors(article: ET.Element) -> list[str]:
    return _authors_with_collective(article)[0]


def _abstract(article: ET.Element) -> str:
    parts: list[str] = []
    for node in article.findall(".//Abstract/AbstractText"):
        text = " ".join("".join(node.itertext()).split())
        if not text:
            continue
        label = (node.attrib.get("Label") or "").strip()
        parts.append(f"{label}: {text}" if label else text)
    return "\n".join(parts)


def _mesh(article: ET.Element) -> list[str]:
    terms: list[str] = []
    for node in article.findall(".//MeshHeadingList/MeshHeading/DescriptorName"):
        value = " ".join("".join(node.itertext()).split())
        if value:
            terms.append(value)
    return terms[:200]


def _pub_types(article: ET.Element) -> list[str]:
    values = [
        " ".join("".join(node.itertext()).split())
        for node in article.findall(".//PublicationTypeList/PublicationType")
    ]
    return [value for value in values if value]


def _retraction(article: ET.Element, pub_types: Iterable[str]) -> tuple[bool, str]:
    """Whether this article is retracted, and why.

    ``(False, reason)`` with a reason is the notice that retracts *another*
    article. It is a valid publication and may be cited.
    """
    lowered = [str(item).strip().lower() for item in pub_types]
    if _RETRACTED_TYPE in lowered:
        return True, _RETRACTED_TYPE
    notice = next((kind for kind in lowered if kind in _NOTICE_TYPES), "")
    for node in article.findall(".//CommentsCorrectionsList/CommentsCorrections"):
        ref_type = (node.attrib.get("RefType") or "").strip()
        if not ref_type.lower().startswith("retraction"):
            continue
        pmid = _text(node, "PMID")
        detail = f"{ref_type} ({pmid})" if pmid else ref_type
        if ref_type.lower() != "retractionof":
            return True, detail
        notice = detail
    return False, notice


def _normalize(article: ET.Element) -> dict[str, Any] | None:
    citation = article.find("MedlineCitation")
    if citation is None:
        return None
    pmid = _text(citation, "PMID")
    if not pmid:
        return None
    body = citation.find("Article")
    if body is None:
        return None
    title = _text(body, "ArticleTitle", 2000) or pmid
    journal = _text(body, "Journal/Title") or _text(body, "Journal/ISOAbbreviation")
    year = _year(_text(body, "Journal/JournalIssue/PubDate/Year"))
    if not year:
        year = _year(_text(body, "Journal/JournalIssue/PubDate/MedlineDate"))
    doi, pmcid = _article_ids(article)
    if not doi:
        doi = _text(body, ".//ELocationID[ @EIdType='doi' ]")
    pub_types = _pub_types(article)
    is_retracted, detail = _retraction(article, pub_types)
    authors, collective_authors = _authors_with_collective(body)
    record: dict[str, Any] = {
        "id": pmid,
        "pmid": pmid,
        "pmcid": pmcid,
        "doi": doi.lower(),
        "title": title,
        "authors": authors,
        "journal": journal,
        "year": year,
        "abstract": _abstract(body),
        "mesh_terms": _mesh(citation),
        "pub_types": pub_types,
        "is_retracted": is_retracted,
        "is_retraction_notice": bool(detail) and not is_retracted,
        "retraction_detail": detail,
        "type": "article",
        "source": "pubmed",
        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
    }
    if collective_authors:
        record["collective_authors"] = collective_authors
    return record


def _book_ids(article: ET.Element) -> tuple[str, str]:
    doi = ""
    pmcid = ""
    for node in article.findall(".//ArticleIdList/ArticleId"):
        kind = (node.attrib.get("IdType") or "").lower()
        value = (node.text or "").strip()
        if kind == "doi" and not doi:
            doi = value
        elif kind == "pmc" and not pmcid:
            pmcid = value
    return doi, pmcid


def _normalize_book(article: ET.Element) -> dict[str, Any] | None:
    doc = article.find("BookDocument")
    if doc is None:
        return None
    pmid = _text(doc, "PMID")
    if not pmid:
        return None
    title = _text(doc, "ArticleTitle", 2000) or _text(doc, "Book/BookTitle", 2000) or pmid
    journal = _text(doc, "Book/BookTitle") or _text(doc, "Book/Publisher/PublisherName")
    year = (
        _year(_text(doc, "ContributionDate/Year"))
        or _year(_text(doc, "Book/PubDate/Year"))
        or _year(_text(doc, "Book/PubDate/MedlineDate"))
    )
    doi, pmcid = _book_ids(article)
    authors, collective_authors = _authors_with_collective(doc)
    record: dict[str, Any] = {
        "id": pmid,
        "pmid": pmid,
        "pmcid": pmcid,
        "doi": doi.lower(),
        "title": title,
        "authors": authors,
        "journal": journal,
        "year": year,
        "abstract": _abstract(doc),
        "mesh_terms": _mesh(doc),
        "pub_types": ["Book"],
        "is_retracted": False,
        "is_retraction_notice": False,
        "retraction_detail": "",
        "type": "book",
        "source": "pubmed",
        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
    }
    if collective_authors:
        record["collective_authors"] = collective_authors
    return record


def _parse_pubmed_articles(root: ET.Element) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for child in root:
        if child.tag == "PubmedArticle":
            record = _normalize(child)
        elif child.tag == "PubmedBookArticle":
            record = _normalize_book(child)
        else:
            continue
        if record is not None:
            records.append(record)
    if not records:
        for article in root.findall(".//PubmedArticle"):
            record = _normalize(article)
            if record is not None:
                records.append(record)
        for book in root.findall(".//PubmedBookArticle"):
            record = _normalize_book(book)
            if record is not None:
                records.append(record)
    return records


def search_pubmed(
    query: str,
    limit: int = 10,
    year_from: int | None = None,
    year_to: int | None = None,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Search PubMed through E-utilities and return normalized records."""

    expression = _term(query, year_from, year_to)
    if not expression:
        raise ConnectorError("PubMed query must not be empty")
    if not 1 <= int(limit) <= 100:
        raise ConnectorError("PubMed limit must be between 1 and 100")
    requested = int(limit)

    search_url = f"{_EUTILS}/esearch.fcgi?" + _with_key(
        {
            "db": "pubmed",
            "term": expression,
            "retmax": requested,
            "retmode": "json",
            "sort": "relevance",
        }
    )
    payload = _ncbi_request(search_url, transport=transport, timeout=timeout, as_json=True)
    result = payload.get("esearchresult") if isinstance(payload, Mapping) else None
    ids = result.get("idlist") if isinstance(result, Mapping) else None
    if not isinstance(ids, list):
        raise ConnectorError("PubMed returned an unexpected search schema")
    pmids = [str(value) for value in ids[:requested] if str(value).strip()]
    if not pmids:
        return []

    fetch_url = f"{_EUTILS}/efetch.fcgi?" + _with_key(
        {"db": "pubmed", "id": ",".join(pmids), "retmode": "xml", "rettype": "abstract"}
    )
    response = _ncbi_request(fetch_url, transport=transport, timeout=timeout)
    try:
        root = ET.fromstring(response.text)
    except ET.ParseError as exc:
        raise ConnectorError("PubMed returned invalid XML") from exc

    records = _parse_pubmed_articles(root)
    if pmids and not records:
        raise ConnectorError(
            f"PubMed returned {len(pmids)} record(s) that could not be parsed"
        )
    return records[:requested]


def normalize_pmid(raw: Any) -> str | None:
    """Return canonical positive ASCII PMID string (leading zeros stripped), or None."""
    val = str(raw or "").strip()
    if not val or not val.isascii() or not val.isdigit():
        return None
    canon = val.lstrip("0")
    if not canon or len(canon) > 12:
        return None
    return canon


def fetch_pubmed_by_pmids(
    pmids: list[str] | tuple[str, ...],
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> dict[str, dict[str, Any]]:
    """Batch-fetch normalized PubMed records for numeric PMIDs (up to 100/call)."""

    clean: list[str] = []
    seen: set[str] = set()
    for raw in pmids:
        val = normalize_pmid(raw)
        if val is not None and val not in seen:
            seen.add(val)
            clean.append(val)
    if not clean:
        return {}
    found: dict[str, dict[str, Any]] = {}
    for offset in range(0, len(clean), 100):
        chunk = clean[offset : offset + 100]
        fetch_url = f"{_EUTILS}/efetch.fcgi?" + _with_key(
            {"db": "pubmed", "id": ",".join(chunk), "retmode": "xml", "rettype": "abstract"}
        )
        response = _ncbi_request(fetch_url, transport=transport, timeout=timeout)
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError as exc:
            raise ConnectorError("PubMed returned invalid XML") from exc
        if root.find(".//ERROR") is not None:
            raise ConnectorError("PubMed returned an error response")
        for record in _parse_pubmed_articles(root):
            if record.get("pmid"):
                found[str(record["pmid"])] = record
    return found


def _resolve_pmcid(identifier: str, transport: Transport | None, timeout: float) -> str:
    value = str(identifier or "").strip()
    if value.upper().startswith("PMC"):
        return value.upper()
    if not value.isdigit():
        return value
    fetch_url = f"{_EUTILS}/efetch.fcgi?" + _with_key(
        {"db": "pubmed", "id": value, "retmode": "xml", "rettype": "abstract"}
    )
    try:
        response = _ncbi_request(fetch_url, transport=transport, timeout=timeout)
        root = ET.fromstring(response.text)
    except (ConnectorError, ET.ParseError):
        return value
    pmcid = _text(root, "./PubmedArticle/PubmedData/ArticleIdList/ArticleId[@IdType='pmc']")
    return pmcid or value


def _bioc_documents(payload: Any) -> list[Mapping[str, Any]]:
    """Unwrap BioC collections (list or mapping) into document mappings."""

    items = payload if isinstance(payload, list) else [payload]
    documents: list[Mapping[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        nested = item.get("documents")
        if isinstance(nested, list):
            documents.extend(doc for doc in nested if isinstance(doc, Mapping))
        else:
            documents.append(item)
    return documents


def fetch_pmc_fulltext_sections(
    pmcid_or_pmid: str,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Fetch open-access BioC full text and group it into named sections."""

    identifier = _resolve_pmcid(pmcid_or_pmid, transport, timeout)
    if not identifier:
        raise ConnectorError("a PMCID or PMID is required")
    url = f"{_BIOC}/{urllib.parse.quote(identifier, safe='')}/unicode"
    payload = request_json(url, transport=transport, timeout=timeout)

    documents = _bioc_documents(payload)
    sections: dict[str, list[str]] = {}
    title = ""
    document_pmid = ""
    document_pmcid = identifier
    for document in documents:
        document_pmid = str(document.get("pmid") or document_pmid or "")
        document_pmcid = str(document.get("pmcid") or document_pmcid or "")
        passages = document.get("passages")
        if not isinstance(passages, list):
            continue
        for passage in passages:
            if not isinstance(passage, Mapping):
                continue
            text = " ".join(str(passage.get("text") or "").split())
            if not text:
                continue
            raw_infons = passage.get("infons")
            infons = raw_infons if isinstance(raw_infons, Mapping) else {}
            section = str(
                infons.get("section_type")
                or infons.get("section")
                or passage.get("section_type")
                or "other"
            ).strip().lower()
            if not title and section in {"title", "article title"}:
                title = text
            sections.setdefault(section, []).append(text)

    if not sections:
        raise ConnectorError(f"PMC BioC full text returned no passages for {identifier}")

    joined = {name: "\n\n".join(parts) for name, parts in sections.items()}
    wanted = ("methods", "results", "discussion")
    selected = {name: joined.get(name, "") for name in wanted if joined.get(name)}
    return {
        "id": identifier,
        "pmcid": document_pmcid,
        "pmid": document_pmid,
        "title": title,
        "sections": selected or joined,
        "section_count": len(joined),
        "source": "pmc",
        "url": f"https://www.ncbi.nlm.nih.gov/pmc/articles/{document_pmcid}/",
    }
