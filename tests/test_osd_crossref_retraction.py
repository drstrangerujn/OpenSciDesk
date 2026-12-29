"""Crossref lists a retraction under `updated-by` of the retracted article.

The payloads are shortened copies of live records (api.crossref.org/works/<doi>)
of two retracted papers whose title does not start with "RETRACTED:".
"""

from __future__ import annotations

import pytest

from openscidesk.connectors.crossref_retraction import _retraction, bibtex_from_record
from openscidesk.connectors.unified_search import UnifiedScienceConnector
from openscidesk.review.deterministic_gates import run_deterministic_gates

LACOUR = {
    "DOI": "10.1126/science.1256151",
    "title": ["When contact changes minds: An experiment on transmission of support"],
    "updated-by": [
        {"DOI": "10.1126/science.aac6638", "type": "retraction", "source": "retraction-watch"}
    ],
}
STAP = {
    "DOI": "10.1038/nature12969",
    "title": ["RETRACTED ARTICLE: Bidirectional developmental potential in reprogrammed cells"],
    "updated-by": [
        {"DOI": "10.1038/nature13599", "type": "retraction", "source": "publisher"}
    ],
}
CORRECTED = {
    "DOI": "10.1000/corrected",
    "title": ["A corrected and still valid paper"],
    "updated-by": [
        {"DOI": "10.1000/note", "type": "correction"},
        {"DOI": "10.1000/note2", "type": "expression_of_concern"},
    ],
}




@pytest.mark.parametrize("message", [LACOUR, STAP])
def test_retracted_article_is_reported_as_retracted(message):
    retracted, detail = _retraction(message, message["title"][0])
    assert retracted is True
    assert message["updated-by"][0]["DOI"] in detail


def test_corrected_article_is_not_reported_as_retracted():
    assert _retraction(CORRECTED, CORRECTED["title"][0]) == (False, "")


@pytest.mark.parametrize(
    ("title", "retracted"),
    [
        ("RETRACTED: A trial", True),
        ("Retracted Article: A trial", True),
        ("WITHDRAWN: A trial", True),
        ("Retracted science: a survey", False),
        ("Why papers are retracted: a survey", False),
    ],
)
def test_title_prefix(title, retracted):
    assert _retraction({}, title)[0] is retracted


def test_malformed_update_lists_are_ignored():
    assert _retraction({"updated-by": [None, "x", {}], "update-to": None}, "T") == (False, "")


def test_l0_gate_reports_the_retracted_reference(monkeypatch):
    from openscidesk.connectors import unified_search

    record = _verified(LACOUR)
    monkeypatch.setattr(unified_search, "verify_doi", lambda *a, **k: record)
    connector = UnifiedScienceConnector(use_cache=False)
    receipt = run_deterministic_gates(
        "Contact changes minds (doi:10.1126/science.1256151).",
        citation_resolver=connector.verify_citation,
    )
    assert [f["category"] for f in receipt["findings"]] == ["retracted_citation"]
    assert "note = {Retracted}" in bibtex_from_record(record)


def _verified(message):
    from openscidesk.connectors import crossref_retraction

    original = crossref_retraction.request_json
    crossref_retraction.request_json = lambda *a, **k: {"message": message}
    try:
        return crossref_retraction.verify_doi(message["DOI"])
    finally:
        crossref_retraction.request_json = original


def test_crossref_search_marks_the_retracted_article(monkeypatch):
    from openscidesk.connectors import unified_search

    monkeypatch.setattr(
        unified_search,
        "request_json",
        lambda *a, **k: {"message": {"items": [LACOUR, STAP, CORRECTED]}},
    )
    rows = UnifiedScienceConnector(use_cache=False)._search_crossref("x", 5, None, 5.0)
    assert [row["is_retracted"] for row in rows] == [True, True, False]
