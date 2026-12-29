"""L0 must read tables as pandas, R and Excel write them by default.

A table L0 cannot parse is a high finding, and any L0 finding skips the
independent reviewer, so a false one costs the whole review of that answer.
"""

from __future__ import annotations

import csv
import io

import pytest

from openscidesk.review.deterministic_gates import run_deterministic_gates
from openscidesk.review.readonly_probes import inspect_table_slice, scan_table

EXPORTS = {
    "pandas_to_csv.csv": b",a,b\n0,1,3\n1,2,4\n",
    "pandas_saved_twice.csv": b",Unnamed: 0,a\n0,0,1\n1,1,2\n",
    "r_write_csv.csv": b'"","a","b"\n"1",1,3\n"2",2,4\n',
    "r_write_table.tsv": b"s1\ts2\nTP53\t1\t3\nBRCA1\t2\t4\n",
    "excel_gb18030.csv": "\u5e74\u9f84,\u6027\u522b\n61,\u7537\n58,\u5973\n".encode("gb18030"),
    "excel_unicode_text.tsv": "a\tb\n1\t3\n2\t4\n".encode("utf-16"),
    "excel_semicolon.csv": b"a;b\n1,5;3\n2,5;4\n",
    "plain.csv": b"\xef\xbb\xbfa,b\n1,3\n2,4\n",
}


@pytest.mark.parametrize("name", EXPORTS)
def test_default_exports_are_read_as_two_rows(tmp_path, name):
    (tmp_path / name).write_bytes(EXPORTS[name])
    receipt = run_deterministic_gates("Saved the table.", tmp_path, [name])
    assert receipt["findings"] == []
    assert receipt["passed"] is True
    assert receipt["table_summaries"][0]["row_count"] == 2


def test_row_names_get_a_column_and_values_stay_under_their_own_header(tmp_path):
    (tmp_path / "counts.tsv").write_bytes(EXPORTS["r_write_table.tsv"])
    table = inspect_table_slice(tmp_path, "counts.tsv")
    assert table["columns"] == ["Unnamed: 0", "s1", "s2"]
    assert table["rows"][1] == {"Unnamed: 0": "BRCA1", "s1": "2", "s2": "4"}
    assert table["stats"]["s2"]["mean"] == 3.5


def test_all_nan_column_is_still_found_after_a_row_name_column(tmp_path):
    (tmp_path / "t.csv").write_bytes(b",a,b\n0,1,\n1,2,NA\n")
    receipt = run_deterministic_gates("Done.", tmp_path, ["t.csv"])
    assert [f["claim_ref"] for f in receipt["findings"]] == ["t.csv:b"]


@pytest.mark.parametrize(
    "data",
    [
        b"a,a\n1,2\n",  # duplicate header
        b"a,,c\n1,2,3\n",  # blank header that is not the row names
        b"a,b\n1,2\n1,2,3\n",  # a later row is too long
        b"a,b\n1,2,3,4\n",  # two cells too many
        b"a,b\n1,2,3\n1,2\n",  # row names in one row only
        b"a,b\n\xff\xff,2\n",  # neither UTF-8 nor GB18030
        b'a,b\n"1,2\n',  # unclosed quote
        b"",
    ],
)
def test_broken_tables_are_still_refused(data):
    with pytest.raises((ValueError, csv.Error)):
        scan_table(io.BytesIO(data), ".csv")


def test_header_without_rows_is_still_an_empty_table(tmp_path):
    (tmp_path / "t.csv").write_bytes(b"a,b\n")
    receipt = run_deterministic_gates("Done.", tmp_path, ["t.csv"])
    assert [f["category"] for f in receipt["findings"]] == ["empty_table"]
