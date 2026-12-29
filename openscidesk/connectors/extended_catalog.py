"""Public scientific sources with bounded, injectable request adapters."""

from __future__ import annotations

import csv
import html
import io
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import quote, urlencode, urlsplit

from . import ConnectorError, ConnectorHTTPError, Transport, request_json, request_text
from .scholarly_extra import search_medrxiv

CATEGORIES = {
    "literature": ("文献与预印本检索", "Literature & Preprints"),
    "genomics": ("基因组、基因调控与变异", "Genomics, Regulation & Variation"),
    "omics": ("单细胞、表达与肿瘤多组学", "Single-cell, Expression & Cancer Omics"),
    "proteins": ("蛋白结构、通路与功能", "Protein Structure, Pathways & Function"),
    "medchem_clinical": (
        "药化、代谢组与临床监管",
        "Medicinal Chemistry, Metabolomics & Clinical",
    ),
    "repositories": (
        "开放科学数据仓库、专利与宏观数据",
        "Data Repositories, Patents & Economics",
    ),
}
_CATEGORY_MEMBERS = {
    "literature": "pubmed pmc crossref semanticscholar openalex biorxiv arxiv medrxiv europepmc doaj hal opencitations",
    "genomics": "ensembl clinvar gwas gnomad ucsc ncbi_gene ncbi_datasets jaspar encode regulomedb monarch clinpgx",
    "omics": "gtex cellxgene geo ena arrayexpress cbioportal icgc_argo hpa",
    "proteins": "uniprot pdb alphafold string reactome interpro pdbe cath intact kegg quickgo ols",
    "medchem_clinical": "chembl pubchem bindingdb clinicaltrials openfda opentargets dgidb dailymed rxnorm metabolomics_workbench chebi",
    "repositories": "zenodo figshare dryad osf dataverse patentsview worldbank",
}
CATEGORY_BY_ID = {
    identifier: category
    for category, members in _CATEGORY_MEMBERS.items()
    for identifier in members.split()
}
_CATEGORY_DOMAINS = {
    "literature": ("literature",),
    "genomics": ("biology",),
    "omics": ("biology",),
    "proteins": ("biology",),
    "medchem_clinical": ("biology", "chemistry"),
    "repositories": (),
}


@dataclass(frozen=True)
class Source:
    label: str
    kind: str
    hint: str
    endpoint: str
    params: Mapping[str, Any]
    rows: str
    id_field: str
    title_field: str
    record_url: str
    url_field: str = ""


