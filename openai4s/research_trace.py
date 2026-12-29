"""Bounded projections of observed search, tool, cell and reviewer activity."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from contextlib import contextmanager
from threading import Lock
from urllib.parse import unquote, urlsplit

MAX_SOURCES = 80
MAX_ACTIVITY = 100

_DOI = re.compile(r"10\.\d{4,9}/[^\s<>\x00-\x1f]+", re.I)
_PMID = re.compile(r"\d{1,10}")
_PMCID = re.compile(r"PMC\d{1,12}", re.I)
_ARXIV = re.compile(r"(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?", re.I)


def _row(value):
    return value if isinstance(value, Mapping) else {}


def _text(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _url(value):
    value = _text(value, 1000)
    if not value or re.search(r"[\s\\]", value):
        return ""
    try:
        parts = urlsplit(value)
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.username is None
        ):
            return value
    except ValueError:
        pass
    return ""


def _doi(value):
    value = _text(value, 320)
    if re.match(r"https?://(?:dx\.)?doi\.org/", value, flags=re.I):
        value = urlsplit(value).path.lstrip("/")
    else:
        value = re.sub(r"^doi:\s*", "", value, flags=re.I)
    value = unquote(value).rstrip(".,;: \t\r\n")
    balance = value.count("(") - value.count(")")
    while balance < 0 and value.endswith(")"):
        value = value[:-1].rstrip(".,;: \t\r\n")
        balance += 1
    value = value.lower()
    return value if _DOI.fullmatch(value) else ""


def _source(raw, database="", provider=""):
    row = _row(raw)
    attrs = _row(row.get("attributes"))

    def field(*names):
        for name in names:
            for item in (row, attrs):
                value = item.get(name)
                if value is not None and value != "":
                    return value
        return None

    href = _url(field("url"))
    database = _text(database or field("database"), 48).lower()
    record_id = _text(field("record_id", "id"), 200)
    doi = _doi(field("doi")) or _doi(href)
    pmid = _text(field("pmid") or (record_id if database == "pubmed" else ""), 16)
    pmcid = _text(field("pmcid") or (record_id if database == "pmc" else ""), 16)
    arxiv = _text(field("arxiv") or (record_id if database == "arxiv" else ""), 80)
    if href:
        parts = urlsplit(href)
        host = parts.hostname or ""
        if host == "pubmed.ncbi.nlm.nih.gov" and not pmid:
            pmid = parts.path.strip("/")
        if host in {"pmc.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov"} and not pmcid:
            match = re.fullmatch(
                r"/(?:pmc/)?articles/(PMC\d+)/?", parts.path, flags=re.I
            )
            pmcid = match[1] if match else ""
        if host in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"} and not arxiv:
            match = re.fullmatch(
                r"/(?:abs|pdf)/(.+?)(?:\.pdf)?/?", parts.path, flags=re.I
            )
            arxiv = match[1] if match else ""
    identifiers = {
        "doi": doi,
        "pmid": pmid if _PMID.fullmatch(pmid) else "",
        "pmcid": pmcid.upper() if _PMCID.fullmatch(pmcid) else "",
        "arxiv": arxiv.lower() if _ARXIV.fullmatch(arxiv) else "",
    }
    title = _text(field("title"), 450)
    if not (href or any(identifiers.values()) or (database and record_id and title)):
        return None

    authors = field("authors")
    year = field("year", "publication_year", "published", "pubdate")
    year = re.match(r"\d{4}", str(year)) if isinstance(year, (str, int)) else None
    retracted = field("is_retracted")
    provider = _text(provider or field("provider", "source"), 64)
    retraction_source = (
        _text(field("retraction_source"), 64) or provider or database
        if type(retracted) is bool
        else ""
    )
    return {
        **{
            key: value
            for key, value in {
                "record_id": record_id,
                "database": database,
                "provider": provider,
                "title": title
                or next((value for value in identifiers.values() if value), href),
                "url": href,
                "type": _text(field("type"), 48),
                "venue": _text(field("venue", "journal", "container_title"), 140),
                "year": year.group() if year else "",
                "abstract": _text(field("abstract", "snippet", "body"), 800),
                "retraction_detail": _text(field("retraction_detail"), 220),
                "retraction_source": retraction_source,
                **identifiers,
            }.items()
            if value
        },
        **(
            {"authors": [name for value in authors[:8] if (name := _text(value, 90))]}
            if isinstance(authors, list)
            else {}
        ),
        "is_retracted": retracted if type(retracted) is bool else None,
    }


def project_search_sources(result, *, scientific=False):
    envelope = _row(result)
    rows = result if isinstance(result, list) else envelope.get("results")
    if not isinstance(rows, list):
        return []
    database = _text(envelope.get("database"), 48) if scientific else ""
    provider = _text(envelope.get("source"), 64)
    return [item for row in rows[:50] if (item := _source(row, database, provider))]


_SOURCE_KEYS = ("doi", "pmid", "pmcid", "arxiv", "url")


def _same_source(left, right):
    shared = [key for key in _SOURCE_KEYS if left.get(key) and right.get(key)]
    # A shared provider record can fill missing fields, but conflicting
    # scholarly identifiers should keep the records distinct.
    if any(left[key] != right[key] for key in shared if key != "url"):
        return False
    if any(left[key] == right[key] for key in shared):
        return True
    return bool(
        left.get("database")
        and left.get("database") == right.get("database")
        and left.get("record_id")
        and left.get("record_id") == right.get("record_id")
    )


def _merge_sources(rows):
    merged = []
    for source in rows:
        match = next((item for item in merged if _same_source(item, source)), None)
        if match is None:
            if len(merged) < MAX_SOURCES:
                merged.append(dict(source))
            continue
        for key, value in source.items():
            if value and not match.get(key):
                match[key] = value
        if source["is_retracted"] is True or match["is_retracted"] is None:
            match["is_retracted"] = source["is_retracted"]
            for key in ("retraction_detail", "retraction_source"):
                match.pop(key, None)
                if source.get(key):
                    match[key] = source[key]
    return merged


_KINDS = {"search", "tool", "execution", "review"}
_STATUSES = {"running", "completed", "failed", "cancelled", "unavailable", "ended"}
_CANCELLED = {"cancelled", "canceled", "interrupted", "stopped"}
_FAILED = {"failed", "error", "blocked", "blocked_by_guardian"}
_COMPLETED = {"ok", "done", "completed", "success", "warning"}


def _state(event):
    raw = event.get("status")
    output = _row(event.get("output"))
    if isinstance(raw, str):
        if raw in _CANCELLED:
            return "cancelled"
        if raw in _FAILED:
            return "failed"
    reason = output.get("reason")
    if output.get("cancelled") is True or reason in ("cancelled", "review_cancelled"):
        return "cancelled"
    if reason in (
        "reviewer_inference_failed",
        "durable_review_open_failed",
        "durable_review_close_failed",
    ):
        return "failed"
    if (
        output.get("verdict") in ("review_unavailable", "unavailable")
        or raw == "unavailable"
    ):
        return "unavailable"
    if isinstance(raw, str) and raw in _COMPLETED:
        return "completed"
    return "running" if raw == "running" else "ended"


class TurnResearchTrace:
    def __init__(self, execution_id):
        self.execution_id = execution_id
        self._items = {}
        self._sources = {}
        self._finished = False
        self._lock = Lock()

    def observe(self, event):
        """Return the observed delta for the existing event, if it has one."""
        kind = event.get("kind")
        name = event.get("type")
        if name in ("notebook_cell_start", "notebook_cell_finished"):
            if event.get("origin") != "agent":
                return None
            record_id = _text(event.get("producing_cell_id"), 128)
            kind = "execution"
        elif name in ("step", "step_update"):
            record_id = _text(event.get("step_id"), 128)
            kind = kind if kind in ("search", "review") else "tool"
            if event.get("kind") == "artifact":
                return None
        else:
            return None
        if not record_id:
            return None
        with self._lock:
            prev = self._items.get(record_id)
            if self._finished or (
                not prev and (name == "step_update" or len(self._items) >= MAX_ACTIVITY)
            ):
                return None
            status = _state(event)
            if prev and prev["status"] != "running" and status == "running":
                return None
            item = {
                "id": record_id,
                "kind": prev["kind"] if prev else kind,
                "status": status,
            }
            language = _text(event.get("language"), 12) or (prev or {}).get("language")
            if item["kind"] == "execution" and language in {"python", "r"}:
                item["language"] = language
            self._items[record_id] = item
            sources = _row(event.get("output")).get("research_sources")
            if (
                item["kind"] == "search"
                and item["status"] == "completed"
                and isinstance(sources, list)
            ):
                self._sources[record_id] = [
                    paper for raw in sources[:50] if (paper := _source(raw))
                ]
            return {
                "execution_id": self.execution_id,
                "item": item,
                **(
                    {"sources": self._sources[record_id]}
                    if record_id in self._sources
                    else {}
                ),
            }

    def finish(self, status):
        with self._lock:
            self._finished = True
            if not self._items:
                return None
            fallback = (
                "failed"
                if status in _FAILED
                else "cancelled"
                if status in _CANCELLED
                else "ended"
            )
            return {
                "execution_id": self.execution_id,
                "activity": [
                    {
                        **item,
                        "status": fallback
                        if item["status"] == "running"
                        else item["status"],
                    }
                    for item in self._items.values()
                ],
                "sources": _merge_sources(
                    paper for papers in self._sources.values() for paper in papers
                ),
            }


@contextmanager
def turn_research_scope(session, execution_id):
    trace = TurnResearchTrace(execution_id)
    session.research_trace = trace
    try:
        yield trace
    finally:
        session.research_trace = None


def mentioned_research_sources(sources, text):
    """Keep the relevant evidence on earlier prose blocks of the same turn."""
    text = " ".join(unquote(text).casefold().split())
    return [
        source
        for source in sources
        if any(
            isinstance(value := source.get(key), str) and value.casefold() in text
            for key in (*_SOURCE_KEYS, "title")
        )
    ]


def message_research_trace(message):
    """Allowlist the stored message projection; never query a shared ledger."""
    if message.get("role") != "assistant":
        return None
    metadata = message.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            return None
    trace = _row(_row(metadata).get("research_trace"))
    execution = _text(trace.get("execution_id"), 128)
    if not execution:
        return None
    out = {"execution_id": execution, "activity": [], "sources": []}
    rows = trace.get("activity")
    if isinstance(rows, list):
        for item in map(_row, rows[:MAX_ACTIVITY]):
            record_id = _text(item.get("id"), 128)
            kind, status = item.get("kind"), item.get("status")
            if (
                record_id
                and isinstance(kind, str)
                and kind in _KINDS
                and isinstance(status, str)
                and status in _STATUSES
            ):
                projected = {"id": record_id, "kind": kind, "status": status}
                if item.get("language") in ("python", "r"):
                    projected["language"] = item["language"]
                out["activity"].append(projected)
    rows = trace.get("sources")
    if isinstance(rows, list):
        out["sources"] = _merge_sources(
            paper for raw in rows[:MAX_SOURCES] if (paper := _source(raw))
        )
    if not (out["activity"] or out["sources"]):
        return None
    if trace.get("inline_only") is True:
        out["inline_only"] = True
    return out
