"""Offline deterministic tests for Round 6 connector and literature fixes."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from openai4s import research_trace, webtools
from openai4s.host import stage10_science
from openai4s.host.science import ScienceConnectorService
from openscidesk.connectors import ConnectorError, HTTPResponse
from openscidesk.connectors.crossref_retraction import is_doi, normalize_doi
from openscidesk.connectors.extended_catalog import search_extended
from openscidesk.connectors.pubmed_pmc import fetch_pmc_fulltext_sections
from openscidesk.connectors.scholarly_extra import search_biorxiv, search_medrxiv
from openscidesk.connectors.unified_search import UnifiedScienceConnector


@pytest.fixture(autouse=True)
def _clear_stage10_cache():
    with stage10_science._CACHE_LOCK:
        stage10_science._CACHE.clear()
    yield
    with stage10_science._CACHE_LOCK:
        stage10_science._CACHE.clear()


class _Transport:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[str] = []

    def __call__(self, url, *, method="GET", headers=None, body=None, timeout=30.0):
        self.calls.append(url)
        result = self._handler(url, method=method, headers=headers or {}, body=body)
        if isinstance(result, HTTPResponse):
            return result
        if isinstance(result, tuple):
            return HTTPResponse(result[0], result[1])
        return HTTPResponse(200, result)


# --- 2. ClinVar classification & review_status parsing ---------------------


@pytest.mark.parametrize(
    ("row", "expected_sig", "expected_review"),
    [
        (
            {
                "accession": "VCV000001",
                "title": "TP53 c.743G>A",
                "germline_classification": {
                    "description": "Pathogenic",
                    "review_status": "criteria provided, multiple submitters, no conflicts",
                },
            },
            "Pathogenic",
            "criteria provided, multiple submitters, no conflicts",
        ),
        (
            {
                "accession": "VCV000002",
                "title": "BRCA1 c.68_69del",
                "clinical_significance": {
                    "description": "Likely pathogenic",
                    "review_status": "reviewed by expert panel",
                },
            },
            "Likely pathogenic",
            "reviewed by expert panel",
        ),
        (
            {
                "accession": "VCV000003",
                "title": "BRCA2 c.5946del",
                "clinical_significance": "Pathogenic",
                "review_status": "practice guideline",
            },
            "Pathogenic",
            "practice guideline",
        ),
        (
            {
                "accession": "VCV000004",
                "title": "ATM c.1A>G",
                "clinical_significance": {},
                "germline_classification": {
                    "description": "Uncertain significance",
                    "review_status": "criteria provided, single submitter",
                },
            },
            "Uncertain significance",
            "criteria provided, single submitter",
        ),
    ],
)
def test_clinvar_parses_germline_and_legacy_classification(
    row, expected_sig, expected_review
):
    def fetch(url, fmt, timeout, max_chars):
        if "esearch.fcgi" in url:
            return json.dumps({"esearchresult": {"count": "1", "idlist": ["100"]}})
        if "esummary.fcgi" in url:
            return json.dumps({"result": {"uids": ["100"], "100": row}})
        raise AssertionError(url)

    service = ScienceConnectorService(fetch=fetch, stage10=True)
    result = service.search("clinvar", row["accession"], limit=1)
    assert result["count"] == 1
    attrs = result["results"][0]["attributes"]
    assert attrs["clinical_significance"] == expected_sig
    assert attrs["review_status"] == expected_review
    assert "{" not in attrs["clinical_significance"]
    assert "{" not in attrs["review_status"]


def test_clinvar_unknown_dict_keys_do_not_dump_repr():
    def fetch(url, fmt, timeout, max_chars):
        if "esearch.fcgi" in url:
            return json.dumps({"esearchresult": {"count": "1", "idlist": ["101"]}})
        if "esummary.fcgi" in url:
            return json.dumps(
                {
                    "result": {
                        "uids": ["101"],
                        "101": {
                            "accession": "VCV000099",
                            "title": "Unknown shape",
                            "germline_classification": {"last_evaluated": "2026/01/01"},
                        },
                    }
                }
            )
        raise AssertionError(url)

    service = ScienceConnectorService(fetch=fetch, stage10=True)
    result = service.search("clinvar", "VCV000099", limit=1)
    attrs = result["results"][0]["attributes"]
    assert "clinical_significance" not in attrs
    assert "review_status" not in attrs


# --- 3. PMC BioC nested documents & empty article error --------------------


_SAMPLE_BIOC_DOC = {
    "pmid": "123456",
    "pmcid": "PMC7654321",
    "passages": [
        {"infons": {"section_type": "TITLE"}, "text": "A nested BioC paper"},
        {"infons": {"section_type": "METHODS"}, "text": "We performed RNA-seq."},
        {"infons": {"section_type": "RESULTS"}, "text": "Expression rose two-fold."},
    ],
}


@pytest.mark.parametrize(
    "payload",
    [
        [{"documents": [_SAMPLE_BIOC_DOC]}],
        {"documents": [_SAMPLE_BIOC_DOC]},
        [_SAMPLE_BIOC_DOC],
        _SAMPLE_BIOC_DOC,
    ],
)
def test_pmc_bioc_unwraps_nested_document_shapes(payload):
    transport = _Transport(lambda *_a, **_k: json.dumps(payload))
    record = fetch_pmc_fulltext_sections("PMC7654321", transport=transport)
    assert record["pmcid"] == "PMC7654321"
    assert record["pmid"] == "123456"
    assert record["title"] == "A nested BioC paper"
    assert record["sections"] == {
        "methods": "We performed RNA-seq.",
        "results": "Expression rose two-fold.",
    }
    assert record["section_count"] == 3


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        [{"documents": []}],
        {"documents": [{"passages": []}]},
        [{"documents": [{"passages": [{"infons": {"section_type": "INTRO"}, "text": "   "}]}]}],
    ],
)
def test_pmc_bioc_empty_payload_raises_error(payload):
    transport = _Transport(lambda *_a, **_k: json.dumps(payload))
    with pytest.raises(ConnectorError, match="no passages"):
        fetch_pmc_fulltext_sections("PMC0000001", transport=transport)


# --- 4. Crossref exact DOI search -----------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "10.1016/S0140-6736(97)11096-0",
        "doi:10.1016/S0140-6736(97)11096-0",
        "https://doi.org/10.1016/S0140-6736(97)11096-0.",
        "http://dx.doi.org/10.1016/S0140-6736(97)11096-0;",
    ],
)
def test_crossref_exact_doi_search_uses_works_path(query):
    def handle(url, **_kwargs):
        return json.dumps(
            {
                "status": "ok",
                "message": {
                    "DOI": "10.1016/S0140-6736(97)11096-0",
                    "title": ["Exact Lancet Match"],
                    "author": [{"family": "Smith", "given": "A"}],
                    "container-title": ["The Lancet"],
                    "issued": {"date-parts": [[1998]]},
                    "type": "journal-article",
                },
            }
        )

    transport = _Transport(handle)
    connector = UnifiedScienceConnector(transport=transport, use_cache=False)
    envelope = connector.search("crossref", query, limit=5)

    assert len(transport.calls) == 1
    called = transport.calls[0]
    assert called == (
        "https://api.crossref.org/works/10.1016%2Fs0140-6736%2897%2911096-0"
    )
    assert envelope["count"] == 1
    assert envelope["results"][0]["doi"] == "10.1016/s0140-6736(97)11096-0"
    assert envelope["results"][0]["title"] == "Exact Lancet Match"


def test_crossref_exact_doi_404_returns_empty():
    transport = _Transport(lambda *_a, **_k: (404, "{}"))
    connector = UnifiedScienceConnector(transport=transport, use_cache=False)
    envelope = connector.search("crossref", "10.1000/does-not-exist", limit=5)
    assert envelope["count"] == 0
    assert envelope["results"] == []


def test_crossref_free_text_still_uses_query_param():
    def handle(url, **_kwargs):
        return json.dumps({"status": "ok", "message": {"items": []}})

    transport = _Transport(handle)
    connector = UnifiedScienceConnector(transport=transport, use_cache=False)
    connector.search("crossref", "10.1000/abc Lancet review", limit=3)
    parsed = urlsplit(transport.calls[0])
    assert parsed.path == "/works"
    assert parse_qs(parsed.query)["query"] == ["10.1000/abc Lancet review"]


# --- 5. Connector record names: biorxiv, ucsc, ncbi_gene -------------------


def test_biorxiv_and_medrxiv_unwrap_journal_dict_and_list():
    payload = {
        "resultList": {
            "result": [
                {
                    "id": "PPR1",
                    "doi": "10.1101/2025.01.01.123456",
                    "title": "Dict journal details",
                    "bookOrReportDetails": {"publisher": "bioRxiv", "yearOfPublication": 2025},
                },
                {
                    "id": "PPR2",
                    "title": "List journal title",
                    "journalTitle": [{"name": "Journal of Preprints"}],
                },
                {
                    "id": "PPR3",
                    "title": "Unlabeled dict only",
                    "bookOrReportDetails": {"yearOfPublication": 2025},
                },
            ]
        }
    }
    transport = _Transport(lambda *_a, **_k: json.dumps(payload))
    rows = search_biorxiv("cell", limit=5, transport=transport)
    assert [row["journal"] for row in rows] == ["bioRxiv", "Journal of Preprints", ""]
    med_rows = search_medrxiv("cell", limit=5, transport=transport)
    assert med_rows[0]["journal"] == "bioRxiv"
    assert all("{" not in row["journal"] for row in rows + med_rows)


def test_ucsc_unescapes_html_entities_in_title_and_description():
    payload = {
        "positionMatches": {
            "knownGene": {
                "matches": [
                    {
                        "position": "chr17:7661779-7687538",
                        "posName": "TP53 &amp; isoforms &#39;p53&#39;",
                        "description": "tumor protein &lt;p53&gt; &quot;guardian&quot;",
                    }
                ]
            }
        }
    }
    transport = _Transport(lambda *_a, **_k: json.dumps(payload))
    rows = search_extended("ucsc", "TP53", 5, transport=transport, timeout=5)
    assert len(rows) == 1
    assert rows[0]["title"] == "TP53 & isoforms 'p53'"
    assert rows[0]["description"] == 'tumor protein <p53> "guardian"'


def test_ncbi_gene_uses_relevance_ranks_human_exact_and_populates_species():
    def handle(url, **_kwargs):
        if "esearch.fcgi" in url:
            query = parse_qs(urlsplit(url).query)
            assert query["sort"] == ["relevance"]
            return json.dumps(
                {"esearchresult": {"idlist": ["1001", "1002", "7157"]}}
            )
        if "esummary.fcgi" in url:
            return json.dumps(
                {
                    "result": {
                        "1001": {
                            "uid": "1001",
                            "name": "tp53",
                            "description": "tumor protein p53",
                            "organism": {"scientificname": "Bufo bufo", "taxid": 30364},
                        },
                        "1002": {
                            "uid": "1002",
                            "name": "TP53RK",
                            "description": "TP53 regulating kinase",
                            "organism": {"scientificname": "Homo sapiens", "taxid": 9606},
                        },
                        "7157": {
                            "uid": "7157",
                            "name": "TP53",
                            "description": "tumor protein p53",
                            "organism": {"scientificname": "Homo sapiens", "taxid": 9606},
                        },
                    }
                }
            )
        raise AssertionError(url)

    transport = _Transport(handle)
    rows = search_extended("ncbi_gene", "TP53", 3, transport=transport, timeout=5)
    assert [row["id"] for row in rows] == ["7157", "1001", "1002"]
    assert rows[0]["species"] == "Homo sapiens"
    assert rows[0]["symbol"] == "TP53"
    assert "Homo sapiens" in rows[0]["title"]
    assert rows[1]["species"] == "Bufo bufo"
    assert "Bufo bufo" in rows[1]["title"]


# --- 6. Literature identifiers (DOI / arXiv) -------------------------------


@pytest.mark.parametrize(
    ("raw", "expected", "trace_expected"),
    [
        (
            "10.1016/S0140-6736(97)11096-0",
            "10.1016/s0140-6736(97)11096-0",
            "10.1016/s0140-6736(97)11096-0",
        ),
        (
            "10.1016/S0140-6736(97)11096-0.",
            "10.1016/s0140-6736(97)11096-0",
            "10.1016/s0140-6736(97)11096-0",
        ),
        (
            "10.1016/S0140-6736(97)11096-0,;: ",
            "10.1016/s0140-6736(97)11096-0",
            "10.1016/s0140-6736(97)11096-0",
        ),
        (
            "doi: 10.1016/S0140-6736(97)11096-0).",
            "10.1016/s0140-6736(97)11096-0",
            "10.1016/s0140-6736(97)11096-0",
        ),
        ("10.1000/foo(bar)", "10.1000/foo(bar)", "10.1000/foo(bar)"),
        ("10.1000/foo(bar)).", "10.1000/foo(bar)", "10.1000/foo(bar)"),
        (
            "https://doi.org/10.1002/(SICI)1097-0258(19980815)17:15<1661::AID-SIM968>3.0.CO;2-2.",
            "10.1002/(sici)1097-0258(19980815)17:15<1661::aid-sim968>3.0.co;2-2",
            "",
        ),
    ],
)
def test_normalize_doi_strips_sentence_punct_and_keeps_balanced_parens(
    raw, expected, trace_expected
):
    assert normalize_doi(raw) == expected
    assert is_doi(raw) is True
    assert research_trace._doi(raw) == trace_expected


def test_webtools_identifier_route_handles_balanced_doi_and_archive_arxiv(monkeypatch):
    seen_urls: list[str] = []

    def fake_get(url, timeout=10.0):
        seen_urls.append(url)
        if "api.crossref.org" in url:
            body = json.dumps(
                {
                    "message": {
                        "title": ["Balanced Paren DOI"],
                        "URL": "https://doi.org/10.1000/foo(bar)",
                    }
                }
            ).encode()
            return body, url, "application/json"
        if "export.arxiv.org" in url:
            body = (
                "<feed><entry><id>http://arxiv.org/abs/hep-th/9901001v1</id>"
                "<title>Archive Paper</title><summary>Summary.</summary></entry></feed>"
            ).encode()
            return body, url, "application/atom+xml"
        raise AssertionError(url)

    monkeypatch.setattr(webtools, "_http_get", fake_get)

    routed_doi = webtools._identifier_route("See 10.1000/foo(bar).", 10e9)
    assert routed_doi is not None and routed_doi[0] == "crossref"
    assert seen_urls[-1] == "https://api.crossref.org/works/10.1000%2Ffoo%28bar%29"

    routed_arxiv = webtools._identifier_route("arxiv hep-th/9901001v1.", 10e9)
    assert routed_arxiv is not None and routed_arxiv[0] == "arxiv"
    assert parse_qs(urlsplit(seen_urls[-1]).query)["id_list"] == ["hep-th/9901001v1"]


@pytest.mark.parametrize(
    ("query", "expected_id"),
    [
        ("2503.06687", "2503.06687"),
        ("arXiv:2503.06687v2.", "2503.06687v2"),
        ("hep-th/9901001", "hep-th/9901001"),
        ("https://arxiv.org/abs/cs.LG/0501001v2", "cs.LG/0501001v2"),
    ],
)
def test_science_arxiv_uses_id_list_and_preserves_archive_id(query, expected_id):
    seen: list[str] = []

    def fetch(url, fmt, timeout, max_chars):
        seen.append(url)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            f"<entry><id>http://arxiv.org/abs/{expected_id}</id>"
            "<title>Test Paper</title><summary>Abstract.</summary></entry>"
            "</feed>"
        )

    service = ScienceConnectorService(fetch=fetch, stage10=True)
    result = service.search("arxiv", query, limit=1)
    assert parse_qs(urlsplit(seen[0]).query)["id_list"] == [expected_id]
    assert result["results"][0]["id"] == expected_id
    assert result["next_cursor"] is None


def test_stage10_pubmed_normalizes_elocationid_doi():
    def fetch(url, fmt, timeout, max_chars):
        if "esearch.fcgi" in url:
            return json.dumps({"esearchresult": {"count": "1", "idlist": ["1"]}})
        if "esummary.fcgi" in url:
            return json.dumps(
                {
                    "result": {
                        "uids": ["1"],
                        "1": {
                            "uid": "1",
                            "title": "Lancet article",
                            "elocationid": "DOI: 10.1016/S0140-6736(97)11096-0.",
                        },
                    }
                }
            )
        raise AssertionError(url)

    service = ScienceConnectorService(fetch=fetch, stage10=True)
    result = service.search("pubmed", "lancet", limit=1)
    assert (
        result["results"][0]["attributes"]["doi"]
        == "10.1016/s0140-6736(97)11096-0"
    )
