"""Offline BibTeX/RIS parser, auditor, cross-checker, and deduplicator tests."""

from __future__ import annotations

import time

import pytest

from openscidesk.documents.bib_audit import (
    audit_bibliography,
    deduplicate_entries,
    extract_manuscript_citations,
    parse_bibtex,
    parse_ris,
)


def test_parse_bibtex_nested_braces_and_accented_latex() -> None:
    text = r"""
@article{Smith2020,
  title = {A {Nested, Braced} Study of Caf{\'e} and $\alpha$},
  author = {Smith, J. and Alpha, A.},
  journal = {Journal of {Synthetic} Results},
  year = 2020,
}
"""
    entries = parse_bibtex(text)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["format"] == "bibtex"
    assert entry["entry_type"] == "article"
    assert entry["citekey"] == "Smith2020"
    assert entry["line"] == 2
    assert entry["fields"]["title"] == r"A {Nested, Braced} Study of Caf{\'e} and $\alpha$"
    assert entry["fields"]["author"] == "Smith, J. and Alpha, A."
    assert entry["fields"]["journal"] == "Journal of {Synthetic} Results"
    assert entry["fields"]["year"] == "2020"


def test_parse_bibtex_quoted_escaped_and_bare_values() -> None:
    text = r"""
@misc{Alpha2021,
  title = "An {Important} \"Quoted\" Title",
  year = 2021,
  note = bare_word,
}
"""
    entries = parse_bibtex(text)
    assert len(entries) == 1
    assert entries[0]["entry_type"] == "misc"
    assert entries[0]["fields"]["title"] == r'An {Important} \"Quoted\" Title'
    assert entries[0]["fields"]["year"] == "2021"
    assert entries[0]["fields"]["note"] == "bare_word"


def test_parse_bibtex_concatenation_and_string_macros() -> None:
    text = r"""
@string{jn = "Journal of "}
@string{series = "Synthetic"}
@article{Concat2022,
  title = "Part A" # " and " # "Part B",
  journal = jn # series,
  author = {Alpha, A.},
  year = 2022,
}
"""
    entries = parse_bibtex(text)
    assert len(entries) == 1
    assert entries[0]["citekey"] == "Concat2022"
    assert entries[0]["line"] == 4
    assert entries[0]["fields"]["title"] == "Part A and Part B"
    assert entries[0]["fields"]["journal"] == "Journal of Synthetic"


def test_parse_bibtex_skips_comment_and_preamble() -> None:
    text = r"""
@comment{ignore @article{fake1, title={Bad}} and {nested content}}
@preamble{"\newcommand{\foo}{bar}"}
@comment trailing comment with @article{fake2, title={Bad}}
@article{Real2023,
  title = {Real Study},
  author = {Smith, J.},
  journal = {Synthetic Journal},
  year = {2023},
}
"""
    entries = parse_bibtex(text)
    assert len(entries) == 1
    assert entries[0]["citekey"] == "Real2023"
    assert entries[0]["line"] == 5
    assert entries[0]["fields"]["title"] == "Real Study"


def test_parse_ris_multi_author_fields_and_missing_er() -> None:
    text = (
        "TY  - JOUR\n"
        "AU  - Smith, J.\n"
        "A1  - Alpha, A.\n"
        "TI  - First Study\n"
        "JF  - Synthetic Journal\n"
        "Y1  - 2021/05/12\n"
        "VL  - 12\n"
        "IS  - 3\n"
        "SP  - 10\n"
        "EP  - 25\n"
        "DO  - https://doi.org/10.1234/ABC\n"
        "AN  - 999\n"
        "ID  - Smith2021\n"
        "ER  - \n"
        "\n"
        "TY  - BOOK\n"
        "AU  - Beta, B.\n"
        "T1  - A Book\n"
        "PY  - 2019\n"
        "PB  - Example Press\n"
    )
    entries = parse_ris(text)
    assert len(entries) == 2
    first, second = entries
    assert first["format"] == "ris"
    assert first["entry_type"] == "jour"
    assert first["citekey"] == "Smith2021"
    assert first["line"] == 1
    assert first["fields"]["author"] == "Smith, J. and Alpha, A."
    assert first["fields"]["title"] == "First Study"
    assert first["fields"]["journal"] == "Synthetic Journal"
    assert first["fields"]["year"] == "2021"
    assert first["fields"]["volume"] == "12"
    assert first["fields"]["issue"] == "3"
    assert first["fields"]["pages"] == "10-25"
    assert first["fields"]["doi"] == "https://doi.org/10.1234/ABC"
    assert first["fields"]["an"] == "999"
    assert first["fields"]["id"] == "Smith2021"

    assert second["entry_type"] == "book"
    assert second["line"] == 16
    assert second["citekey"] == "beta2019"
    assert second["fields"]["author"] == "Beta, B."
    assert second["fields"]["title"] == "A Book"
    assert second["fields"]["year"] == "2019"


