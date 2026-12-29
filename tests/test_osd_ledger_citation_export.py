"""Every record of the ledger reaches the bibliography, and LaTeX can read it."""

from __future__ import annotations

import re

import pytest

from openscidesk.connectors.crossref_retraction import bibtex_from_record
from openscidesk.connectors.literature_ledger import LiteratureLedger


def _keys(bibtex: str) -> list[str]:
    return re.findall(r"^@\w+\{([^,]+),$", bibtex, re.MULTILINE)


def test_records_without_latin_letters_have_their_own_keys():
    ledger = LiteratureLedger()
    for number, title in enumerate(["\u80ba\u764c\u7814\u7a76", "\u809d\u764c\u7814\u7a76", "\u80c3\u764c\u7814\u7a76"]):
        ledger.add({"title": title, "authors": ["\u738b\u4f1f"], "year": "2020", "doi": f"10.1/{number}"})
    bibtex = ledger.export_bibtex()
    assert _keys(bibtex) == ["anon2020work", "anon2020work-2", "anon2020work-3"]
    assert [f"10.1/{n}" in bibtex for n in range(3)] == [True] * 3


def test_a_key_that_is_unique_does_not_change():
    record = {"title": "Deep learning", "authors": ["LeCun, Yann"], "year": "2015"}
    ledger = LiteratureLedger()
    ledger.add(record)
    assert ledger.export_bibtex() == bibtex_from_record(record)
    assert _keys(ledger.export_bibtex()) == ["lecun2015deeplearning"]


def test_characters_that_latex_reads_as_commands():
    bibtex = bibtex_from_record(
        {
            "title": "95% of R&D costs $5: IL_6 #1 at 10^3",
            "authors": ["Smith & Co"],
            "journal": "Food & Function",
            "year": "2020",
            "doi": "10.1000/a_b",
            "url": "https://example.org/a_b?x=1&y=%20",
        }
    )
    assert r"title = {95\% of R\&D costs \$5: IL\_6 \#1 at 10\^{}3}," in bibtex
    assert r"author = {Smith \& Co}," in bibtex
    assert r"journal = {Food \& Function}," in bibtex
    # These two are printed by commands that take them literally.
    assert "doi = {10.1000/a_b}," in bibtex
    assert "url = {https://example.org/a_b?x=1&y=%20}," in bibtex


@pytest.mark.parametrize("name", ["doi", "pmid"])
def test_two_notices_called_correction_stay_apart(name):
    ledger = LiteratureLedger()
    ledger.add({"title": "Correction", "year": "2020", name: "10.1/a" if name == "doi" else "1"})
    ledger.add({"title": "Correction", "year": "2020", name: "10.1/b" if name == "doi" else "2"})
    assert len(ledger.entries) == 2
    # The same one again is still recognised.
    ledger.add({"title": "Correction", "year": "2020", name: "10.1/a" if name == "doi" else "1"})
    assert len(ledger.entries) == 2


def test_a_preprint_and_its_journal_version_are_still_one():
    ledger = LiteratureLedger()
    paper = {"title": "A trial of X", "authors": ["Lee, A"], "year": "2020"}
    ledger.add({**paper, "doi": "10.1101/1"}, source="biorxiv")
    ledger.add({**paper, "doi": "10.1000/1"}, source="crossref")
    assert len(ledger.entries) == 1
