"""Crossref answers 404 for a DOI that another agency registered.

The answers are copies of live ones: api.crossref.org/works/<doi> and
api.crossref.org/works/<doi>/agency.
"""

from __future__ import annotations

import json
from urllib.parse import unquote, urlsplit

import pytest

from openscidesk.connectors import ConnectorError
from openscidesk.connectors.unified_search import UnifiedScienceConnector
from openscidesk.review.deterministic_gates import run_deterministic_gates

AGENCY = {"10.48550/arxiv.1706.03762": "datacite", "10.5281/zenodo.3242074": "datacite"}
CROSSREF = {"10.1126/science.1256151": {"title": ["When contact changes minds"]}}


def crossref(url, **_options):
    path = unquote(urlsplit(url).path).removeprefix("/works/")
    doi, asked_agency = path.removesuffix("/agency"), path.endswith("/agency")
    if asked_agency and doi in AGENCY:
        return 200, json.dumps({"message": {"DOI": doi, "agency": {"id": AGENCY[doi]}}})
    if not asked_agency and doi in CROSSREF:
        return 200, json.dumps({"message": CROSSREF[doi]})
    return 404, "Resource not found."


def verify(doi, transport=crossref):
    return UnifiedScienceConnector(transport=transport, use_cache=False).verify_citation(
        "doi", doi
    )


@pytest.mark.parametrize("doi", ["10.48550/arXiv.1706.03762", "10.5281/zenodo.3242074"])
def test_doi_of_another_agency_exists(doi):
    result = verify(doi)
    assert (result["exists"], result["registration_agency"]) == (True, "datacite")
    assert result["url"] == f"https://doi.org/{doi.lower()}"
    # Crossref holds no record of it, so nothing is known about a retraction.
    assert result["is_retracted"] is None


def test_unregistered_doi_does_not_exist():
    assert verify("10.99999/invented")["exists"] is False


def test_crossref_doi_takes_one_request():
    asked = []

    def transport(url, **options):
        asked.append(url)
        return crossref(url, **options)

    assert verify("10.1126/science.1256151", transport)["exists"] is True
    assert len(asked) == 1


@pytest.mark.parametrize("answer", [(503, ""), (200, "{}")])
def test_unclear_agency_answer_is_not_a_missing_doi(answer):
    def transport(url, **options):
        return answer if url.endswith("/agency") else crossref(url, **options)

    with pytest.raises(ConnectorError):
        verify("10.5281/zenodo.3242074", transport)


def test_review_gate_only_reports_the_invented_doi():
    receipt = run_deterministic_gates(
        "Attention (doi:10.48550/arXiv.1706.03762).\n\n"
        "Invented (doi:10.99999/invented).",
        citation_resolver=lambda kind, value: verify(value),
    )
    found = [f for f in receipt["findings"] if "citation" in f["category"]]
    assert [(f["category"], f["claim_ref"]) for f in found] == [
        ("nonexistent_citation", "doi:10.99999/invented")
    ]