def test_extract_manuscript_citations_latex_and_pandoc_order() -> None:
    text = r"""
Intro \cite{alpha2020} and \citep[see][p. 2]{beta2021, gamma2022}.
More \citet{delta2023}, \autocite{eps2024}, \parencite{zeta2025}, \textcite{eta2026}.
Pandoc [@theta2027; @iota2028] and [-@kappa2029].
Repeat \cite{alpha2020} and [@beta2021].
"""
    assert extract_manuscript_citations(text) == [
        "alpha2020",
        "beta2021",
        "gamma2022",
        "delta2023",
        "eps2024",
        "zeta2025",
        "eta2026",
        "theta2027",
        "iota2028",
        "kappa2029",
    ]


def test_extract_citations_excludes_code_and_emails() -> None:
    text = r"""
Real \cite{real2020}.
Inline `\cite{hidden_inline}` and `[@hidden_pandoc]`.
```
\cite{hidden_fence}
[@hidden_fence_pandoc]
```
Contact user@example.com or user2@example.org, even [user@example.com].
Pandoc [@visible2021].
"""
    assert extract_manuscript_citations(text) == ["real2020", "visible2021"]


def _complete_entry(citekey: str, **fields: str) -> dict:
    base = {
        "format": "bibtex",
        "entry_type": "article",
        "citekey": citekey,
        "fields": {
            "title": f"Study {citekey}",
            "author": "Smith, J.",
            "year": "2020",
            "journal": "Synthetic Journal",
        },
        "line": 1,
    }
    base["fields"].update(fields)
    return base


def test_audit_detects_duplicate_keys_dois_and_titles() -> None:
    entries = [
        {
            "format": "bibtex",
            "entry_type": "article",
            "citekey": "dup2020",
            "fields": {
                "title": "Shared Title",
                "author": "Smith, J.",
                "year": "2020",
                "journal": "J1",
                "doi": "https://doi.org/10.1234/ABC",
            },
            "line": 1,
        },
        {
            "format": "bibtex",
            "entry_type": "article",
            "citekey": "other2021",
            "fields": {
                "title": "shared title!",
                "author": "Alpha, A.",
                "year": "2020",
                "journal": "J2",
                "doi": "doi:10.1234/abc",
            },
            "line": 5,
        },
        {
            "format": "bibtex",
            "entry_type": "article",
            "citekey": "dup2020",
            "fields": {
                "title": "Another Title",
                "author": "Beta, B.",
                "year": "2021",
                "journal": "J3",
                "doi": "10.5678/xyz",
            },
            "line": 9,
        },
    ]
    report = audit_bibliography(entries)
    assert report["total_entries"] == 3
    assert report["duplicate_keys"] == ["dup2020"]
    assert report["duplicate_dois"] == ["10.1234/abc"]
    assert report["duplicate_titles"] == ["shared title"]
    assert report["missing_fields"] == []
    assert report["malformed_years"] == []
    assert report["malformed_dois"] == []
    assert report["placeholder_entries"] == []
    assert report["ok"] is False


