"""Every worksheet is checked, missing markers count, dates are not birth dates."""

from __future__ import annotations

import csv
import json
import sys
import zipfile
from pathlib import Path

import pytest

from openscidesk.preview.data_health import (
    anonymize_tabular_file,
    deanonymize_table,
    inspect_data_health,
    scan_file_pii,
)

PHONE = "13800138000"
EMAIL = "patient.test@example.com"
_MAIN = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _workbook(path: Path, sheets: list[tuple[str, list[list[str]]]]) -> Path:
    """A hand-written workbook, so that both readers see the same bytes."""

    def cell(ref: str, text: str) -> str:
        return f'<c r="{ref}" t="inlineStr"><is><t>{text}</t></is></c>'

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" ContentType='
            '"application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/'
            'vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            + "".join(
                f'<Override PartName="/xl/worksheets/part{n}.xml" ContentType="application/'
                'vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                for n in range(len(sheets))
            )
            + "</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="r" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "xl/workbook.xml",
            f'<workbook {_MAIN} xmlns:r="{_REL}"><sheets>'
            + "".join(
                f'<sheet name="{name}" sheetId="{n + 1}" r:id="s{n}"'
                f'{" state=" + chr(34) + "hidden" + chr(34) if n == 2 else ""}/>'
                for n, (name, _rows) in enumerate(sheets)
            )
            + "</sheets></workbook>",
        )
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(
                f'<Relationship Id="s{n}" Type="{_REL}/worksheet" '
                f'Target="worksheets/part{n}.xml"/>'
                for n in range(len(sheets))
            )
            + "</Relationships>",
        )
        for n, (_name, rows) in enumerate(sheets):
            archive.writestr(
                f"xl/worksheets/part{n}.xml",
                f"<worksheet {_MAIN}><sheetData>"
                + "".join(
                    f'<row r="{r}">'
                    + "".join(cell(f"{chr(65 + c)}{r}", text) for c, text in enumerate(row))
                    + "</row>"
                    for r, row in enumerate(rows, start=1)
                )
                + "</sheetData></worksheet>",
            )
    return path


@pytest.fixture(params=["openpyxl", "stdlib"])
def reader(request, monkeypatch):
    if request.param == "openpyxl":
        pytest.importorskip("openpyxl")
    else:
        monkeypatch.setitem(sys.modules, "openpyxl", None)
    return request.param


def test_identifiers_on_later_and_hidden_worksheets_are_reported(tmp_path, reader):
    path = _workbook(
        tmp_path / "trial.xlsx",
        [
            ("Results", [["arm", "score"], ["A", "1"], ["B", "2"]]),
            ("Contacts", [["code", "note"], ["1", PHONE], ["2", "none"]]),
            ("Hidden", [["code", "note"], ["1", EMAIL]]),
            ("Empty", []),
        ],
    )
    scan = scan_file_pii(path)
    card = inspect_data_health(path)
    for pii in (scan, card["pii"]):
        assert pii["risk_level"] == "high"
        assert [(f["sheet"], f["column"], f["categories"]) for f in pii["findings"]] == [
            ("Contacts", "Contacts!note", ["phone"]),
            ("Hidden", "Hidden!note", ["email"]),
        ]
        assert pii["scanned_rows"] == 5
    assert card["row_count"] == 2 and card["col_count"] == 2  # still sheet one
    assert card["other_sheets"] == [
        {"name": "Contacts", "row_count": 2, "col_count": 2},
        {"name": "Hidden", "row_count": 1, "col_count": 2},
    ]
    assert any("only the first worksheet" in item for item in card["warnings"])
    assert PHONE not in json.dumps([scan, card])


def test_row_limit_applies_per_sheet_and_is_disclosed(tmp_path, reader):
    path = _workbook(
        tmp_path / "long.xlsx",
        [("One", [["a"], ["1"]]), ("Two", [["a"], *([["x"]] * 9), [PHONE]])],
    )
    card = inspect_data_health(path, max_rows=4)
    assert any("first 4 of 10 rows of worksheet 'Two'" in w for w in card["warnings"])


