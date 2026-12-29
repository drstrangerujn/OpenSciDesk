"""Normalized biomedical adapters: AlphaFold, GTEx, GWAS Catalog, Reactome."""

from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any, Mapping

from . import ConnectorError, ConnectorHTTPError, Transport, request_json

__all__ = [
    "lookup_alphafold",
    "search_gtex",
    "search_gwas",
    "search_reactome",
]

_ALPHAFOLD = "https://alphafold.ebi.ac.uk/api/prediction"
_GTEX = "https://gtexportal.org/api/v2"
#: A GTEx release holds the gene ids of one GENCODE version; mixing them finds nothing.
_GTEX_DATASET, _GTEX_GENCODE = "gtex_v10", "v39"
_GWAS = "https://www.ebi.ac.uk/gwas/rest/api/v2"
_TAG = re.compile(r"</?[A-Za-z][^<>]*>")
_REACTOME = "https://reactome.org/ContentService/search/query"
_DEFAULT_TIMEOUT = 30.0


def _clean(value: Any, limit: int = 0) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] if limit else text


def _plain(value: Any, limit: int = 0) -> str:
    """Text without the markup Reactome puts around the words it matched."""
    return _clean(html.unescape(_TAG.sub("", str(value or ""))), limit)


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


def _gtex_rows(
    endpoint: str, params: Mapping[str, Any], transport: Transport | None, timeout: float
) -> list[Mapping[str, Any]]:
    payload = request_json(
        f"{_GTEX}/{endpoint}?{urllib.parse.urlencode(params)}",
        transport=transport,
        timeout=timeout,
    )
    rows = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise ConnectorError("GTEx returned an unexpected schema")
    return [row for row in rows if isinstance(row, Mapping)]


def search_gtex(
    query: str,
    limit: int = 10,
    transport: Transport | None = None,
    *,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Read the tissues with the highest median expression of one gene."""

    text = _clean(query)
    if not text:
        raise ConnectorError("GTEx query must not be empty")
    genes = _gtex_rows(
        "reference/gene",
        {
            "geneId": text,
            "gencodeVersion": _GTEX_GENCODE,
            "genomeBuild": "GRCh38/hg38",
        },
        transport,
        timeout,
    )
    gencode_ids = [
        _clean(row.get("gencodeId")) for row in genes if row.get("gencodeId")
    ]
    if not gencode_ids:
        return []
    rows = _gtex_rows(
        "expression/medianGeneExpression",
        {
            "gencodeId": gencode_ids[0],
            "datasetId": _GTEX_DATASET,
            "page": 0,
            "itemsPerPage": 250,
        },
        transport,
        timeout,
    )
    rows.sort(key=lambda row: -float(row.get("median") or 0))
    records: list[dict[str, Any]] = []
    for row in rows[: int(limit)]:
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
                "dataset": _clean(row.get("datasetId")) or _GTEX_DATASET,
                "type": "expression",
                "source": "gtex",
                "url": "https://gtexportal.org/home/gene/" + urllib.parse.quote(gene),
            }
        )
    return records


def _gwas_studies(
    query: str, limit: int, transport: Transport | None, timeout: float
) -> list[dict[str, Any]]:
    rows: list[Any] = []
    # Both filters want a whole name. The ontology term also finds studies that
    # worded their trait differently.
    for field in ("disease_trait", "efo_trait"):
        params = urllib.parse.urlencode({field: query, "size": limit})
        payload = request_json(
            f"{_GWAS}/studies?{params}", transport=transport, timeout=timeout
        )
        if not isinstance(payload, Mapping) or "page" not in payload:
            raise ConnectorError("GWAS Catalog returned an unexpected schema")
        # A search without a hit has no `_embedded`.
        embedded = payload.get("_embedded") or {}
        rows = embedded.get("studies") or [] if isinstance(embedded, Mapping) else []
        if rows:
            break
    records: list[dict[str, Any]] = []
    for row in rows[:limit]:
        identifier = _clean(row.get("accession_id")) if isinstance(row, Mapping) else ""
        if not identifier:
            continue
        records.append(
            {
                "id": identifier,
                "trait": _clean(row.get("disease_trait")),
                "pmid": _clean(row.get("pubmed_id")),
                "sample_size": _clean(row.get("initial_sample_size")),
                "type": "gwas_study",
                "source": "gwas",
                "url": f"https://www.ebi.ac.uk/gwas/studies/{identifier}",
            }
        )
    return records


def _gwas_snps(
    query: str, transport: Transport | None, timeout: float
) -> list[dict[str, Any]]:
    try:
        row = request_json(
            f"{_GWAS}/single-nucleotide-polymorphisms/{query.lower()}",
            transport=transport,
            timeout=timeout,
        )
    except ConnectorHTTPError as error:
        if error.status == 404:
            return []
        raise
    if not isinstance(row, Mapping) or not row.get("rs_id"):
        raise ConnectorError("GWAS Catalog returned an unexpected schema")
    rs_id = _clean(row["rs_id"])
    region = ""
    for location in row.get("locations") or []:
        if isinstance(location, Mapping):
            band = location.get("region")
            region = _clean(band.get("name")) if isinstance(band, Mapping) else ""
            region = region or _clean(location.get("chromosome_name"))
            break
    return [
        {
            "id": rs_id,
            "rs_id": rs_id,
            "region": region,
            "type": "gwas_variant",
            "source": "gwas",
            "url": f"https://www.ebi.ac.uk/gwas/variants/{rs_id}",
        }
    ]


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
    if re.fullmatch(r"rs\d+", text, re.IGNORECASE):
        return _gwas_snps(text, transport, timeout)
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
                    "name": _plain(entry.get("name"), 1000) or identifier,
                    "schema_class": _clean(entry.get("exactType")),
                    "species": ", ".join(map(str, entry.get("species") or [])),
                    "type": "pathway",
                    "source": "reactome",
                    "url": f"https://reactome.org/content/detail/{identifier}",
                }
            )
            if len(records) >= int(limit):
                return records
    return records
