"""Normalized biomedical adapters: AlphaFold, GTEx, GWAS Catalog, Reactome."""

from __future__ import annotations

import re
import urllib.parse
from typing import Any, Mapping

from . import ConnectorError, Transport, request_json

__all__ = [
    "lookup_alphafold",
    "search_gtex",
    "search_gwas",
    "search_reactome",
]

_ALPHAFOLD = "https://alphafold.ebi.ac.uk/api/prediction"
_GTEX = "https://gtexportal.org/api/v2/expression/medianGeneExpression"
_GWAS = "https://www.ebi.ac.uk/gwas/rest/api"
_REACTOME = "https://reactome.org/ContentService/search/query"
_DEFAULT_TIMEOUT = 30.0


def _clean(value: Any, limit: int = 0) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] if limit else text


def lookup_alphafold(
    uniprot_id: str,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Return the AlphaFold prediction metadata for one UniProt accession."""

    accession = _clean(uniprot_id)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", accession):
        raise ConnectorError("a valid UniProt accession is required")
    payload = request_json(
        f"{_ALPHAFOLD}/{urllib.parse.quote(accession)}",
        transport=transport,
        timeout=timeout,
    )
    rows = payload if isinstance(payload, list) else []
    if not rows or not isinstance(rows[0], Mapping):
        raise ConnectorError(f"AlphaFold has no prediction for {accession}")
    row = rows[0]
    plddt = row.get("globalMetricValue")
    if plddt is None:
        plddt = row.get("plddt")
    return {
        "id": accession,
        "uniprot_id": _clean(row.get("uniprotAccession")) or accession,
        "plddt": plddt,
        "pdb_url": _clean(row.get("pdbUrl")),
        "cif_url": _clean(row.get("cifUrl")),
        "pae_image_url": _clean(row.get("paeImageUrl")),
        "entry_id": _clean(row.get("entryId")),
        "type": "structure",
        "source": "alphafold",
        "url": _clean(row.get("pdbUrl")) or f"https://alphafold.ebi.ac.uk/entry/{accession}",
    }


def search_gtex(
    query: str,
    limit: int = 10,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Read median gene expression rows from the GTEx portal."""

    text = _clean(query)
    if not text:
        raise ConnectorError("GTEx query must not be empty")
    params = urllib.parse.urlencode(
        {"geneSymbol": text, "page": 0, "itemsPerPage": int(limit)}
    )
    payload = request_json(f"{_GTEX}?{params}", transport=transport, timeout=timeout)
    rows = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise ConnectorError("GTEx returned an unexpected schema")
    records: list[dict[str, Any]] = []
    for row in rows[: int(limit)]:
        if not isinstance(row, Mapping):
            continue
        gene = _clean(row.get("geneSymbol") or row.get("gencodeId") or text)
        tissue = _clean(row.get("tissueSiteDetailId") or row.get("tissueSiteDetail"))
        if not gene:
            continue
        records.append(
            {
                "id": f"{gene}:{tissue}" if tissue else gene,
                "gene": gene,
                "tissue": tissue,
                "median": row.get("median"),
                "unit": _clean(row.get("unit")),
                "type": "expression",
                "source": "gtex",
                "url": "https://gtexportal.org/home/gene/" + urllib.parse.quote(gene),
            }
        )
    return records


def _gwas_studies(
    query: str, limit: int, transport: Transport | None, timeout: float
) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({"size": int(limit)})
    payload = request_json(f"{_GWAS}/studies?{params}", transport=transport, timeout=timeout)
    embedded = payload.get("_embedded") if isinstance(payload, Mapping) else None
    rows = embedded.get("studies") if isinstance(embedded, Mapping) else None
    if not isinstance(rows, list):
        raise ConnectorError("GWAS Catalog returned an unexpected schema")
    records: list[dict[str, Any]] = []
    for row in rows[: int(limit)]:
        if not isinstance(row, Mapping):
            continue
        trait = row.get("diseaseTrait") or {}
        trait_name = _clean(trait.get("trait")) if isinstance(trait, Mapping) else _clean(trait)
        publication = row.get("publicationInfo") or {}
        if not trait_name and isinstance(publication, Mapping):
            trait_name = _clean(publication.get("title"))
        if query and trait_name and query.lower() not in trait_name.lower():
            continue
        identifier = _clean(row.get("accessionId"))
        if not identifier:
            continue
        records.append(
            {
                "id": identifier,
                "trait": trait_name,
                "pmid": _clean(publication.get("pubmedId")) if isinstance(publication, Mapping) else "",
                "author": _clean(publication.get("author")) if isinstance(publication, Mapping) else "",
                "sample_size": _clean(row.get("initialSampleSize")),
                "type": "gwas_study",
                "source": "gwas",
                "url": f"https://www.ebi.ac.uk/gwas/studies/{identifier}",
            }
        )
    return records


def _gwas_snps(
    query: str, limit: int, transport: Transport | None, timeout: float
) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({"rsId": query})
    payload = request_json(
        f"{_GWAS}/singleNucleotidePolymorphisms/search/findByRsId?{params}",
        transport=transport,
        timeout=timeout,
    )
    embedded = payload.get("_embedded") if isinstance(payload, Mapping) else None
    rows = embedded.get("singleNucleotidePolymorphisms") if isinstance(embedded, Mapping) else None
    if not isinstance(rows, list):
        return []
    records: list[dict[str, Any]] = []
    for row in rows[: int(limit)]:
        if not isinstance(row, Mapping):
            continue
        rs_id = _clean(row.get("rsId") or query)
        if not rs_id:
            continue
        locations = row.get("locations") or []
        region = ""
        if locations and isinstance(locations[0], Mapping):
            region = _clean(locations[0].get("region")) or _clean(
                locations[0].get("chromosomeName")
            )
        records.append(
            {
                "id": rs_id,
                "rs_id": rs_id,
                "region": region,
                "type": "gwas_variant",
                "source": "gwas",
                "url": f"https://www.ebi.ac.uk/gwas/variants/{rs_id}",
            }
        )
    return records


def search_gwas(
    query: str,
    limit: int = 10,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Search GWAS Catalog by rs id or disease-trait text."""

    text = _clean(query)
    if not text:
        raise ConnectorError("GWAS query must not be empty")
    if text.lower().startswith("rs"):
        records = _gwas_snps(text, int(limit), transport, timeout)
        if records:
            return records
    return _gwas_studies(text, int(limit), transport, timeout)


def search_reactome(
    query: str,
    limit: int = 10,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Search Reactome pathways and entities."""

    text = _clean(query)
    if not text:
        raise ConnectorError("Reactome query must not be empty")
    params = urllib.parse.urlencode({"query": text, "species": "Homo sapiens", "cluster": "true"})
    payload = request_json(f"{_REACTOME}?{params}", transport=transport, timeout=timeout)
    groups = payload.get("results") if isinstance(payload, Mapping) else None
    if not isinstance(groups, list):
        raise ConnectorError("Reactome returned an unexpected schema")
    records: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, Mapping):
            continue
        for entry in group.get("entries") or []:
            if not isinstance(entry, Mapping):
                continue
            identifier = _clean(entry.get("stId"))
            if not identifier:
                continue
            records.append(
                {
                    "id": identifier,
                    "name": _clean(entry.get("name"), 1000) or identifier,
                    "schema_class": _clean(entry.get("schemaClass")),
                    "species": _clean(entry.get("speciesName")),
                    "type": "pathway",
                    "source": "reactome",
                    "url": f"https://reactome.org/content/detail/{identifier}",
                }
            )
            if len(records) >= int(limit):
                return records
    return records