def test_a_personal_worksheet_name_or_headerless_sheet_is_not_echoed(tmp_path, reader):
    path = _workbook(
        tmp_path / "names.xlsx",
        [("One", [["a"], ["1"]]), (EMAIL, [[PHONE, "x"], ["13900139000", "y"]])],
    )
    card = inspect_data_health(path)
    assert card["pii"]["findings"][0]["column"] == "sheet_2!column_1"
    assert card["pii"]["findings"][0]["match_count"] == 2
    assert PHONE not in json.dumps(card) and EMAIL not in json.dumps(card)


def test_anonymize_names_the_worksheets_it_leaves_out(tmp_path, reader):
    path = _workbook(
        tmp_path / "in.xlsx",
        [("One", [["phone"], [PHONE]]), ("Two", [["a"], ["1"]]), ("Blank", [])],
    )
    result = anonymize_tabular_file(path, tmp_path / "ws" / "o.csv", tmp_path / "keys")
    assert result["skipped_sheets"] == ["Two"]


def test_single_sheet_workbook_reports_no_other_sheets(tmp_path, reader):
    path = _workbook(tmp_path / "in.xlsx", [("One", [["a"], ["1"]])])
    card = inspect_data_health(path)
    assert card["other_sheets"] == [] and card["warnings"] == ["Column 'a' is constant."]


def _csv(tmp_path: Path, *rows: str) -> Path:
    path = tmp_path / "in.csv"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return path


def test_missing_markers_count_as_missing_not_as_text(tmp_path):
    path = _csv(tmp_path, "age,ion", "40,Na", "NA,K", "N/A,Na", "50,K")
    card = inspect_data_health(path)
    age, ion = card["columns"]
    assert (age["inferred_type"], age["missing_count"], age["missing_pct"]) == ("integer", 2, 50.0)
    assert (age["min"], age["median"], age["max"]) == (40, 45, 50)
    assert ion["missing_count"] == 0  # sodium is a value
    assert card["missing_cells_pct"] == 25.0
    assert not any("mixes numeric" in item for item in card["warnings"])


def test_visit_dates_are_dates_and_birth_dates_are_birth_dates(tmp_path):
    path = _csv(
        tmp_path,
        "visit_date,patient_dob,Date of Birth,birth_weight",
        "2024-01-05,1980-03-02,1980-03-02,3100",
    )
    card = inspect_data_health(path)
    assert [(f["column"], f["categories"]) for f in card["pii"]["findings"]] == [
        ("visit_date", ["date"]),
        ("patient_dob", ["dob"]),
        ("Date of Birth", ["dob"]),
    ]
    assert any("unchanged: visit_date." in item for item in card["warnings"])
    assert "2024-01-05" not in json.dumps(card)


def test_anonymize_keeps_visit_dates_and_missing_markers(tmp_path):
    path = _csv(
        tmp_path, "mrn,visit_date,dob", "X1,2024-01-05,1980-03-02", "NA,2024-02-05,NA"
    )
    out = tmp_path / "ws" / "out.csv"
    result = anonymize_tabular_file(path, out, tmp_path / "keys")
    with out.open(encoding="utf-8", newline="") as fh:
        assert list(csv.reader(fh))[1:] == [
            ["MRN_0001", "2024-01-05", "DOB_0001"],
            ["NA", "2024-02-05", "NA"],
        ]
    assert result["date_columns_kept"] == ["visit_date"]
    assert result["remaining_pii_columns"] == []
    back = tmp_path / "back.csv"
    deanonymize_table(out, result["mapping_path"], back)
    assert back.read_bytes() == path.read_bytes()

    named = tmp_path / "ws" / "named.csv"
    result = anonymize_tabular_file(path, named, tmp_path / "keys", columns=["visit_date"])
    assert "2024-01-05" not in named.read_text(encoding="utf-8")
    assert result["date_columns_kept"] == []
    assert result["remaining_pii_columns"] == ["mrn", "dob"]
