"""Deduplicated literature ledger with BibTeX and RIS export."""

from __future__ import annotations

import json
import re
import threading
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Mapping

from .crossref_retraction import bibtex_from_record, bibtex_key, normalize_doi

__all__ = ["LiteratureLedger", "first_author", "normalized_title"]

_PREPRINT_SOURCES = {"biorxiv", "medrxiv", "arxiv"}


def _clean(value: Any, limit: int = 0) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] if limit else text


_MIN_TITLE_ONLY_CHARS = 8
_RIS_LAST_INITIALS_RE = re.compile(r"^(.+?)\s+([A-Z]{1,4})$")
_COLLECTIVE_AND_RE = re.compile(r"\s+and\s+", re.IGNORECASE)


def normalized_title(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[\W_]+", " ", text, flags=re.UNICODE).strip()


def first_author(record: Mapping[str, Any]) -> str:
    authors = record.get("authors") or []
    if not authors:
        return ""
    author = authors[0]
    if isinstance(author, Mapping):
        value = author.get("family") or author.get("name") or ""
    else:
        value = str(author)
    text = unicodedata.normalize("NFKC", str(value).split(",")[0]).casefold()
    return re.sub(r"[\W_]+", "", text, flags=re.UNICODE)


def _format_ris_author(author: str, collective_set: set[str]) -> str:
    name = _clean(author)
    if not name or "," in name:
        return name
    if name.casefold() in collective_set or _COLLECTIVE_AND_RE.search(name):
        return name
    match = _RIS_LAST_INITIALS_RE.fullmatch(name)
    if match:
        return f"{match.group(1)}, {match.group(2)}"
    return name


class LiteratureLedger:
    """Merge hits from many databases without double-counting one paper."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self._entries: list[dict[str, Any]] = []
        self._index: dict[str, int] = {}
        self._lock = threading.RLock()
        if self.path is not None and self.path.exists():
            self.load(self.path)

    # --- reading ---------------------------------------------------------
    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self):
        return iter(self._entries)

    @property
    def entries(self) -> list[dict[str, Any]]:
        return list(self._entries)

    def sources(self) -> list[str]:
        seen: list[str] = []
        for entry in self._entries:
            for source in entry.get("sources") or []:
                if source not in seen:
                    seen.append(source)
        return seen

    # --- merging ---------------------------------------------------------
    @staticmethod
    def _title_key(record: Mapping[str, Any]) -> str:
        title = normalized_title(record.get("title"))
        author = first_author(record)
        year = re.sub(r"[^0-9]", "", str(record.get("year") or ""))
        if not title:
            return ""
        if not author and len(title.replace(" ", "")) < _MIN_TITLE_ONLY_CHARS:
            return ""
        return f"t:{title}|{author}|{year}"

    @staticmethod
    def _different_works(
        key: str, existing: Mapping[str, Any], incoming: Mapping[str, Any]
    ) -> bool:
        """Two works that only share a title such as "Correction".

        With an author the same title is the same work, for example a preprint
        and its journal version. Without one, different identifiers decide.
        """
        if not key.startswith("t:") or first_author(incoming):
            return False
        return any(
            existing.get(name) and incoming.get(name) and existing[name] != incoming[name]
            for name in ("doi", "pmid")
        )

    @staticmethod
    def _keys(record: Mapping[str, Any]) -> list[str]:
        keys: list[str] = []
        doi = normalize_doi(record.get("doi"))
        if doi:
            keys.append(f"doi:{doi}")
        pmid = _clean(record.get("pmid"))
        if pmid:
            keys.append(f"pmid:{pmid}")
        title_key = LiteratureLedger._title_key(record)
        if title_key:
            keys.append(title_key)
        return keys

    @staticmethod
    def _evidence_tier(record: Mapping[str, Any]) -> str | None:
        if record.get("is_retracted"):
            return "retracted"
        source = _clean(record.get("source")).lower()
        kind = _clean(record.get("type")).lower()
        pub_types = " ".join(str(item) for item in record.get("pub_types") or []).lower()
        if source in _PREPRINT_SOURCES or kind == "preprint" or "preprint" in pub_types:
            return "preprint"
        # Index membership and journal publication alone do not certify peer review.
        return "peer_reviewed" if record.get("peer_reviewed") is True else None

    @staticmethod
    def _normalized(record: Mapping[str, Any], source: str | None) -> dict[str, Any]:
        item = dict(record)
        item["doi"] = normalize_doi(item.get("doi"))
        item["pmid"] = _clean(item.get("pmid"))
        item["title"] = _clean(item.get("title"), 2000)
        item["authors"] = [
            _clean(author.get("name") if isinstance(author, Mapping) else author)
            for author in item.get("authors") or []
        ]
        if isinstance(item.get("collective_authors"), (list, tuple)):
            collective = [_clean(c) for c in item["collective_authors"] if _clean(c)]
            if collective:
                item["collective_authors"] = collective
            else:
                item.pop("collective_authors", None)
        item["authors"] = [name for name in item["authors"] if name]
        item["year"] = _clean(item.get("year"))
        item["journal"] = _clean(item.get("journal") or item.get("container_title") or item.get("venue"))
        item["url"] = _clean(item.get("url"))
        item["abstract"] = _clean(item.get("abstract"), 12000)
        retracted = item.get("is_retracted")
        item["is_retracted"] = retracted if isinstance(retracted, bool) else None
        raw_sources = item.get("sources")
        if not isinstance(raw_sources, (list, tuple)):
            raw_sources = ()
        stored_sources: list[str] = []
        for value in raw_sources:
            name = _clean(value).lower()
            if name and name not in stored_sources:
                stored_sources.append(name)
        primary = _clean(source or item.get("source") or "").lower()
        if not primary:
            primary = stored_sources[0] if stored_sources else "unknown"
        if primary not in stored_sources:
            stored_sources.insert(0, primary)
        item["source"] = primary
        item["sources"] = stored_sources
        item["evidence_tier"] = LiteratureLedger._evidence_tier(item)
        return item

    @staticmethod
    def _merge(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
        for key in (
            "doi",
            "pmid",
            "pmcid",
            "title",
            "year",
            "journal",
            "abstract",
            "url",
            "retraction_detail",
        ):
            if not existing.get(key) and incoming.get(key):
                existing[key] = incoming[key]
        if incoming.get("is_retracted") and not existing.get("is_retracted"):
            existing["is_retracted"] = True
        if incoming.get("peer_reviewed") is True:
            existing["peer_reviewed"] = True
        existing["authors"] = existing.get("authors") or incoming.get("authors") or []
        if not existing.get("collective_authors") and incoming.get("collective_authors"):
            existing["collective_authors"] = list(incoming["collective_authors"])
        merged_sources = list(existing.get("sources") or [])
        for source in incoming.get("sources") or []:
            if source not in merged_sources:
                merged_sources.append(source)
        existing["sources"] = merged_sources
        existing["evidence_tier"] = LiteratureLedger._evidence_tier(existing)

    def add(self, record: Mapping[str, Any], source: str | None = None) -> dict[str, Any]:
        """Add one record, merging it into an overlapping existing entry."""

        if not isinstance(record, Mapping):
            raise TypeError("ledger records must be mappings")
        normalized = self._normalized(record, source)
        with self._lock:
            found: int | None = None
            for key in self._keys(normalized):
                if key in self._index and not self._different_works(
                    key, self._entries[self._index[key]], normalized
                ):
                    found = self._index[key]
                    break
            if found is None:
                self._entries.append(normalized)
                found = len(self._entries) - 1
            else:
                self._merge(self._entries[found], normalized)
            for key in self._keys(self._entries[found]):
                self._index[key] = found
            return dict(self._entries[found])

    def extend(self, records: Iterable[Mapping[str, Any]], source: str | None = None) -> list[dict[str, Any]]:
        return [self.add(record, source=source) for record in records]

    def add_result(self, result: Mapping[str, Any], source: str | None = None) -> list[dict[str, Any]]:
        source = source or _clean(result.get("database") or result.get("source"))
        return self.extend(result.get("results") or [], source=source or None)

    # --- persistence -----------------------------------------------------
    def save(self, path: str | Path | None = None) -> Path:
        target = Path(path) if path else self.path
        if target is None:
            raise ValueError("a ledger path is required")
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            payload = "".join(
                json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n"
                for entry in self._entries
            )
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(payload, encoding="utf-8")
        temporary.replace(target)
        self.path = target
        return target

    def load(self, path: str | Path | None = None) -> "LiteratureLedger":
        target = Path(path) if path else self.path
        if target is None:
            raise ValueError("a ledger path is required")
        if not target.exists():
            return self
        with self._lock:
            self._entries = []
            self._index = {}
            for line in target.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except (TypeError, ValueError):
                    continue
                if isinstance(record, dict):
                    self.add(record, source=_clean(record.get("source")) or None)
        self.path = target
        return self

    # --- exports ---------------------------------------------------------
    def export_bibtex(self) -> str:
        with self._lock:
            entries = []
            used: set[str] = set()
            for entry in self._entries:
                key = wanted = bibtex_key(entry)
                number = 1
                while key in used:  # BibTeX drops an entry whose key it knows
                    number += 1
                    key = f"{wanted}-{number}"
                used.add(key)
                entries.append(bibtex_from_record(entry, key=key))
        return "\n".join(entry.rstrip("\n") for entry in entries if entry) + ("\n" if entries else "")

    def export_ris(self) -> str:
        blocks: list[str] = []
        with self._lock:
            for entry in self._entries:
                kind = "UNPB" if entry.get("evidence_tier") == "preprint" else "JOUR"
                lines = [f"TY  - {kind}", f"TI  - {entry.get('title') or ''}"]
                collective_set = {
                    _clean(c).casefold()
                    for c in (entry.get("collective_authors") or ())
                    if _clean(c)
                }
                for author in entry.get("authors") or []:
                    lines.append(f"AU  - {_format_ris_author(author, collective_set)}")
                if entry.get("year"):
                    lines.append(f"PY  - {entry['year']}")
                if entry.get("journal"):
                    lines.append(f"JO  - {entry['journal']}")
                if entry.get("doi"):
                    lines.append(f"DO  - {entry['doi']}")
                if entry.get("url"):
                    lines.append(f"UR  - {entry['url']}")
                if entry.get("abstract"):
                    lines.append(f"AB  - {entry['abstract']}")
                if entry.get("evidence_tier"):
                    lines.append(f"KW  - {entry['evidence_tier']}")
                if entry.get("is_retracted"):
                    lines.append("N1  - Retracted")
                lines.append("ER  - ")
                blocks.append("\n".join(lines))
        return "\n\n".join(blocks) + ("\n" if blocks else "")

    def to_dicts(self) -> list[dict[str, Any]]:
        return self.entries
