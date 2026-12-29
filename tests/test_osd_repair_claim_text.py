"""The automatic repair corrects the claims a table disproves and nothing else.

The sample-size pattern had no word boundary, so "mean = 45.33" was read as
"n = 45" and rewritten to the row count. A true "no missing values" was
replaced as well, and wrong counts stayed in the text next to the right one.
"""

from __future__ import annotations

import pytest

from openai4s.server.auto_repair import apply_claim_repair


def _table(rows, **columns):
    return {
        "adapter": "table",
        "complete": True,
        "summary": {"row_count": rows, "columns": columns},
    }


def _repair(answer, *tables):
    result = apply_claim_repair({"candidate_answer": answer, "adapters": tables}, [])
    assert result["changed"] is (result["candidate_answer"] != answer)
    return result["candidate_answer"]


AGE = {"mean": 45.3333333, "null_count": 0}


@pytest.mark.parametrize(
    "answer",
    [
        "mean = 45.33 years",
        "mean of age = 45.3",
        "120 patients, median = 44",
        "n = 40 treated and n = 80 controls",
        "There were no missing values.",
        "missing values in age = 0",
        "Region = 7 was excluded.",
    ],
)
def test_a_correct_sentence_is_left_alone(answer):
    assert _repair(answer, _table(120, age=AGE)) == answer


def test_a_thousands_separator_is_part_of_the_number():
    cost = {"mean": 1234.5, "null_count": 0}
    answer = "n = 1,200 and mean of cost = 1,234.5"
    assert _repair(answer, _table(1200, cost=cost)) == answer
    assert _repair("n = 1,300 rows", _table(1200, cost=cost)) == "n=1200 rows"
    assert _repair("mean of cost = 9,999.5 EUR", _table(1200, cost=cost)) == (
        "mean of cost=1234.5 EUR"
    )


def test_wrong_claims_are_corrected():
    age = {"mean": 45.5, "null_count": 3}
    assert _repair("n = 99, mean = 12.0", _table(120, age=age)) == "n=120, mean=45.5"
    assert _repair("missing values in age = 5", _table(120, age=age)) == (
        "missing values in age=3"
    )


def test_missing_values_are_named_only_where_there_are_some():
    table = _table(
        9, id={"null_count": 0}, age={"null_count": 3}, bmi={"null_count": 2}
    )
    assert _repair("There were no missing values.", table) == (
        "There were missing values in age=3; missing values in bmi=2."
    )


def test_two_tables_leave_the_claim_to_a_person():
    assert _repair("n = 99", _table(120), _table(80)) == "n = 99"
