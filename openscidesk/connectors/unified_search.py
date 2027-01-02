"""One catalog and one search envelope across the scientific catalog."""

from __future__ import annotations

import urllib.parse
from typing import Any, Mapping

from openscidesk.osd.science import ScienceConnectorError, ScienceConnectorService

from . import ConnectorError, ConnectorHTTPError, Transport, request_json
from .bio_extra import lookup_alphafold, search_gtex, search_gwas, search_reactome
from .cache import ConnectorResultCache, make_cache_key, shared_cache_for_store
from .crossref_retraction import (
    _retraction,
    is_doi,
    normalize_doi,
    registration_agency,
    verify_doi,
)
from .extended_catalog import (
    CATEGORIES,
    EXTENDED_IDS,
    SOURCES,
    extended_databases,
    metadata,
    search_extended,
)
from .state import ConnectorPreferences
from .pubmed_pmc import (
    fetch_pmc_fulltext_sections,
    fetch_pubmed_by_pmids,
    normalize_pmid,
    search_pubmed,
)
from .scholarly_extra import search_biorxiv, search_semanticscholar

__all__ = [
    "ALL_CONNECTOR_IDS",
    "CATEGORIES",
    "UnifiedScienceConnector",
    "verify_citation",
]

#: Sources delegated to the host-side science service.  Enabling ``stage10``
#: there is what keeps ClinVar and ClinicalTrials in the same envelope.
DELEGATED_DATABASES: tuple[str, ...] = (
    "zenodo",
    "uniprot",
    "pdb",
    "ensembl",
    "chembl",
    "pubchem",
    "arxiv",
    "openalex",
    "string",
    "bindingdb",
    "clinvar",
    "clinicaltrials",
)

#: Rich adapters owned by this package.  Every one is enabled with no env flag.
RICH_DATABASES: tuple[dict[str, Any], ...] = (
    {
        "id": "pubmed",
        "label": "PubMed",
        "description": "MEDLINE citations with MeSH terms, abstracts, and retraction flags.",
        "domains": ["literature", "biology"],
        "record_type": "article",
    },
    {
        "id": "pmc",
        "label": "PubMed Central",
        "description": "Open-access full text grouped into Methods, Results, and Discussion.",
        "domains": ["literature", "biology"],
        "record_type": "full_text",
    },
    {
        "id": "crossref",
        "label": "CrossRef",
        "description": "DOI metadata and retraction links from Crossref.",
        "domains": ["literature"],
        "record_type": "work",
    },
    {
        "id": "semanticscholar",
        "label": "Semantic Scholar",
        "description": "Scholarly papers with citation counts and retraction flags.",
        "domains": ["literature", "ml"],
        "record_type": "paper",
    },
    {
        "id": "biorxiv",
        "label": "bioRxiv",
        "description": "Life-science preprints indexed through Europe PMC.",
        "domains": ["literature", "biology"],
        "record_type": "preprint",
    },
    {
        "id": "alphafold",
        "label": "AlphaFold DB",
        "description": "Predicted protein structures, pLDDT confidence, and PAE imagery.",
        "domains": ["biology"],
        "record_type": "structure",
    },
    {
        "id": "gtex",
        "label": "GTEx",
        "description": "Median gene expression across human tissues.",
        "domains": ["biology"],
        "record_type": "expression",
    },
    {
        "id": "gwas",
        "label": "GWAS Catalog",
        "description": "Published trait associations and variant records.",
        "domains": ["biology"],
        "record_type": "association",
    },
    {
        "id": "reactome",
        "label": "Reactome",
        "description": "Curated pathway and reaction entities.",
        "domains": ["biology"],
        "record_type": "pathway",
    },
)

RICH_IDS = tuple(item["id"] for item in RICH_DATABASES)
ALL_CONNECTOR_IDS = DELEGATED_DATABASES + RICH_IDS + EXTENDED_IDS