# Dotted field names follow upstream JSON envelopes. URL templates receive
# escaped path components, while query strings are assembled with urlencode.
# fmt: off
SOURCES = {
    "medrxiv": Source("medRxiv", "preprint", "Preprint keywords",
                      "", {}, "", "", "", ""),
    "europepmc": Source("Europe PMC", "article", "Citation keywords or Europe PMC query",
        "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
        {"query": "{query}", "format": "json", "pageSize": "{limit}"},
        "resultList.result", "id", "title", "https://europepmc.org/article/{source}/{id}"),
    "doaj": Source("DOAJ", "article", "Open-access article keywords",
        "https://doaj.org/api/search/articles/{query}", {"pageSize": "{limit}"},
        "results", "id", "bibjson.title", "https://doaj.org/article/{id}"),
    "hal": Source("HAL", "work", "Scholarly work keywords",
        "https://api.archives-ouvertes.fr/search/",
        {"q": "{query}", "rows": "{limit}", "fl": "halId_s,title_s,uri_s"},
        "response.docs", "halId_s", "title_s", "https://hal.science/{id}", "uri_s"),
    "opencitations": Source("OpenCitations", "work", "Exact DOI for bibliographic metadata",
        "https://api.opencitations.net/meta/v1/metadata/doi:{query}", {},
        "", "id", "title", "https://doi.org/{query}"),
    "gnomad": Source("gnomAD", "gene", "Exact human gene symbol",
        "https://gnomad.broadinstitute.org/api", {}, "data.gene", "gene_id", "symbol",
        "https://gnomad.broadinstitute.org/gene/{id}?dataset=gnomad_r4"),
    "ucsc": Source("UCSC Genome Browser", "genomic_region", "Gene symbol or genomic region in hg38",
        "https://api.genome.ucsc.edu/search", {"genome": "hg38", "search": "{query}"},
        "positionMatches.*.matches", "position", "posName|hgFindMatches", "https://genome.ucsc.edu/cgi-bin/hgTracks?db=hg38&position={id}"),
    "ncbi_gene": Source("NCBI Gene", "gene", "Gene symbol, accession or name",
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
        {"db": "gene", "term": "{query}", "retmax": "{limit}", "retmode": "json", "sort": "relevance"},
        "esearchresult.idlist", "", "", "https://www.ncbi.nlm.nih.gov/gene/{id}"),
    "ncbi_datasets": Source("NCBI Datasets", "genome_assembly", "Taxon name or taxonomy ID",
        "https://api.ncbi.nlm.nih.gov/datasets/v2/genome/taxon/{query}/dataset_report",
        {"page_size": "{limit}"}, "reports", "accession", "assembly_info.assembly_name",
        "https://www.ncbi.nlm.nih.gov/datasets/genome/{id}/"),
    "jaspar": Source("JASPAR", "binding_profile", "Transcription factor name or matrix ID",
        "https://jaspar.elixir.no/api/v1/matrix/", {"search": "{query}", "page_size": "{limit}", "format": "json"},
        "results", "matrix_id", "name", "https://jaspar.elixir.no/matrix/{id}/"),
    "encode": Source("ENCODE", "experiment", "Assay, biosample or experiment accession",
        "https://www.encodeproject.org/search/",
        {"type": "Experiment", "searchTerm": "{query}", "limit": "{limit}", "format": "json"},
        "@graph", "accession", "description", "https://www.encodeproject.org/experiments/{id}/"),
    "regulomedb": Source("RegulomeDB", "regulatory_variant", "dbSNP rsID or genomic region (hg38)",
        "https://api.regulomedb.org/summary/",
        {"regions": "{query}", "genome": "GRCh38", "format": "json", "limit": "{limit}"},
        "variants", "spdi|hgvs", "rsids|hgvs", "https://regulomedb.org/summary?regions={query}&genome=GRCh38"),
    "monarch": Source("Monarch Initiative", "ontology_entity", "Disease, phenotype or gene name",
        "https://api.monarchinitiative.org/v3/api/search", {"q": "{query}", "limit": "{limit}"},
        "items", "id", "name", "https://monarchinitiative.org/{category}/{id}"),
    "clinpgx": Source("ClinPGx", "gene", "Exact pharmacogenomics gene symbol",
        "https://api.clinpgx.org/v1/data/gene", {"symbol": "{query}"},
        "data", "id", "symbol", "https://www.clinpgx.org/gene/{id}"),
    "cellxgene": Source("CELLxGENE Discover", "collection", "Public collection title or description keywords",
        "https://api.cellxgene.cziscience.com/curation/v1/collections", {},
        "", "collection_id", "name", "https://cellxgene.cziscience.com/collections/{id}"),
    "geo": Source("NCBI GEO", "expression_study", "Expression study keywords or GSE accession",
        "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
        {"db": "gds", "term": "{query}", "retmax": "{limit}", "retmode": "json"},
        "esearchresult.idlist", "", "", "https://www.ncbi.nlm.nih.gov/gds/?term={id}%5Buid%5D"),
    "ena": Source("European Nucleotide Archive", "study", "Study title keywords",
        "https://www.ebi.ac.uk/ena/portal/api/search",
        {"result": "study", "query": 'study_title="*{query}*"', "fields": "study_accession,study_title,study_description",
         "format": "json", "limit": "{limit}"},
        "", "study_accession", "study_title", "https://www.ebi.ac.uk/ena/browser/view/{id}"),
    "arrayexpress": Source("ArrayExpress (BioStudies)", "expression_study", "Functional genomics study keywords",
        "https://www.ebi.ac.uk/biostudies/api/v1/arrayexpress/search",
        {"query": "{query}", "pageSize": "{limit}"}, "hits", "accession", "title",
        "https://www.ebi.ac.uk/biostudies/arrayexpress/studies/{id}"),
    "cbioportal": Source("cBioPortal", "cancer_study", "Public study name, cancer type or study ID",
        "https://www.cbioportal.org/api/studies",
        {"projection": "SUMMARY", "pageSize": 500, "pageNumber": 0}, "", "studyId", "name",
        "https://www.cbioportal.org/study/summary?id={id}"),
    "icgc_argo": Source("ICGC ARGO", "clinical_schema", "Public clinical data dictionary keywords",
        "https://clinical.platform.icgc-argo.org/dictionary", {}, "schemas", "name", "name",
        "https://docs.icgc-argo.org/dictionary"),
    "hpa": Source("Human Protein Atlas", "gene", "Gene symbol or protein name",
        "https://www.proteinatlas.org/api/search_download.php",
        {"search": "{query}", "format": "json", "columns": "g,eg,gd", "compress": "no"},
        "", "Ensembl", "Gene", "https://www.proteinatlas.org/{id}"),
    "interpro": Source("InterPro", "protein_family", "Protein family or domain keywords",
        "https://www.ebi.ac.uk/interpro/api/entry/interpro/", {"search": "{query}", "page_size": "{limit}"},
        "results", "metadata.accession", "metadata.name", "https://www.ebi.ac.uk/interpro/entry/InterPro/{id}/"),
    "pdbe": Source("PDBe", "structure", "Structural entry keywords or PDB ID",
        "https://www.ebi.ac.uk/pdbe/search/pdb/select",
        {"q": "{query}", "rows": "{limit}", "wt": "json", "fl": "pdb_id,title"},
        "response.docs", "pdb_id", "title", "https://www.ebi.ac.uk/pdbe/entry/pdb/{id}"),
    "cath": Source("CATH", "protein_superfamily", "Exact four-part CATH superfamily ID",
        "https://www.cathdb.info/version/v4_4_0/api/rest/superfamily/{query}", {},
        "data", "cath_id", "classification_name", "https://www.cathdb.info/version/v4_4_0/superfamily/{id}"),
    "intact": Source("IntAct", "interaction", "Molecular interaction keywords or protein accession",
        "https://www.ebi.ac.uk/intact/ws/interaction/findInteractions/{query}",
        {"page": 0, "pageSize": "{limit}"}, "content", "ac", "moleculeA",
        "https://www.ebi.ac.uk/intact/details/interaction/{id}"),
    "kegg": Source("KEGG", "pathway", "Pathway keywords",
        "https://rest.kegg.jp/find/pathway/{query}", {}, "", "", "", "https://www.kegg.jp/entry/{id}"),
    "quickgo": Source("QuickGO", "ontology_term", "Gene Ontology keywords",
        "https://www.ebi.ac.uk/QuickGO/services/ontology/go/search",
        {"query": "{query}", "limit": "{limit}"}, "results", "id", "name", "https://www.ebi.ac.uk/QuickGO/term/{id}"),
    "ols": Source("Ontology Lookup Service", "ontology_term", "Biomedical ontology keywords",
        "https://www.ebi.ac.uk/ols4/api/search", {"q": "{query}", "rows": "{limit}"},
        "response.docs", "obo_id|short_form", "label", "https://www.ebi.ac.uk/ols4/search?q={id}"),
    "openfda": Source("openFDA", "drug_label", "Generic or brand drug name",
        "https://api.fda.gov/drug/label.json",
        {"search": 'openfda.generic_name:"{query}" OR openfda.brand_name:"{query}"', "limit": "{limit}"},
        "results", "set_id", "openfda.brand_name|openfda.generic_name", "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={id}"),
    "opentargets": Source("Open Targets", "target_or_disease", "Target, disease or drug name",
        "https://api.platform.opentargets.org/api/v4/graphql", {}, "data.search.hits", "id", "name",
        "https://platform.opentargets.org/{entity}/{id}"),
    "dgidb": Source("DGIdb", "gene", "Exact human gene symbol",
        "https://dgidb.org/api/graphql", {}, "data.genes.nodes", "name", "name",
        "https://dgidb.org/genes/{id}"),
    "dailymed": Source("DailyMed", "drug_label", "Drug name",
        "https://dailymed.nlm.nih.gov/dailymed/services/v2/spls.json", {"drug_name": "{query}", "pagesize": "{limit}"},
        "data", "setid", "title", "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={id}"),
    "rxnorm": Source("RxNorm", "drug_concept", "Approximate drug name",
        "https://rxnav.nlm.nih.gov/REST/approximateTerm.json", {"term": "{query}", "maxEntries": "{limit}"},
        "approximateGroup.candidate", "rxcui", "name", "https://mor.nlm.nih.gov/RxNav/search?searchBy=RXCUI&searchTerm={id}"),
    "metabolomics_workbench": Source("Metabolomics Workbench", "study", "Study title keywords",
        "https://www.metabolomicsworkbench.org/rest/study/study_title/{query}/summary", {},
        "*", "study_id", "study_title", "https://www.metabolomicsworkbench.org/data/DRCCMetadata.php?Mode=Study&StudyID={id}"),
    "chebi": Source("ChEBI", "chemical_entity", "Chemical name or ChEBI identifier",
        "https://www.ebi.ac.uk/ols4/api/search", {"q": "{query}", "ontology": "chebi", "rows": "{limit}"},
        "response.docs", "obo_id", "label", "https://www.ebi.ac.uk/chebi/searchId.do?chebiId={id}"),
    "figshare": Source("Figshare", "dataset", "Article ID or dataset keywords",
        "https://api.figshare.com/v2/articles", {},
        "", "id", "title", "https://figshare.com/articles/{id}", "url_public_html"),
    "dryad": Source("Dryad", "dataset", "Dataset keywords",
        "https://datadryad.org/api/v2/search", {"q": "{query}", "per_page": "{limit}"},
        "_embedded.stash:datasets", "identifier", "title", "https://datadryad.org/dataset/{id}"),
    "osf": Source("Open Science Framework", "project", "Public project title",
        "https://api.osf.io/v2/nodes/", {"filter[title]": "{query}", "page[size]": "{limit}"},
        "data", "id", "attributes.title", "https://osf.io/{id}/"),
    "dataverse": Source("Harvard Dataverse", "dataset", "Dataset keywords",
        "https://dataverse.harvard.edu/api/search", {"q": "{query}", "type": "dataset", "per_page": "{limit}"},
        "data.items", "global_id", "name", "https://doi.org/{id}", "url"),
    "patentsview": Source("PatentsView data catalog", "dataset", "Keyword in publicly cataloged PatentsView datasets",
        "https://www.uspto.gov/data.json", {}, "dataset", "identifier", "title",
        "https://www.uspto.gov/ip-policy/economic-research/patentsview"),
    "worldbank": Source("World Bank", "indicator", "Indicator code or title keywords",
        "https://api.worldbank.org/v2/indicator", {"format": "json", "per_page": 1000},
        "1", "id", "name", "https://data.worldbank.org/indicator/{id}"),
}

