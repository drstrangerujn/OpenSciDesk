"""L0 looks up the DOI that is written, not a fragment of it.

A cut or padded DOI does not exist at Crossref, so a genuine reference was
reported as `nonexistent_citation` and handed to the author model to repair.
"""

from __future__ import annotations

import time

import pytest

from openscidesk.review.deterministic_gates import run_deterministic_gates


def looked_up(text: str) -> list[str]:
    seen: list[str] = []

    def resolver(kind, identifier):
        seen.append(identifier)
        return {"exists": True, "is_retracted": False}

    assert run_deterministic_gates(text, citation_resolver=resolver)["passed"]
    return seen


LANCET = "10.1016/s0140-6736(20)30566-3"
SICI = "10.1002/(sici)1097-0258(19980815)17:15<1661::aid-sim968>3.0.co;2-2"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("doi:10.1016/S0140-6736(20)30566-3", LANCET),
        ("Zhou et al. (doi 10.1016/S0140-6736(20)30566-3).", LANCET),
        ("[Zhou](https://doi.org/10.1016/S0140-6736(20)30566-3), 2020", LANCET),
        ("10.1002/(SICI)1097-0258(19980815)17:15<1661::AID-SIM968>3.0.CO;2-2", SICI),
        ("<https://doi.org/10.1000/xyz123>", "10.1000/xyz123"),
        ("**10.1000/xyz123**", "10.1000/xyz123"),
        ("_10.1000/xyz123_", "10.1000/xyz123"),
        ("| 10.1000/xyz123|", "10.1000/xyz123"),
        (r"\href{https://doi.org/10.1000/xyz123}{link}", "10.1000/xyz123"),
        (r"10.1000/xyz\_123", "10.1000/xyz_123"),
        ("10.1000/xyz123<br>next", "10.1000/xyz123"),
        ("\uff0810.1000/xyz123\uff09", "10.1000/xyz123"),
        ("10.1000/xyz123\uff0c\u53c2\u89c1", "10.1000/xyz123"),
        ("https://doi.org/10.1000/xyz123?utm_source=x", "10.1000/xyz123"),
        (
            "https://www.biorxiv.org/content/10.1101/2020.01.30.927863v2.full.pdf",
            "10.1101/2020.01.30.927863",
        ),
        (
            "https://www.frontiersin.org/articles/10.3389/fimmu.2020.00068/full",
            "10.3389/fimmu.2020.00068",
        ),
        # Outside an address these endings may belong to the DOI.
        ("10.1000/report.pdf", "10.1000/report.pdf"),
        ("10.1000/set/full", "10.1000/set/full"),
        # Unchanged from before.
        ("(10.1000/xyz123).", "10.1000/xyz123"),
        ('"10.1000/xyz123",', "10.1000/xyz123"),
    ],
)
def test_reference_is_looked_up_as_written(text, expected):
    assert looked_up(text) == [expected]


def test_list_of_dois_is_split():
    assert looked_up("10.1000/a3;10.1000/b3, 10.1000/c3") == [
        "10.1000/a3",
        "10.1000/b3",
        "10.1000/c3",
    ]


def test_long_hostile_text_stays_linear():
    started = time.perf_counter()
    looked_up("10.1000/" + "a(" * 100_000 + "3")
    looked_up("https://" + "x/" * 100_000 + "10.1000/a3")
    assert time.perf_counter() - started < 5
