"""The user's NCBI key is sent to NCBI and written down nowhere."""

from __future__ import annotations

import json

import pytest

from openai4s.host import stage10_science
from openai4s.host.science import ScienceConnectorError, ScienceConnectorService

KEY = "0123456789abcdef0123456789abcdef0123"

ANSWERS = {
    "esearch": {"esearchresult": {"count": "1", "idlist": ["17661"]}},
    "esummary": {"result": {"17661": {"title": "A title", "accession": "VCV1"}}},
}


@pytest.fixture()
def sent(monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", KEY)
    monkeypatch.setattr(stage10_science, "_CACHE", type(stage10_science._CACHE)())
    return []


@pytest.mark.parametrize("database", ["pubmed", "clinvar"])
def test_the_key_is_sent_but_not_returned(database, sent, tmp_path) -> None:
    def fetch(url, fmt, timeout, max_chars):
        sent.append(url)
        return json.dumps(ANSWERS["esearch" if "esearch" in url else "esummary"])

    service = ScienceConnectorService(fetch, stage10=True)
    first = service.search(database, "BRCA1")
    again = service.search(database, "BRCA1")  # answered from the cache
    assert len(sent) == 2
    assert all(f"api_key={KEY}" in url for url in sent)
    for result in (first, again):
        assert result["count"] == 1
        assert KEY not in json.dumps(result)
        assert "term=BRCA1" in result["request_url"]
        urls = [item["url"] for item in result["provenance"]["responses"]]
        assert [url + f"&api_key={KEY}" for url in urls] == sent
    saved = stage10_science.write_search_artifact(tmp_path, first)
    assert KEY not in json.dumps(saved)
    assert KEY not in (tmp_path / saved["filename"]).read_text()


def test_no_key_changes_nothing(monkeypatch, sent) -> None:
    monkeypatch.delenv("NCBI_API_KEY")

    def fetch(url, fmt, timeout, max_chars):
        sent.append(url)
        return "[]"

    with pytest.raises(ScienceConnectorError):
        ScienceConnectorService(fetch, stage10=True).search("pubmed", "a&b=c d")
    assert "api_key" not in sent[0] and "term=a%26b%3Dc+d" in sent[0]