# fmt: on

EXTENDED_IDS = tuple(SOURCES)
_LOCAL_FILTER = {
    "cellxgene",
    "cbioportal",
    "icgc_argo",
    "patentsview",
    "worldbank",
}
_GRAPHQL = {
    "gnomad": (
        "query($q: String!) { gene(gene_symbol: $q, reference_genome: GRCh38) { gene_id symbol } }",
        lambda query, limit: {"q": query.upper()},
    ),
    "opentargets": (
        "query($q: String!, $size: Int!) { search(queryString: $q, "
        "page: {index: 0, size: $size}) { hits { id name entity } } }",
        lambda query, limit: {"q": query, "size": limit},
    ),
    "dgidb": (
        "query($q: [String!], $size: Int!) { genes(names: $q, first: $size) { nodes { name } } }",
        lambda query, limit: {"q": [query.upper()], "size": limit},
    ),
}
_MISSING = object()


def metadata(identifier: str, *, default_enabled: bool) -> dict[str, Any]:
    category = CATEGORY_BY_ID[identifier]
    zh, en = CATEGORIES[category]
    return dict(
        category=category,
        category_label_zh=zh,
        category_label_en=en,
        default_enabled=default_enabled,
    )


def extended_databases() -> list[dict[str, Any]]:
    return [
        dict(
            id=identifier,
            label=source.label,
            description=source.hint,
            domains=list(_CATEGORY_DOMAINS[CATEGORY_BY_ID[identifier]]),
            record_type=source.kind,
            query_hint=source.hint,
            filters=[],
        )
        for identifier, source in SOURCES.items()
    ]


