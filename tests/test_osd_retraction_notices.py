"""The notice of a retraction is not itself retracted.

The records are shortened copies of the live ones of the Surgisphere paper
(NEJM 2020) and of the notice that retracts it.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from openscidesk.connectors import crossref_retraction, pubmed_pmc, scholarly_extra
from openscidesk.connectors.unified_search import UnifiedScienceConnector
from openscidesk.review.deterministic_gates import run_deterministic_gates

ARTICLE = {
    "DOI": "10.1056/nejmoa2007621",
    "title": ["RETRACTED: Cardiovascular Disease, Drug Therapy, and Mortality in Covid-19"],
    "updated-by": [{"DOI": "10.1056/nejmc2021225", "type": "retraction"}],
}
NOTICE = {
    "DOI": "10.1056/nejmc2021225",
    "title": ["Retraction: Cardiovascular Disease, Drug Therapy, and Mortality in Covid-19."],
    "update-to": [{"DOI": "10.1056/nejmoa2007621", "type": "retraction"}],
}


def _pubmed(pmid: str, kind: str, ref_type: str, other: str) -> str:
    return f"""<PubmedArticle><MedlineCitation><PMID>{pmid}</PMID><Article>
    <ArticleTitle>T{pmid}</ArticleTitle><PublicationTypeList>
    <PublicationType>Letter</PublicationType><PublicationType>{kind}</PublicationType>
    </PublicationTypeList></Article><CommentsCorrectionsList>
    <CommentsCorrections RefType="{ref_type}"><PMID>{other}</PMID></CommentsCorrections>
    </CommentsCorrectionsList></MedlineCitation></PubmedArticle>"""


@pytest.mark.parametrize(
    ("kind", "ref_type", "retracted", "notice"),
    [
        ("Retracted Publication", "RetractionIn", True, False),
        ("Letter", "RetractionIn", True, False),
        ("Retraction Notice", "RetractionOf", False, True),
        ("Retraction of Publication", "RetractionOf", False, True),
        ("Letter", "RetractionOf", False, True),
        ("Retraction Notice", "CommentOn", False, True),
        # A notice that was retracted later.
        ("Retraction Notice", "RetractionIn", True, False),
        ("Letter", "CommentOn", False, False),
    ],
)
def test_pubmed(kind, ref_type, retracted, notice):
    record = pubmed_pmc._normalize(ET.fromstring(_pubmed("1", kind, ref_type, "2")))
    assert (record["is_retracted"], record["is_retraction_notice"]) == (retracted, notice)
    assert bool(record["retraction_detail"]) is (retracted or notice)


@pytest.mark.parametrize(
    ("message", "retracted", "notice"),
    [
        (ARTICLE, True, False),
        (NOTICE, False, True),
        ({**NOTICE, "title": ["RETRACTED: A trial"]}, False, True),
        ({**NOTICE, "updated-by": ARTICLE["updated-by"]}, True, False),
        ({**NOTICE, "update-to": [{"DOI": NOTICE["DOI"].upper(), "type": "retraction"}]}, True, False),
        ({"DOI": "10.1/n", "relation": {"is-retraction-of": [{"id": "10.1/a"}]}}, False, True),
        ({"DOI": "10.1/a", "relation": {"is-retracted-by": [{"id": "10.1/n"}]}}, True, False),
        ({"DOI": "10.1/c", "update-to": [{"DOI": "10.1/a", "type": "correction"}]}, False, False),
    ],
)
def test_crossref(monkeypatch, message, retracted, notice):
    from openscidesk.connectors import unified_search

    monkeypatch.setattr(crossref_retraction, "request_json", lambda *a, **k: {"message": message})
    record = crossref_retraction.verify_doi(message["DOI"])
    assert (record["is_retracted"], record["is_retraction_notice"]) == (retracted, notice)
    monkeypatch.setattr(
        unified_search, "request_json", lambda *a, **k: {"message": {"items": [message]}}
    )
    (row,) = UnifiedScienceConnector(use_cache=False)._search_crossref("x", 1, None, 5.0)
    assert (row["is_retracted"], row["is_retraction_notice"]) == (retracted, notice)


def test_the_gate_and_the_bibliography_accept_a_cited_notice(monkeypatch):
    from openscidesk.connectors import unified_search

    monkeypatch.setattr(crossref_retraction, "request_json", lambda *a, **k: {"message": NOTICE})
    monkeypatch.setattr(unified_search, "verify_doi", crossref_retraction.verify_doi)
    receipt = run_deterministic_gates(
        "The paper was retracted (doi:10.1056/nejmc2021225).",
        citation_resolver=UnifiedScienceConnector(use_cache=False).verify_citation,
    )
    assert [f["category"] for f in receipt["findings"]] == []
    record = crossref_retraction.verify_doi(NOTICE["DOI"])
    assert "note = {Retraction notice}" in crossref_retraction.bibtex_from_record(record)


@pytest.mark.parametrize(
    ("kinds", "retracted"),
    [
        ("retracted publication; journal article", True),
        ("letter; retraction of publication; retraction notice", None),
    ],
)
def test_europe_pmc(monkeypatch, kinds, retracted):
    rows = {"resultList": {"result": [{"id": "1", "title": "T", "pubType": kinds}]}}
    monkeypatch.setattr(scholarly_extra, "request_json", lambda *a, **k: rows)
    (row,) = scholarly_extra.search_biorxiv("x", 1)
    assert row["is_retracted"] is retracted