class UnifiedScienceConnector:
    """Expose every built-in database through one predictable interface."""

    def __init__(
        self,
        store: Any = None,
        *,
        enforce_preferences: bool = False,
        preset: str | None = None,
        connector: Any | None = None,
        transport: Transport | None = None,
        timeout: float = 30.0,
        cache: ConnectorResultCache | None = None,
        use_cache: bool = True,
    ) -> None:
        self._connector = connector if connector is not None else ScienceConnectorService(stage10=True)
        self._store = store
        self._preferences = ConnectorPreferences(store)
        self._enforce_preferences = enforce_preferences
        self._preset = preset or ("all" if store is None else "recommended")
        if self._preset not in {"all", "recommended"}:
            raise ConnectorError("preset must be 'recommended' or 'all'")
        self._transport = transport
        self._timeout = float(timeout)
        if cache is not None:
            self._cache: ConnectorResultCache | None = cache
        elif use_cache and transport is None:
            self._cache = shared_cache_for_store(store)
        else:
            self._cache = None

    def _default_enabled(self, identifier: str) -> bool:
        return identifier in ALL_CONNECTOR_IDS and (
            self._preset == "all" or identifier not in EXTENDED_IDS
        )

    def is_enabled(self, identifier: str) -> bool:
        return self._preferences.is_enabled(
            identifier, default_enabled=self._default_enabled(identifier)
        )

    def list_databases(self, domain: str = "all") -> dict[str, Any]:
        selected = str(domain or "all").strip().lower()
        try:
            delegated = self._connector.list_databases()["databases"]
        except (ScienceConnectorError, AttributeError):
            delegated = []
        rows = [row for row in delegated if row.get("id") in DELEGATED_DATABASES]
        preferences = self._preferences.to_dict()["enabled"]
        database_rows = []
        for row in (*rows, *RICH_DATABASES, *extended_databases()):
            identifier = row["id"]
            default = self._default_enabled(identifier)
            item = {**row, **metadata(identifier, default_enabled=default)}
            if selected in ("all", item["category"]) or selected in item["domains"]:
                item["enabled"] = preferences.get(identifier, default)
                database_rows.append(item)
        return {
            "domain": selected,
            "count": len(database_rows),
            "databases": database_rows,
            "result_schema": {
                "id": "stable source identifier",
                "title": "human-readable record title",
                "url": "canonical public record URL",
                "type": "normalized record kind",
                "source": "connector identifier",
            },
        }

    def search(
        self,
        database: str,
        query: str,
        limit: int = 10,
        filters: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        identifier = str(database or "").strip().lower()
        text = " ".join(str(query or "").split())
        if not text:
            raise ConnectorError("search query must not be empty")
        requested = int(limit)
        if not 1 <= requested <= 50:
            raise ConnectorError("search limit must be between 1 and 50")
        values = dict(filters or {})

        if identifier not in ALL_CONNECTOR_IDS:
            raise ConnectorError(
                f"unknown database {identifier!r}; choose one of: "
                + ", ".join(ALL_CONNECTOR_IDS)
            )
        enabled = self.is_enabled(identifier)
        if self._enforce_preferences and not enabled:
            raise ConnectorError(f"connector '{identifier}' is disabled in Settings")

        cache_key = (
            make_cache_key("search", identifier, text, requested, values)
            if self._cache is not None
            else None
        )
        if cache_key is not None and self._cache is not None:
            hit = self._cache.get(cache_key)
            if hit is not None:
                hit["enabled"] = enabled
                hit["cached"] = True
                return hit

        if identifier in DELEGATED_DATABASES:
            result = self._connector.search(
                identifier,
                text,
                limit=requested,
                filters=values,
                timeout=self._timeout,
            )
            result = dict(result)
            result["enabled"] = enabled
            result["delegated"] = True
            if cache_key is not None and self._cache is not None:
                self._cache.set(cache_key, result, ttl_s=900.0)
            return result

        if identifier in EXTENDED_IDS:
            records = search_extended(
                identifier,
                text,
                requested,
                transport=self._transport,
                timeout=self._timeout,
            )
            label = SOURCES[identifier].label
        else:
            records = self._search_rich(identifier, text, requested, values)
            label = next(
                item["label"] for item in RICH_DATABASES if item["id"] == identifier
            )
        payload = {
            "database": identifier,
            "source": label,
            "query": text,
            "count": len(records[:requested]),
            "results": records[:requested],
            "enabled": enabled,
            "delegated": False,
        }
        if cache_key is not None and self._cache is not None:
            self._cache.set(cache_key, payload, ttl_s=900.0)
        return payload

    def _search_rich(
        self,
        database: str,
        query: str,
        limit: int,
        filters: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        transport = self._transport
        timeout = self._timeout
        if database == "pubmed":
            return search_pubmed(
                query,
                limit=limit,
                year_from=filters.get("year_from"),
                year_to=filters.get("year_to"),
                transport=transport,
                timeout=timeout,
            )
        if database == "pmc":
            if query.upper().startswith("PMC") or query.isdigit():
                record = fetch_pmc_fulltext_sections(query, transport=transport, timeout=timeout)
                return [record]
            return search_pubmed(
                query + ' AND "free full text"[sb]',
                limit=limit,
                transport=transport,
                timeout=timeout,
            )
        if database == "crossref":
            return self._search_crossref(query, limit, transport, timeout)
        if database == "semanticscholar":
            return search_semanticscholar(query, limit=limit, transport=transport, timeout=timeout)
        if database == "biorxiv":
            return search_biorxiv(query, limit=limit, transport=transport, timeout=timeout)
        if database == "alphafold":
            return [lookup_alphafold(query, transport=transport, timeout=timeout)]
        if database == "gtex":
            return search_gtex(query, limit=limit, transport=transport, timeout=timeout)
        if database == "gwas":
            return search_gwas(query, limit=limit, transport=transport, timeout=timeout)
        if database == "reactome":
            return search_reactome(query, limit=limit, transport=transport, timeout=timeout)
        raise ConnectorError(f"unknown database {database!r}")

    def _normalize_crossref_row(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        doi = normalize_doi(row.get("DOI"))
        if not doi:
            return None
        title = row.get("title") or []
        title_text = " ".join(
            str((title[0] if isinstance(title, list) and title else title) or "").split()
        )
        authors = []
        for author in row.get("author") or []:
            if isinstance(author, Mapping):
                name = str(author.get("family") or author.get("name") or "").strip()
                if author.get("given"):
                    name = f"{name}, {author['given']}".strip(", ")
                if name:
                    authors.append(name)
        is_retracted, detail = _retraction(row, title_text)
        date_parts = (row.get("issued") or {}).get("date-parts") or [[]]
        first_date = date_parts[0] if isinstance(date_parts, list) and date_parts else []
        year = str(first_date[0] or "") if isinstance(first_date, list) and first_date else ""
        container = row.get("container-title") or []
        journal = " ".join(
            str(
                (container[0] if isinstance(container, list) and container else container)
                or ""
            ).split()
        )
        return {
            "id": doi,
            "doi": doi,
            "title": title_text or doi,
            "authors": authors,
            "year": year,
            "journal": journal,
            "is_retracted": is_retracted,
            "is_retraction_notice": bool(detail) and not is_retracted,
            "retraction_detail": detail,
            "type": str(row.get("type") or "work"),
            "source": "crossref",
            "url": str(row.get("URL") or f"https://doi.org/{doi}"),
        }

    def _search_crossref(
        self,
        query: str,
        limit: int,
        transport: Transport | None,
        timeout: float,
    ) -> list[dict[str, Any]]:
        candidate_doi = normalize_doi(query)
        if is_doi(candidate_doi):
            try:
                payload = request_json(
                    f"https://api.crossref.org/works/{urllib.parse.quote(candidate_doi, safe='')}",
                    transport=transport,
                    timeout=timeout,
                )
            except ConnectorHTTPError as exc:
                if exc.status == 404:
                    return []
                raise
            message = payload.get("message") if isinstance(payload, Mapping) else None
            if not isinstance(message, Mapping):
                raise ConnectorError("CrossRef returned an unexpected search schema")
            record = self._normalize_crossref_row(message)
            return [record] if record is not None else []
        params = urllib.parse.urlencode({"query": query, "rows": int(limit)})
        payload = request_json(
            f"https://api.crossref.org/works?{params}",
            transport=transport,
            timeout=timeout,
        )
        message = payload.get("message") if isinstance(payload, Mapping) else None
        rows = message.get("items") if isinstance(message, Mapping) else None
        if not isinstance(rows, list):
            raise ConnectorError("CrossRef returned an unexpected search schema")
        records: list[dict[str, Any]] = []
        for row in rows[: int(limit)]:
            if not isinstance(row, Mapping):
                continue
            record = self._normalize_crossref_row(row)
            if record is not None:
                records.append(record)
        return records

    def verify_citation(self, id_type: str, value: str) -> dict[str, Any]:
        """Verify one DOI or PMID and return a flattened evidence record."""

        kind = str(id_type or "").strip().lower()
        identifier = str(value or "").strip()
        if not identifier:
            raise ConnectorError("citation value must not be empty")
        if kind in {"pmid", "pubmed"}:
            norm_kind = "pmid"
        elif kind == "doi":
            norm_kind = "doi"
        else:
            raise ConnectorError("id_type must be 'doi' or 'pmid'")

        canonical_pmid = normalize_pmid(identifier) if norm_kind == "pmid" else None
        canonical_doi = normalize_doi(identifier) if norm_kind == "doi" else ""
        cache_ident = (
            canonical_pmid
            if canonical_pmid is not None
            else (canonical_doi or identifier)
        )
        cache_key = (
            make_cache_key("verify_citation", norm_kind, cache_ident)
            if self._cache is not None
            else None
        )
        if cache_key is not None and self._cache is not None:
            hit = self._cache.get(cache_key)
            if hit is not None:
                hit["cached"] = True
                hit["value"] = identifier
                return hit

        if norm_kind == "doi":
            try:
                record = verify_doi(identifier, transport=self._transport, timeout=self._timeout)
            except ConnectorError as exc:
                if str(exc).startswith("DOI not found:"):
                    agency = registration_agency(
                        identifier, transport=self._transport, timeout=self._timeout
                    )
                    if agency:
                        doi = normalize_doi(identifier)
                        # Only the agency's own records could name a retraction.
                        registered = {
                            "exists": True,
                            "verified": True,
                            "is_retracted": None,
                            "id_type": "doi",
                            "value": identifier,
                            "doi": doi,
                            "url": f"https://doi.org/{doi}",
                            "registration_agency": agency,
                            "source": "crossref",
                        }
                        if cache_key is not None and self._cache is not None:
                            self._cache.set(cache_key, registered, ttl_s=86400.0)
                        return registered
                    missing = {"exists": False, "verified": False, "is_retracted": False, "id_type": "doi", "value": identifier}
                    if cache_key is not None and self._cache is not None:
                        self._cache.set(cache_key, missing, ttl_s=300.0)
                    return missing
                raise
        else:
            if canonical_pmid is None:
                missing = {"exists": False, "verified": False, "is_retracted": False, "id_type": "pmid", "value": identifier, "error": "invalid_pmid"}
                if cache_key is not None and self._cache is not None:
                    self._cache.set(cache_key, missing, ttl_s=300.0)
                return missing
            fetched = fetch_pubmed_by_pmids(
                [canonical_pmid],
                transport=self._transport,
                timeout=self._timeout,
            )
            record = fetched.get(canonical_pmid)
            if not record:
                missing = {"exists": False, "verified": False, "is_retracted": False, "id_type": "pmid", "value": identifier}
                if cache_key is not None and self._cache is not None:
                    self._cache.set(cache_key, missing, ttl_s=300.0)
                return missing
        result = dict(record)
        result.update({"exists": True, "verified": True, "id_type": norm_kind, "value": identifier})
        if cache_key is not None and self._cache is not None:
            self._cache.set(cache_key, result, ttl_s=86400.0)
        return result

    def prefetch_pmids(self, pmids: list[str] | tuple[str, ...]) -> int:
        """Batch-fetch uncached numeric PMIDs and seed the per-PMID citation cache.

        Any PMID omitted from the batch response is left uncached so the single
        lookup path decides whether it is genuinely absent or transiently missed.
        """
        if self._cache is None:
            return 0
        uncached: list[str] = []
        seen: set[str] = set()
        for raw in pmids:
            ident = normalize_pmid(raw)
            if ident is None or ident in seen:
                continue
            seen.add(ident)
            cache_key = make_cache_key("verify_citation", "pmid", ident)
            if self._cache.get(cache_key) is None:
                uncached.append(ident)
        if len(uncached) < 2:
            return 0
        fetched = fetch_pubmed_by_pmids(
            uncached, transport=self._transport, timeout=self._timeout
        )
        seeded = 0
        for ident, record in fetched.items():
            cache_key = make_cache_key("verify_citation", "pmid", ident)
            result = dict(record)
            result.update(
                {"exists": True, "verified": True, "id_type": "pmid", "value": ident}
            )
            self._cache.set(cache_key, result, ttl_s=86400.0)
            seeded += 1
        return seeded


def verify_citation(id_type: str, value: str, **kwargs: Any) -> dict[str, Any]:
    """Module-level convenience wrapper for deterministic gates."""

    return UnifiedScienceConnector(**kwargs).verify_citation(id_type, value)


def prefetch_pmids(pmids: list[str] | tuple[str, ...], **kwargs: Any) -> int:
    """Module-level convenience wrapper to batch-prefetch PMIDs into cache."""

    return UnifiedScienceConnector(**kwargs).prefetch_pmids(pmids)