def _field(value: Any, path: str) -> Any:
    if not path:
        return value
    key, _, rest = path.partition(".")
    if key == "*":
        items = value.values() if isinstance(value, Mapping) else value
        return (
            [_field(item, rest) for item in items]
            if isinstance(value, (Mapping, list))
            else _MISSING
        )
    if isinstance(value, Mapping) and key in value:
        return _field(value[key], rest)
    if isinstance(value, list) and key.isdigit() and int(key) < len(value):
        return _field(value[int(key)], rest)
    return _MISSING


def _value(row: Any, fields: str) -> str:
    for field in fields.split("|"):
        value = _field(row, field)
        if isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def _rows(value: Any) -> list:
    if isinstance(value, list):
        return [row for item in value for row in _rows(item)]
    return [value] if isinstance(value, (Mapping, str, int)) else []


def _search(
    ident: str, query: str, limit: int, transport: Transport | None, timeout: float
) -> Any:
    source = SOURCES[ident]
    options = dict(
        transport=transport, timeout=timeout, headers={"Accept": "application/json"}
    )
    endpoint = source.endpoint.format(query=quote(query, safe=""))
    params = {
        key: str(value).format(query=query, limit=limit)
        for key, value in source.params.items()
    }
    if ident in _GRAPHQL:
        document, variables = _GRAPHQL[ident]
        options["headers"]["Content-Type"] = "application/json"
        result = request_json(
            endpoint,
            method="POST",
            body=json.dumps({"query": document, "variables": variables(query, limit)}),
            **options,
        )
        if not isinstance(result, Mapping) or result.get("errors"):
            raise ConnectorError(f"{source.label} rejected the GraphQL query")
        return result
    if ident == "figshare":
        if query.isdigit():
            return request_json(f"{endpoint}/{quote(query, safe='')}", **options)
        options["headers"]["Content-Type"] = "application/json"
        return request_json(
            f"{endpoint}/search",
            method="POST",
            body=json.dumps({"search_for": query, "page_size": limit}),
            **options,
        )
    if ident == "worldbank" and re.fullmatch(
        r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)+", query
    ):
        endpoint = f"{endpoint}/{quote(query, safe='')}"
    if ident == "ena":
        escaped = query.replace("\\", "\\\\").replace('"', '\\"')
        params["query"] = f'study_title="*{escaped}*"'
    url = f"{endpoint}?{urlencode(params)}" if params else endpoint
    if ident == "kegg":
        options["headers"]["Accept"] = "text/plain"
        return [
            {"id": row[0], "title": row[1]}
            for row in csv.reader(
                io.StringIO(request_text(url, **options)), delimiter="\t"
            )
            if len(row) >= 2
        ]
    payload = request_json(url, **options)
    if ident in {"ncbi_gene", "geo"}:
        ids = _field(payload, source.rows)
        if not isinstance(ids, list) or not all(isinstance(uid, str) for uid in ids):
            raise ConnectorError(
                f"{source.label} returned an unexpected ESearch response"
            )
        if not ids:
            return []
        summary_params = urlencode(
            dict(db=params["db"], id=",".join(ids), retmode="json")
        )
        summary = request_json(
            f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?{summary_params}",
            **options,
        )
        if ident == "ncbi_gene":
            query_norm = query.strip().casefold()
            ranked: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
            for index, uid in enumerate(ids):
                entry = _field(summary, f"result.{uid}")
                symbol = _value(entry, "name")
                species = _value(
                    entry, "organism.scientificname|organism.commonname|organism"
                )
                taxid = _value(entry, "organism.taxid")
                title = _value(entry, "description|title|name")
                is_exact_symbol = bool(query_norm and symbol.casefold() == query_norm)
                is_human = taxid == "9606" or species.casefold() == "homo sapiens"
                ranked.append(
                    (
                        (0 if is_exact_symbol else 1, 0 if is_human else 1, index),
                        {
                            "id": uid,
                            "title": title,
                            "symbol": symbol,
                            "species": species,
                            "accession": _value(entry, "accession"),
                        },
                    )
                )
            ranked.sort(key=lambda item: item[0])
            return [row for _rank, row in ranked]
        return [
            {
                "id": uid,
                "title": _value(_field(summary, f"result.{uid}"), "title"),
                "accession": _value(_field(summary, f"result.{uid}"), "accession"),
            }
            for uid in ids
        ]
    return payload