def test_audit_missing_fields_malformed_and_placeholders() -> None:
    entries = [
        _complete_entry("missJournal", journal=""),
        _complete_entry(
            "proc2020",
            title="Paper",
            booktitle="Synthetic Proceedings",
        ),
        {
            "format": "bibtex",
            "entry_type": "book",
            "citekey": "book2020",
            "fields": {
                "title": "A Book",
                "author": "Beta, B.",
                "year": "2020",
            },
            "line": 9,
        },
        _complete_entry("badYear", year="20XX"),
        _complete_entry("futureYear", year="2200"),
        _complete_entry("badDoi", doi="not-a-doi"),
        _complete_entry("shortDoi", doi="10.123/abc"),
        _complete_entry(
            "todo2020",
            title="TODO: finish this",
            year="0000",
        ),
    ]
    entries[1]["entry_type"] = "inproceedings"
    report = audit_bibliography(entries)
    assert report["total_entries"] == 8
    assert report["duplicate_keys"] == []
    assert report["duplicate_dois"] == []
    assert report["duplicate_titles"] == []
    assert len(report["missing_fields"]) == 2
    missing_by_key = {item["citekey"]: item for item in report["missing_fields"]}
    assert missing_by_key["missJournal"]["missing"] == ["journal"]
    assert missing_by_key["book2020"]["missing"] == ["publisher"]
    assert {item["year"] for item in report["malformed_years"]} == {
        "20XX",
        "2200",
        "0000",
    }
    assert {item["doi"] for item in report["malformed_dois"]} == {
        "not-a-doi",
        "10.123/abc",
    }
    assert len(report["placeholder_entries"]) == 2
    assert {item["field"] for item in report["placeholder_entries"]} == {
        "title",
        "year",
    }
    assert report["ok"] is False


def test_audit_manuscript_crosscheck_and_ok_flag() -> None:
    entries = [
        _complete_entry("cited2020", doi="10.1234/ok"),
        {
            "format": "bibtex",
            "entry_type": "inproceedings",
            "citekey": "uncited2021",
            "fields": {
                "title": "Proceedings Paper",
                "author": "Alpha, A.",
                "year": "2021",
                "booktitle": "Synthetic Proceedings",
            },
            "line": 8,
        },
    ]
    clean = audit_bibliography(entries)
    assert clean["ok"] is True
    assert clean["missing_in_bib"] == []
    assert clean["uncited_in_manuscript"] == []

    manuscript = r"See \cite{cited2020} and [@ghost2022]."
    report = audit_bibliography(entries, manuscript_text=manuscript)
    assert report["missing_in_bib"] == ["ghost2022"]
    assert report["uncited_in_manuscript"] == ["uncited2021"]
    assert report["ok"] is False


def test_deduplicate_richer_retention_and_tie_breaking() -> None:
    entry_sparse = {
        "format": "bibtex",
        "entry_type": "article",
        "citekey": "sharedKey",
        "fields": {"title": "Sparse", "author": "Smith, J."},
        "line": 1,
    }
    entry_rich = {
        "format": "bibtex",
        "entry_type": "article",
        "citekey": "otherKey",
        "fields": {
            "title": "Rich",
            "author": "Alpha, A.",
            "journal": "Synthetic Journal",
            "year": "2020",
            "doi": "https://doi.org/10.1111/ABC",
        },
        "line": 4,
    }
    tie_first = {
        "format": "bibtex",
        "entry_type": "article",
        "citekey": "tieKey",
        "fields": {"title": "Tie One", "author": "Beta, B."},
        "line": 7,
    }
    tie_second = {
        "format": "bibtex",
        "entry_type": "article",
        "citekey": "tieKey",
        "fields": {"title": "{Tie} one.", "author": "Beta, Bo"},
        "line": 10,
    }
    unique = {
        "format": "bibtex",
        "entry_type": "article",
        "citekey": "uniqueKey",
        "fields": {"title": "Unique", "author": "Delta, D."},
        "line": 13,
    }
    # The sparse entry shares a normalized DOI with the richer entry.
    entry_sparse["fields"]["doi"] = "doi:10.1111/abc"

    result = deduplicate_entries(
        [entry_sparse, entry_rich, tie_first, tie_second, unique]
    )
    assert result["kept"] == [entry_rich, tie_first, unique]
    assert result["removed"] == [entry_sparse, tie_second]
    assert result["duplicate_groups"] == [
        ["sharedKey", "otherKey"],
        ["tieKey", "tieKey"],
    ]


def test_parse_bibtex_5000_entries_linear_time_sanity() -> None:
    lines = [
        "@article{key%d, title={Study %d}, "
        "author={Smith, J. and Alpha, A.}, "
        "journal={Synthetic Journal %d}, year={%d}, "
        "doi={10.1234/study%d}}"
        % (index, index, index % 17, 2000 + index % 25, index)
        for index in range(5000)
    ]
    text = "\n".join(lines)
    started = time.monotonic()
    entries = parse_bibtex(text)
    elapsed = time.monotonic() - started

    assert len(entries) == 5000
    assert entries[0]["citekey"] == "key0"
    assert entries[-1]["citekey"] == "key4999"
    assert elapsed < 5.0

    report = audit_bibliography(entries)
    assert report["total_entries"] == 5000
    assert report["ok"] is True


