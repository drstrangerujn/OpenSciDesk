"""`row_count_mismatch` compares a stated N with a table that can be the cohort."""

from __future__ import annotations

import pytest

from openscidesk.review.deterministic_gates import run_deterministic_gates


def categories(tmp_path, text, rows, name="results.csv"):
    (tmp_path / name).write_text("a,b\n" + "1,2\n" * rows)
    return [f["category"] for f in run_deterministic_gates(text, tmp_path, [name])["findings"]]


@pytest.mark.parametrize(
    ("text", "rows"),
    [
        ("We analysed N = 312 patients; the Cox model is attached.", 10),
        ("RNA-seq of N = 12 samples; all genes are in the table.", 20_000),
        ("N = 312 patients.", 312),
    ],
)
def test_study_size_is_not_compared_with_a_result_table(tmp_path, text, rows):
    assert categories(tmp_path, text, rows) == []


@pytest.mark.parametrize(
    ("text", "rows"),
    [
        ("We analysed N = 312 patients.", 298),
        ("We analysed N = 10 patients.", 5),
        ("We analysed N = 100 patients.", 200),
        # Named on the same line: always compared.
        ("results.csv holds N = 312 patients.", 10),
    ],
)
def test_wrong_cohort_size_is_still_reported(tmp_path, text, rows):
    assert categories(tmp_path, text, rows) == ["row_count_mismatch"]