def search_extended(
    ident: str, query: str, limit: int, *, transport: Transport | None, timeout: float
) -> list[dict[str, Any]]:
    if ident == "medrxiv":
        return search_medrxiv(query, limit=limit, transport=transport, timeout=timeout)
    source = SOURCES[ident]
    try:
        payload = _search(ident, query, limit, transport, timeout)
    except ConnectorHTTPError as error:
        if error.status == 404:
            return []
        raise
    except (OSError, ValueError) as error:
        raise ConnectorError(f"{source.label} request failed") from error
    if ident in {"kegg", "ncbi_gene", "geo"}:
        rows = payload
    else:
        value = _field(payload, source.rows)
        if value is _MISSING:
            raise ConnectorError(
                f"{source.label} returned an unexpected response schema"
            )
        rows = _rows(value)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        special = ident in {"kegg", "ncbi_gene", "geo"}
        identifier = _value(row, "id" if special else source.id_field)
        if ident == "opencitations":
            identifier = next(
                (value for value in identifier.split() if value.startswith("omid:")),
                f"doi:{query}",
            )
        if not identifier or identifier in seen:
            continue
        title = _value(row, "title" if special else source.title_field) or identifier
        if ident == "ucsc":
            title = html.unescape(title)
        if ident == "ncbi_gene":
            species = _value(row, "species")
            if species and species.casefold() not in title.casefold():
                title = f"{title} ({species})"
        if ident == "patentsview" and "patentsview" not in title.casefold():
            continue
        if ident in _LOCAL_FILTER:
            searchable = " ".join(
                (identifier, title, _value(row, "description|sourceNote"))
            ).casefold()
            if not all(word in searchable for word in query.casefold().split()):
                continue
        record_url = source.record_url.format(
            id=quote(identifier, safe=":"),
            query=quote(query, safe=""),
            source=quote(_value(row, "source") or "MED", safe=""),
            entity=quote(_value(row, "entity") or "target", safe=""),
            category=quote(
                _value(row, "category").removeprefix("biolink:").lower() or "gene",
                safe="",
            ),
        )
        if ident == "geo" and _value(row, "accession"):
            record_url = "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?" + urlencode(
                {"acc": _value(row, "accession")}
            )
        if ident == "intact":
            title = (
                " – ".join(
                    filter(None, (_value(row, "moleculeA"), _value(row, "moleculeB")))
                )
                or identifier
            )
        supplied_url = _value(row, source.url_field) if source.url_field else ""
        if supplied_url and urlsplit(supplied_url).scheme in {"http", "https"}:
            record_url = supplied_url
        record = dict(
            id=identifier,
            title=title,
            url=record_url,
            type=source.kind,
            source=ident,
        )
        if ident == "ucsc":
            description = _value(row, "description")
            if description:
                record["description"] = html.unescape(description)
        if ident == "ncbi_gene":
            species = _value(row, "species")
            if species:
                record["species"] = species
            symbol = _value(row, "symbol")
            if symbol:
                record["symbol"] = symbol
        records.append(record)
        seen.add(identifier)
        if len(records) == limit:
            break
    return records
