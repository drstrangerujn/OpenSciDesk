"""Biology connectors against the shapes their services answer with today.

The payloads are shortened copies of live answers (December 2026).
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from openscidesk.connectors import ConnectorError
from openscidesk.connectors.bio_extra import (
    search_gtex,
    search_gwas,
    search_reactome,
)
from openscidesk.connectors.extended_catalog import search_extended


class Service:
    """Answers by path, 404 for anything else, and records every request."""

    def __init__(self, **answers) -> None:
        self.answers = answers
        self.requests: list[tuple[str, str, dict, object]] = []

    def __call__(self, url, *, method, headers, body, timeout):
        parts = urlsplit(url)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.requests.append(
            (method, parts.path, query, json.loads(body) if body else None)
        )
        for name, answer in self.answers.items():
            if parts.path.endswith(name.replace("__", "/").replace("_", "-")):
                payload = answer(query) if callable(answer) else answer
                return 200, json.dumps(payload)
        return 404, "{}"


def _gtex_expression(query):
    if (query.get("gencodeId"), query.get("datasetId")) != (
        "ENSG00000141510.18",
        "gtex_v10",
    ):
        return {"data": []}  # an id of another release finds nothing
    row = {"datasetId": "gtex_v10", "geneSymbol": "TP53", "unit": "TPM"}
    return {
        "data": [
            {**row, "tissueSiteDetailId": "Adipose_Subcutaneous", "median": 22.6549},
            {**row, "tissueSiteDetailId": "Whole_Blood", "median": 5.4},
            {**row, "tissueSiteDetailId": "Skin_Sun_Exposed", "median": 37.4491},
        ]
    }


def _gtex_gene(query):
    if query["geneId"].upper() != "TP53":
        return {"data": []}
    version = {"v26": 16, "v39": 18}[query.get("gencodeVersion", "v26")]
    return {"data": [{"geneSymbol": "TP53", "gencodeId": f"ENSG00000141510.{version}"}]}


def test_gtex_resolves_the_gene_and_ranks_its_tissues():
    service = Service(reference__gene=_gtex_gene, medianGeneExpression=_gtex_expression)
    rows = search_gtex("tp53", limit=2, transport=service)
    assert [(r["tissue"], r["median"], r["dataset"]) for r in rows] == [
        ("Skin_Sun_Exposed", 37.4491, "gtex_v10"),
        ("Adipose_Subcutaneous", 22.6549, "gtex_v10"),
    ]


def test_gtex_unknown_gene_has_no_rows():
    service = Service(reference__gene=_gtex_gene, medianGeneExpression=_gtex_expression)
    assert search_gtex("NOTAGENE", transport=service) == []
    assert len(service.requests) == 1


STUDY = {
    "accession_id": "GCST90476024",
    "pubmed_id": 39024449,
    "initial_sample_size": "36,823 European ancestry cases",
    "disease_trait": "Asthma",
}


def _gwas(field):
    def answer(query):
        assert query["size"] == "5"
        page = {"page": {"totalElements": 0}}
        return {**page, "_embedded": {"studies": [STUDY]}} if field in query else page

    return answer


@pytest.mark.parametrize("field", ["disease_trait", "efo_trait"])
def test_gwas_sends_the_trait_to_the_service(field):
    service = Service(v2__studies=_gwas(field))
    rows = search_gwas("asthma", limit=5, transport=service)
    assert [(r["id"], r["trait"], r["pmid"]) for r in rows] == [
        ("GCST90476024", "Asthma", "39024449")
    ]
    assert service.requests[-1][2][field] == "asthma"


def test_gwas_without_a_hit_is_empty_and_not_an_error():
    assert search_gwas("zzzz", limit=5, transport=Service(v2__studies=_gwas("-"))) == []


def test_gwas_variant():
    service = Service(
        rs7329174={
            "rs_id": "rs7329174",
            "locations": [{"chromosome_name": "13", "region": {"name": "13q14.11"}}],
        }
    )
    rows = search_gwas("RS7329174", transport=service)
    assert [(r["id"], r["region"]) for r in rows] == [("rs7329174", "13q14.11")]
    assert search_gwas("rs1", transport=service) == []


def test_gwas_word_that_starts_like_a_variant_is_a_trait():
    service = Service(v2__studies=_gwas("disease_trait"))
    assert search_gwas("RSV infection", limit=5, transport=service)
    assert {path for _, path, _, _ in service.requests} == {"/gwas/rest/api/v2/studies"}


def test_gwas_retired_api_answer_is_an_error():
    with pytest.raises(ConnectorError):
        search_gwas("asthma", limit=5, transport=Service(v2__studies=[]))


def test_reactome_names_have_no_markup():
    name = '<span class="highlighting" >Apoptosis</span> &amp; p53 <-> MDM2, n < 5'
    service = Service(
        search__query={
            "results": [
                {
                    "entries": [
                        {
                            "stId": "R-HSA-109581",
                            "name": name,
                            "exactType": "Pathway",
                            "species": ["Homo sapiens"],
                        }
                    ]
                }
            ]
        }
    )
    (row,) = search_reactome("apoptosis", transport=service)
    assert row["name"] == "Apoptosis & p53 <-> MDM2, n < 5"
    assert (row["schema_class"], row["species"]) == ("Pathway", "Homo sapiens")


def test_hpa_asks_for_plain_json():
    def transport(url, **_options):
        if "compress=no" not in url:
            # A gzip file, compressed once more in transit: one layer is left.
            return 200, "\x1f\x8b\x08"
        return 200, json.dumps([{"Gene": "TP53", "Ensembl": "ENSG00000141510"}])

    rows = search_extended("hpa", "TP53", 3, transport=transport, timeout=5)
    assert [(r["id"], r["title"]) for r in rows] == [("ENSG00000141510", "TP53")]


def test_figshare_search_is_done_by_the_service():
    article = {"id": 7, "title": "Cell counts", "url_public_html": "https://figshare.com/a/7"}
    service = Service(articles__search=[article], articles__7=article)
    rows = search_extended("figshare", "apoptosis", 3, transport=service, timeout=5)
    # The title need not repeat the word: the service also searches descriptions.
    assert [r["id"] for r in rows] == ["7"]
    assert service.requests[-1] == (
        "POST",
        "/v2/articles/search",
        {},
        {"search_for": "apoptosis", "page_size": 3},
    )
    assert [r["id"] for r in search_extended("figshare", "7", 3, transport=service, timeout=5)] == ["7"]
    assert service.requests[-1][:2] == ("GET", "/v2/articles/7")
