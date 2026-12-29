"""Spanish "todo" is a word, and removing a duplicate loses no field."""

from __future__ import annotations

import copy
import time

import pytest

from openscidesk.documents.bib_audit import (
    audit_bibliography,
    deduplicate_entries,
    parse_bibtex,
    parse_ris,
)


def _flagged(value: str) -> bool:
    entry = {"entry_type": "misc", "citekey": "k", "fields": {"title": value}, "line": 1}
    return bool(audit_bibliography([entry])["placeholder_entries"])


@pytest.mark.parametrize(
    "title",
    [
        "Sobre todo, la salud: análisis de todo el país",
        "Todo sobre la diabetes tipo 2",
        "TODO SOBRE LA DIABETES",
        "Análise de todo o genoma",
        "El método TODOS",
    ],
)
def test_spanish_and_portuguese_titles_are_not_placeholders(title):
    assert not _flagged(title)


@pytest.mark.parametrize(
    "value",
    ["TODO", "todo", "{Todo}", "todo.", "TODO: finish this", "TODO add the real title",
     "Title (TODO)", "TODO, ask Ana", "tbd", "Xxxx", "???", "10.1000/xxxx"],
)
def test_real_placeholders_are_still_flagged(value):
    assert _flagged(value)


RICH = """@article{smith2020, title={A {Trial}}, author={Smith, J.}, year={2020},
  journal={Synthetic Journal}, volume={4}}
"""


def test_a_doi_only_the_removed_entry_has_is_kept():
    entries = parse_bibtex(
        RICH + "@article{smith2020, title={A trial}, doi={10.1000/ab}, volume={9}}"
    )
    before = copy.deepcopy(entries)
    result = deduplicate_entries(entries)
    (kept,) = result["kept"]
    assert kept["fields"] == {**before[0]["fields"], "doi": "10.1000/ab"}  # volume stays 4
    assert result["merged_fields"] == [{"citekey": "smith2020", "fields": ["doi"]}]
    assert result["removed"] == [before[1]]
    assert entries == before  # the input is untouched


def test_placeholders_and_second_names_are_not_copied():
    entries = parse_bibtex(
        RICH
        + "@article{smith2020, title={A trial}, doi={TODO}, date={2021-03}, "
        "journaltitle={Other}, publisher={TBD}}"
    )
    result = deduplicate_entries(entries)
    assert result["kept"] == [entries[0]] and result["merged_fields"] == []


def test_a_real_value_replaces_a_placeholder():
    entries = parse_bibtex(
        "@article{k, title={T}, author={A}, year={2020}, journal={TODO}, doi={pending}}\n"
        "@article{k, title={T}, journal={Real Journal}, doi={10.1000/ab}}"
    )
    fields = deduplicate_entries(entries)["kept"][0]["fields"]
    assert fields["journal"] == "Real Journal"
    assert fields["doi"] == "pending"  # not a known placeholder: left for the audit


def test_three_way_groups_and_ris_record_numbers():
    ris = (
        "TY  - JOUR\nID  - k\nTI  - T\nAU  - A\nPY  - 2020\nJO  - J\nER  -\n"
        "TY  - JOUR\nID  - k\nTI  - T\nAN  - 77\nVL  - 3\nER  -\n"
        "TY  - JOUR\nID  - k\nTI  - T\nVL  - 8\nDO  - 10.1000/ab\nER  -\n"
    )
    result = deduplicate_entries(parse_ris(ris))
    fields = result["kept"][0]["fields"]
    assert (fields["volume"], fields["doi"]) == ("3", "10.1000/ab")  # first donor wins
    assert "an" not in fields
    assert result["merged_fields"] == [{"citekey": "k", "fields": ["doi", "volume"]}]


def test_no_duplicates_means_nothing_merged():
    entries = parse_bibtex(RICH)
    result = deduplicate_entries(entries)
    assert result["merged_fields"] == [] and result["kept"][0] is entries[0]


def test_long_titles_are_checked_in_linear_time():
    started = time.perf_counter()
    assert not _flagged("TODO " * 40_000)
    assert time.perf_counter() - started < 2