def test_deduplicate_keeps_two_ris_papers_by_the_same_surname_and_year() -> None:
    records = [("Smith, Jane", "Statins and stroke"), ("Smith, Robert", "Fin regeneration")]
    text = "".join(
        f"TY  - JOUR\nAU  - {author}\nTI  - {title}\nPY  - 2020\nJO  - J\nER  - \n"
        for author, title in records
    )
    entries = parse_ris(text)

    assert [entry["citekey"] for entry in entries] == ["smith2020", "smith2020-2"]
    assert deduplicate_entries(entries)["removed"] == []
    assert audit_bibliography(entries)["duplicate_keys"] == []

    # The same record exported twice is still a duplicate.
    doubled = parse_ris(text + text)
    result = deduplicate_entries(doubled)
    assert [entry["fields"]["title"] for entry in result["kept"]] == [
        "Statins and stroke",
        "Fin regeneration",
    ]


def test_deduplicate_never_merges_untitled_generated_keys() -> None:
    record = "TY  - JOUR\nAU  - Smith, J\nPY  - 2020\nVL  - {}\nER  - \n"
    entries = parse_ris(record.format(1) + record.format(2))
    assert deduplicate_entries(entries)["removed"] == []


@pytest.mark.parametrize("placeholder", ["n/a", "-", "TODO", "doi:", "pending"])
def test_deduplicate_ignores_placeholder_dois(placeholder: str) -> None:
    entries = [
        _complete_entry("one", doi=placeholder),
        _complete_entry("two", doi=placeholder),
    ]
    assert deduplicate_entries(entries)["kept"] == entries


def test_deduplicate_reports_but_keeps_a_citekey_reused_for_another_work() -> None:
    by_title = [
        _complete_entry("k", title="Aspirin"),
        _complete_entry("k", title="Zinc"),
    ]
    by_doi = [
        _complete_entry("k", doi="10.1000/one"),
        _complete_entry("k", doi="10.1000/two"),
    ]
    for entries in (by_title, by_doi):
        assert deduplicate_entries(entries)["removed"] == []
        assert audit_bibliography(entries)["duplicate_keys"] == ["k"]


def test_deduplicate_does_not_bridge_two_dois_through_an_entry_without_one() -> None:
    first = _complete_entry("k", doi="10.1000/one")
    second = _complete_entry("k", doi="10.1000/two")
    without = _complete_entry("k")
    for order in ([first, without, second], [without, second, first]):
        result = deduplicate_entries(order)
        assert first in result["kept"] and second in result["kept"]
        assert result["removed"] == [without]


def test_deduplicate_folds_an_untitled_stub_into_its_key() -> None:
    full = _complete_entry("k")
    stub = {"entry_type": "article", "citekey": "k", "fields": {}, "line": 9}
    assert deduplicate_entries([stub, full])["kept"] == [full]


def test_deduplicate_is_linear_when_every_entry_reuses_one_citekey() -> None:
    entries = [_complete_entry("k", title=f"Title {n}") for n in range(20_000)]
    started = time.perf_counter()
    assert len(deduplicate_entries(entries)["kept"]) == 20_000
    assert time.perf_counter() - started < 5


def test_latex_quotation_marks_do_not_hide_citations() -> None:
    text = "The ``gold standard'' trial \\cite{a} and ``other'' work \\cite{b}, `so' \\cite{c}, `it' [@d]."
    assert extract_manuscript_citations(text) == ["a", "b", "c", "d"]


def test_unmatched_backtick_does_not_disable_code_stripping() -> None:
    text = "5` tall \\cite{a}\n\nThen `\\cite{hidden}` and `` x ` \\cite{hidden2} `` \\cite{b}"
    assert extract_manuscript_citations(text) == ["a", "b"]


@pytest.mark.parametrize(
    "command",
    "cite citep citet citealp citealt citeauthor citeyear citeyearpar citetitle "
    "Citet Citep Citeauthor parencite Parencite textcite Textcite autocite Autocite "
    "footcite footfullcite fullcite smartcite supercite nocite citenum".split(),
)
def test_standard_citation_commands_count_as_citations(command: str) -> None:
    text = f"\\{command}*{{one, two}} \\{command}[see][p.~3]{{three}}"
    assert extract_manuscript_citations(text) == ["one", "two", "three"]


