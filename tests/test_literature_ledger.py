"""Provenance, unknown-preservation, and roundtrip tests for the literature ledger."""

from __future__ import annotations

import json

from openscidesk.connectors.literature_ledger import LiteratureLedger


def _roundtrip(ledger: LiteratureLedger, path, rounds: int = 3) -> LiteratureLedger:
    for _ in range(rounds):
        ledger.save(path)
        ledger = LiteratureLedger(path)
    return ledger


def test_reopen_preserves_multi_source_provenance(tmp_path):
    ledger = LiteratureLedger()
    ledger.add(
        {
            "pmid": "42",
            "doi": "10.1000/duo",
            "title": "Dual provenance",
            "authors": ["Doe, Jane"],
            "year": "2021",
            "journal": "Journal of Tests",
            "source": "pubmed",
            "is_retracted": False,
        }
    )
    ledger.add(
        {
            "doi": "https://doi.org/10.1000/DUO",
            "title": "Dual provenance",
            "authors": ["Doe, Jane"],
            "year": "2021",
            "source": "crossref",
        }
    )

    assert len(ledger) == 1
    entry = ledger.entries[0]
    assert entry["sources"] == ["pubmed", "crossref"]
    assert entry["source"] == "pubmed"
    assert entry["evidence_tier"] is None
    assert entry["is_retracted"] is False

    reloaded = _roundtrip(ledger, tmp_path / "ledger.jsonl")
    stored = reloaded.entries[0]
    assert stored["sources"] == ["pubmed", "crossref"]
    assert stored["source"] == "pubmed"
    assert stored["is_retracted"] is False
    assert stored["evidence_tier"] is None
    assert stored["doi"] == "10.1000/duo"
    assert stored["pmid"] == "42"


def test_unknown_retraction_stays_unknown_across_merge_save_reload(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger = LiteratureLedger()
    ledger.add({"doi": "10.2000/unknown", "title": "Unchecked paper", "authors": ["One, A"], "year": "2019"})

    entry = ledger.entries[0]
    assert entry["is_retracted"] is None

    ledger.add(
        {
            "doi": "10.2000/unknown",
            "title": "Unchecked paper",
            "authors": ["One, A"],
            "year": "2019",
            "source": "crossref",
            "is_retracted": False,
        }
    )
    assert ledger.entries[0]["is_retracted"] is None

    reloaded = _roundtrip(ledger, path)
    assert reloaded.entries[0]["is_retracted"] is None
    assert "Retracted" not in reloaded.export_bibtex()
    assert "Retracted" not in reloaded.export_ris()

    reloaded.add(
        {
            "doi": "10.2000/unknown",
            "title": "Unchecked paper",
            "authors": ["One, A"],
            "year": "2019",
            "source": "crossref",
            "is_retracted": True,
            "retraction_detail": "update-to retraction (10.2000/retraction)",
        }
    )
    merged = reloaded.entries[0]
    assert merged["is_retracted"] is True
    assert merged["retraction_detail"] == "update-to retraction (10.2000/retraction)"
    assert merged["evidence_tier"] == "retracted"

    final = _roundtrip(reloaded, path)
    assert final.entries[0]["is_retracted"] is True
    assert final.entries[0]["retraction_detail"] == "update-to retraction (10.2000/retraction)"
    assert final.entries[0]["evidence_tier"] == "retracted"
    assert "Retracted" in final.export_bibtex()
    assert "N1  - Retracted" in final.export_ris()


def test_absent_evidence_grade_is_not_invented(tmp_path):
    ledger = LiteratureLedger()
    ledger.add({"title": "Mystery paper", "authors": ["Two, B"], "year": "2018"})

    entry = ledger.entries[0]
    assert entry["evidence_tier"] is None
    assert entry["source"] == "unknown"
    assert "peer_reviewed" not in ledger.export_ris()
    assert "KW  -" not in ledger.export_ris()

    reloaded = _roundtrip(ledger, tmp_path / "ledger.jsonl", rounds=2)
    assert reloaded.entries[0]["evidence_tier"] is None

    graded = LiteratureLedger()
    graded.add({"title": "Journal paper", "source": "pubmed", "pmid": "7", "year": "2020"})
    graded.add({"title": "Typed paper", "type": "journal-article", "peer_reviewed": True, "year": "2021"})
    graded.add({"title": "Preprint paper", "source": "biorxiv", "year": "2023"})
    graded.add({"title": "Retracted paper", "is_retracted": True, "year": "2017"})
    assert [item["evidence_tier"] for item in graded.entries] == [
        None,
        "peer_reviewed",
        "preprint",
        "retracted",
    ]


def test_historical_rows_survive_repeated_roundtrips(tmp_path):
    path = tmp_path / "historical.jsonl"
    rows = [
        {
            "doi": "10.3000/merged",
            "title": "Merged paper",
            "authors": ["Doe, Jane"],
            "year": "2020",
            "journal": "Journal of Tests",
            "source": "pubmed",
            "sources": ["pubmed", "crossref"],
            "is_retracted": None,
            "evidence_tier": "peer_reviewed",
        },
        {
            "title": "Legacy retracted row",
            "authors": ["Roe, Richard"],
            "year": "2016",
            "source": "crossref",
            "sources": ["crossref"],
            "is_retracted": True,
            "retraction_detail": "update-to retraction (10.3000/retract)",
            "evidence_tier": "retracted",
        },
        {
            "doi": "10.3000/sourceless",
            "title": "Row without primary",
            "sources": ["crossref"],
            "is_retracted": None,
        },
        {
            "title": "Row without any provenance",
            "authors": ["Anon"],
            "year": "2015",
            "is_retracted": None,
        },
    ]
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )

    ledger = LiteratureLedger(path)
    merged, legacy, sourceless, bare = ledger.entries

    assert merged["sources"] == ["pubmed", "crossref"]
    assert merged["source"] == "pubmed"
    assert merged["is_retracted"] is None
    assert merged["evidence_tier"] is None

    assert legacy["is_retracted"] is True
    assert legacy["retraction_detail"] == "update-to retraction (10.3000/retract)"
    assert legacy["evidence_tier"] == "retracted"

    assert sourceless["source"] == "crossref"
    assert sourceless["sources"] == ["crossref"]
    assert sourceless["is_retracted"] is None
    assert sourceless["evidence_tier"] is None

    assert bare["sources"] == ["unknown"]
    assert bare["is_retracted"] is None
    assert bare["evidence_tier"] is None

    bib = ledger.export_bibtex()
    ris = ledger.export_ris()
    previous = ledger.entries
    for _ in range(3):
        ledger.save(path)
        ledger = LiteratureLedger(path)
        assert ledger.entries == previous
        assert ledger.export_bibtex() == bib
        assert ledger.export_ris() == ris
        previous = ledger.entries