def test_multicite_nocite_all_and_unrelated_commands() -> None:
    text = r"\cites[1]{a}[see][2]{b}{c} \citestyle{authoryear} \citetext{see text}"
    assert extract_manuscript_citations(text) == ["a", "b", "c"]
    report = audit_bibliography(
        [_complete_entry("x")], manuscript_text=r"\nocite{*}"
    )
    assert report["uncited_in_manuscript"] == report["missing_in_bib"] == []


def test_latex_comments_are_not_citations_but_percentages_are_text() -> None:
    latex = "\\section{A} 50\\% \\cite{a} % \\cite{old}\n% \\cite{older}\n\\cite{b}"
    assert extract_manuscript_citations(latex) == ["a", "b"]
    assert extract_manuscript_citations("In 50% of [@a] cases\n% @old") == ["a"]


def test_pandoc_in_text_citations_and_cross_references() -> None:
    text = (
        "As @smith2020 [p. 3] and -@doe99 show, see @fig:one, [@fig-two] and @{odd key}. "
        "Mail a.b@c.org."
    )
    assert extract_manuscript_citations(text) == ["smith2020", "doe99", "odd key"]


def test_ris_prose_that_looks_like_a_tag_stays_in_the_abstract() -> None:
    text = (
        "TY  - JOUR\nAU  - Lee, K\nTI  - Endocrine therapy in\n  older adults\n"
        "AB  - Outcomes in\nER-positive disease\nPR-negative disease\nPY  - 2020\n"
        "JO  - J\nER  -\nTY  - JOUR\nAU  - Kim, B\nTI  - Next\nER  - \n"
    )
    first, second = parse_ris(text)
    assert first["fields"]["title"] == "Endocrine therapy in older adults"
    assert first["fields"]["ab"].endswith("ER-positive disease PR-negative disease")
    assert first["fields"]["year"] == "2020"
    assert second["fields"]["title"] == "Next"


def test_ris_conference_and_book_fields_are_recognised() -> None:
    text = (
        "TY  - CONF\nAU  - A, B\nTI  - Talk\nPY  - 2020\nT2  - Proc X\nER  - \n"
        "TY  - BOOK\nAU  - C, D\nBT  - Tome\nPY  - 2021\nPB  - Wiley\nER  - \n"
    )
    assert audit_bibliography(parse_ris(text))["missing_fields"] == []


def test_biblatex_field_names_and_editors_satisfy_required_fields() -> None:
    text = """
@article{a, title={T}, author={A}, date={2020-03-01}, journaltitle={J}}
@book{b, title={U}, editor={E}, year="{2020}", publisher={P}}
@article{c, title={V}, editor={E}, year={2020}, journal={J}}
"""
    report = audit_bibliography(parse_bibtex(text))
    assert [(m["citekey"], m["missing"]) for m in report["missing_fields"]] == [
        ("c", ["author"])
    ]
    assert report["malformed_years"] == []


def test_quoted_value_keeps_braced_quotes_and_recovers_from_a_lost_brace() -> None:
    good = parse_bibtex('@article{a, title = "The {"}odd{"} {word}", year = 2020}')
    assert good[0]["fields"] == {"title": 'The {"}odd{"} {word}', "year": "2020"}

    broken = '@article{a, title = "Lost {brace", year = 2020}\n@article{b, title = "Next"}'
    assert [entry["citekey"] for entry in parse_bibtex(broken)] == ["a", "b"]


def test_stray_at_sign_does_not_skip_the_next_entry() -> None:
    text = "see @someone\n@article{a, title={T}}"
    assert [entry["citekey"] for entry in parse_bibtex(text)] == ["a"]


@pytest.mark.parametrize(
    "attack",
    [
        lambda: extract_manuscript_citations("\\cite[" * 60_000),
        lambda: extract_manuscript_citations("`` a ' " * 60_000),
        lambda: extract_manuscript_citations("".join("`" * (n % 300) + "x" for n in range(3000))),
        lambda: parse_bibtex('@a{k, t = "{x"}\n' * 20_000),
        lambda: audit_bibliography([_complete_entry("k", doi="doi:" * 60_000)]),
    ],
    ids=["cite-bracket", "backticks", "backtick-runs", "lost-braces", "doi-prefix"],
)
def test_hostile_input_is_handled_in_linear_time(attack) -> None:
    started = time.perf_counter()
    attack()
    assert time.perf_counter() - started < 5
