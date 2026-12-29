"""Tests for local clinical PII pre-check, reversible anonymization and health cards.

All personal data in this module is synthetic and generated algorithmically.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from openscidesk.preview import data_health as dh
from openscidesk.preview.data_health import (
    anonymize_tabular_file,
    deanonymize_table,
    inspect_data_health,
    is_valid_prc_id_18,
    scan_file_pii,
)

REPO = Path(__file__).resolve().parents[1]

_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_CHECK = "10X98765432"


def _make_prc_id(body17: str) -> str:
    assert len(body17) == 17
    total = sum(int(body17[i]) * _WEIGHTS[i] for i in range(17))
    return body17 + _CHECK[total % 11]


ID_1 = _make_prc_id("11010519800102001")
ID_2 = _make_prc_id("31010119750505002")
RAW_NAME_1 = "张甲乙"
RAW_NAME_2 = "李四"
RAW_PHONE_1 = "13800138000"
RAW_PHONE_2 = "13900139000"
RAW_MRN_1 = "MRN-TEST-0001"
RAW_MRN_2 = "MRN-TEST-0002"
RAW_EMAIL_1 = "patient.test@example.com"
RAW_EMAIL_2 = "li.si@example.com"
RAW_ADDR_1 = "测试省测试市测试路1号"
RAW_ADDR_2 = "示例省示例市示例路2号"
RAW_DOB_1 = "1980-01-02"
RAW_DOB_2 = "1975-05-05"


def _write_csv(path: Path, rows: list[list[str]], *, encoding: str = "utf-8") -> None:
    text = "\n".join(",".join(row) for row in rows) + "\n"
    path.write_bytes(text.encode(encoding))


def _read_csv(path: Path, *, encoding: str = "utf-8", delimiter: str = ","):
    with path.open("r", encoding=encoding, newline="") as fh:
        return list(csv.reader(fh, delimiter=delimiter))


# ---------------------------------------------------------------------------
# PRC Resident ID validation
# ---------------------------------------------------------------------------


def test_is_valid_prc_id_18_checksum_and_dates() -> None:
    assert is_valid_prc_id_18(ID_1)
    assert is_valid_prc_id_18(ID_2)

    wrong_check = "0" if ID_1[-1] != "0" else "1"
    assert not is_valid_prc_id_18(ID_1[:-1] + wrong_check)

    # Valid checksum but impossible calendar date must still be rejected.
    fake_date_id = _make_prc_id("11010519800230001")
    assert not is_valid_prc_id_18(fake_date_id)
    bad_month_id = _make_prc_id("11010519801301001")
    assert not is_valid_prc_id_18(bad_month_id)

    assert not is_valid_prc_id_18(ID_1[:-1])
    assert not is_valid_prc_id_18("0" + ID_1[1:])
    assert not is_valid_prc_id_18("11010519800102001A")
    assert not is_valid_prc_id_18(123)
    assert not is_valid_prc_id_18("")

    # Find a synthetic ID whose check character is X and test lowercase x.
    x_id = None
    for seq in range(1000):
        body = f"11010519800102{seq:03d}"
        candidate = _make_prc_id(body)
        if candidate.endswith("X"):
            x_id = candidate
            break
    assert x_id is not None
    assert is_valid_prc_id_18(x_id)
    assert is_valid_prc_id_18(x_id[:-1] + "x")


# ---------------------------------------------------------------------------
# PII scanning
# ---------------------------------------------------------------------------


def _clinical_rows() -> list[list[str]]:
    return [
        [
            "患者姓名",
            "身份证号",
            "电话",
            "住院号",
            "邮箱",
            "家庭地址",
            "出生日期",
            "诊断",
            "备注",
        ],
        [
            RAW_NAME_1,
            ID_1,
            RAW_PHONE_1,
            RAW_MRN_1,
            RAW_EMAIL_1,
            RAW_ADDR_1,
            RAW_DOB_1,
            "高血压",
            "",
        ],
        [
            RAW_NAME_1,
            ID_1,
            RAW_PHONE_1,
            RAW_MRN_1,
            RAW_EMAIL_1,
            RAW_ADDR_1,
            RAW_DOB_1,
            "高血压",
            "随访",
        ],
        [
            RAW_NAME_2,
            ID_2,
            RAW_PHONE_2,
            RAW_MRN_2,
            RAW_EMAIL_2,
            RAW_ADDR_2,
            RAW_DOB_2,
            "糖尿病",
            "复诊",
        ],
    ]


def test_scan_gb18030_high_risk_and_masks_everything(tmp_path: Path) -> None:
    src = tmp_path / "clinical_gb18030.csv"
    _write_csv(src, _clinical_rows(), encoding="gb18030")

    result = scan_file_pii(src)
    assert result["has_pii"] is True
    assert result["risk_level"] == "high"
    assert result["scanned_rows"] == 3
    by_column = {f["column"]: f for f in result["findings"]}
    assert "patient_name" in by_column["患者姓名"]["categories"]
    assert "prc_national_id" in by_column["身份证号"]["categories"]
    assert "phone" in by_column["电话"]["categories"]
    assert "mrn" in by_column["住院号"]["categories"]
    assert "email" in by_column["邮箱"]["categories"]
    assert "address" in by_column["家庭地址"]["categories"]
    assert "dob" in by_column["出生日期"]["categories"]
    assert by_column["患者姓名"]["sample_masked"] == "张**"
    assert by_column["身份证号"]["sample_masked"] == "1101**********0011"
    assert by_column["电话"]["sample_masked"] == "138****8000"
    assert "诊断" not in by_column

    raw_values = [
        RAW_NAME_1,
        RAW_NAME_2,
        ID_1,
        ID_2,
        RAW_PHONE_1,
        RAW_PHONE_2,
        RAW_MRN_1,
        RAW_MRN_2,
        RAW_EMAIL_1,
        RAW_EMAIL_2,
        RAW_ADDR_1,
        RAW_ADDR_2,
        RAW_DOB_1,
        RAW_DOB_2,
    ]
    blob = json.dumps(result, ensure_ascii=False)
    for raw in raw_values:
        assert raw not in blob, f"raw PII leaked into scan result: {raw!r}"
    for finding in result["findings"]:
        assert finding["sample_masked"]

    assert "PII" in result["warning_en"]
    assert result["warning_zh"]

    card = inspect_data_health(src)
    assert card["encoding"] == "gb18030"
    assert card["delimiter"] == ","
    assert any("GB18030" in warning for warning in card["warnings"])
    assert card["pii"]["risk_level"] == "high"
    assert card["pii"]["findings"] == result["findings"]
    assert all(raw not in json.dumps(card, ensure_ascii=False) for raw in raw_values)


def test_scan_low_risk_and_no_pii(tmp_path: Path) -> None:
    low = tmp_path / "low.csv"
    _write_csv(
        low,
        [
            ["邮箱", "出生日期", "家庭地址"],
            [RAW_EMAIL_1, RAW_DOB_1, RAW_ADDR_1],
            [RAW_EMAIL_2, RAW_DOB_2, RAW_ADDR_2],
        ],
    )
    low_result = scan_file_pii(low)
    assert low_result["has_pii"] is True
    assert low_result["risk_level"] == "low"
    assert {c for f in low_result["findings"] for c in f["categories"]} <= {
        "email",
        "dob",
        "address",
    }
    assert RAW_EMAIL_1 not in json.dumps(low_result, ensure_ascii=False)

    clean = tmp_path / "clean.csv"
    _write_csv(
        clean,
        [
            ["sample_id", "gene", "group", "name"],
            ["S-001", "EGFR", "A", "EGFR"],
            ["S-002", "TP53", "B", "TP53"],
        ],
    )
    clean_result = scan_file_pii(clean)
    assert clean_result["has_pii"] is False
    assert clean_result["risk_level"] == "none"
    assert clean_result["findings"] == []
    assert "PII" in clean_result["warning_en"]

    weak = tmp_path / "weak.csv"
    _write_csv(
        weak,
        [
            ["name", "group"],
            ["John Smith", "A"],
            ["Jane Doe", "B"],
        ],
    )
    weak_result = scan_file_pii(weak)
    assert weak_result["risk_level"] == "high"
    assert weak_result["findings"][0]["categories"] == ["patient_name"]
    assert "John Smith" not in json.dumps(weak_result, ensure_ascii=False)
    assert weak_result["findings"][0]["sample_masked"] == "J*** S****"


def test_inspect_reuses_parsed_rows(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "one_pass.csv"
    _write_csv(
        src,
        [["group", "value"], ["A", "1"], ["B", "2"]],
    )
    calls = {"count": 0}
    original = dh._iter_table_rows

    def counting(*args, **kwargs):
        calls["count"] += 1
        yield from original(*args, **kwargs)

    monkeypatch.setattr(dh, "_iter_table_rows", counting)
    card = inspect_data_health(src)
    assert calls["count"] == 1
    assert card["row_count"] == 2
    assert card["pii"]["scanned_rows"] == 2


# ---------------------------------------------------------------------------
# Reversible anonymization
# ---------------------------------------------------------------------------


def test_anonymize_roundtrip_consistency_permissions_and_atomic(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    keys = tmp_path / "reid_keys"
    src = tmp_path / "source.csv"
    original_rows = _clinical_rows()
    _write_csv(src, original_rows, encoding="gb18030")
    source_bytes_before = src.read_bytes()

    out = workspace / "anonymized.csv"
    result = anonymize_tabular_file(src, out, keys)
    assert set(result) == {
        "out_path",
        "mapping_path",
        "mapping_sha256",
        "anonymized_columns",
        "remaining_pii_columns",
        "row_count",
        "unique_values_mapped",
        "skipped_sheets",
        "date_columns_kept",
    }
    assert Path(result["out_path"]) == out
    mapping_path = Path(result["mapping_path"])
    assert mapping_path.exists()
    assert mapping_path.parent == keys
    assert result["row_count"] == 3
    assert result["anonymized_columns"] == [
        "患者姓名",
        "身份证号",
        "电话",
        "住院号",
        "邮箱",
        "家庭地址",
        "出生日期",
    ]
    assert result["unique_values_mapped"] == 14

    # Results never carry raw PII.
    result_blob = json.dumps(result, ensure_ascii=False)
    for raw in [
        RAW_NAME_1,
        ID_1,
        RAW_PHONE_1,
        RAW_MRN_1,
        RAW_EMAIL_1,
        RAW_ADDR_1,
        RAW_DOB_1,
    ]:
        assert raw not in result_blob

    # Output file: consistent pseudonyms, repeated patients keep join keys,
    # empty cells stay empty, and the source file is untouched.
    out_rows = _read_csv(out, encoding="utf-8")
    assert out_rows[0] == original_rows[0]
    assert out_rows[1][0] == out_rows[2][0] == "PAT_0001"
    assert out_rows[3][0] == "PAT_0002"
    assert out_rows[1][1] == out_rows[2][1] == "ID_0001"
    assert out_rows[1][2] == out_rows[2][2] == "TEL_0001"
    assert out_rows[1][3] == out_rows[2][3] == "MRN_0001"
    assert out_rows[1][4] == out_rows[2][4] == "EML_0001"
    assert out_rows[1][5] == out_rows[2][5] == "ADR_0001"
    assert out_rows[1][6] == out_rows[2][6] == "DOB_0001"
    assert out_rows[1][7] == "高血压"
    assert out_rows[1][8] == ""
    assert out_rows[2][8] == "随访"
    assert src.read_bytes() == source_bytes_before
    assert [p.name for p in workspace.iterdir()] == ["anonymized.csv"]

    # Mapping file contains the reversible keys with 0o600 permissions.
    assert mapping_path.read_bytes().hex()
    if os.name == "posix":
        assert stat.S_IMODE(mapping_path.stat().st_mode) == 0o600
    digest = hashlib.sha256(mapping_path.read_bytes()).hexdigest()
    assert result["mapping_sha256"] == digest
    mapping_payload = json.loads(mapping_path.read_text(encoding="utf-8"))
    assert mapping_payload["columns"][0]["values"]["PAT_0001"] == RAW_NAME_1

    restored = workspace / "restored.csv"
    roundtrip = deanonymize_table(out, mapping_path, restored)
    assert set(roundtrip) == {
        "out_path",
        "mapping_path",
        "row_count",
        "restored_values",
        "restored_columns",
    }
    assert roundtrip["row_count"] == 3
    assert roundtrip["restored_values"] == 21
    assert _read_csv(restored, encoding="utf-8") == original_rows
    for raw in [RAW_NAME_1, ID_1, RAW_PHONE_1, RAW_EMAIL_1]:
        assert raw not in json.dumps(roundtrip, ensure_ascii=False)


def test_anonymize_explicit_columns_and_empty_preserved(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    keys = tmp_path / "keys"
    src = tmp_path / "explicit.csv"
    _write_csv(
        src,
        [
            ["姓名", "电话", "诊断", "备注"],
            [RAW_NAME_1, RAW_PHONE_1, "高血压", ""],
            [RAW_NAME_2, RAW_PHONE_2, "糖尿病", ""],
        ],
    )
    out = workspace / "explicit_anon.csv"
    result = anonymize_tabular_file(src, out, keys, columns=["电话"])
    assert result["anonymized_columns"] == ["电话"]
    rows = _read_csv(out)
    assert rows[0] == ["姓名", "电话", "诊断", "备注"]
    assert rows[1] == [RAW_NAME_1, "TEL_0001", "高血压", ""]
    assert rows[2] == [RAW_NAME_2, "TEL_0002", "糖尿病", ""]

    with pytest.raises(ValueError, match="Unknown anonymization columns"):
        anonymize_tabular_file(
            src, workspace / "bad.csv", keys, columns=["不存在"]
        )


def test_anonymize_refuses_unsafe_paths(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    src = tmp_path / "src.csv"
    _write_csv(src, [["姓名"], [RAW_NAME_1]])
    keys_inside = workspace / "keys"
    keys_inside.mkdir()

    with pytest.raises(ValueError):
        anonymize_tabular_file(src, workspace / "out.csv", workspace)
    with pytest.raises(ValueError):
        anonymize_tabular_file(src, workspace / "out.csv", keys_inside)
    with pytest.raises(ValueError):
        anonymize_tabular_file(src, src, tmp_path / "keys")
    assert not (workspace / "out.csv").exists()


# ---------------------------------------------------------------------------
# Tabular health cards
# ---------------------------------------------------------------------------


def test_table_health_csv_stats_warnings_and_sampling(tmp_path: Path) -> None:
    src = tmp_path / "stats.csv"
    _write_csv(
        src,
        [
            [
                "sample_id",
                "age",
                "score",
                "group",
                "visit_date",
                "empty_col",
                "const",
                "mixed",
            ],
            ["1", "30", "1.5", "A", "2024-01-01", "", "X", "10"],
            ["2", "40", "2.5", "A", "2024-01-02", "", "X", "20"],
            ["3", "50", "3.5", "B", "2024-01-03", "", "X", "<5"],
            ["4", "60", "4.5", "B", "2024-01-04", "", "X", "30"],
        ],
    )
    card = inspect_data_health(src)
    assert card["kind"] == "table"
    assert card["size_bytes"] == src.stat().st_size
    assert card["encoding"] == "utf-8"
    assert card["delimiter"] == ","
    assert card["row_count"] == 4
    assert card["sampled"] is False
    assert card["col_count"] == 8
    assert card["duplicate_rows_sampled"] == 0
    assert card["missing_cells_pct"] == 12.5
    cols = {col["name"]: col for col in card["columns"]}
    assert cols["sample_id"]["inferred_type"] == "integer"
    assert cols["sample_id"]["min"] == 1
    assert cols["sample_id"]["max"] == 4
    assert cols["sample_id"]["median"] == 2.5
    assert cols["age"]["inferred_type"] == "integer"
    assert cols["score"]["inferred_type"] == "numeric"
    assert cols["score"]["min"] == 1.5
    assert cols["score"]["max"] == 4.5
    assert cols["group"]["inferred_type"] == "categorical"
    assert cols["visit_date"]["inferred_type"] == "date"
    assert cols["visit_date"]["min"] is None
    assert cols["empty_col"]["inferred_type"] == "empty"
    assert cols["empty_col"]["missing_pct"] == 100.0
    assert cols["mixed"]["inferred_type"] == "text"
    warnings_blob = "\n".join(card["warnings"])
    assert "constant" in warnings_blob.lower()
    assert "missing" in warnings_blob.lower()
    assert "mixes numeric and string" in warnings_blob.lower()
    assert card["pii"]["risk_level"] == "low"

    dup = tmp_path / "dup.csv"
    _write_csv(
        dup,
        [["a", "b"], ["1", "x"], ["1", "x"], ["2", "y"]],
    )
    assert inspect_data_health(dup)["duplicate_rows_sampled"] == 1

    sampled = inspect_data_health(src, max_rows=2)
    assert sampled["row_count"] == 4
    assert sampled["sampled"] is True
    assert any("first 2" in w for w in sampled["warnings"])
    assert sampled["columns"][0]["unique_count"] == 2


def test_table_health_tsv_and_xlsx_stdlib_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    tsv = tmp_path / "data.tsv"
    tsv.write_text("gene\tvalue\nEGFR\t1\nTP53\t2\n", encoding="utf-8")
    tsv_card = inspect_data_health(tsv)
    assert tsv_card["kind"] == "table"
    assert tsv_card["delimiter"] == "\t"
    assert tsv_card["row_count"] == 2
    assert tsv_card["columns"][1]["inferred_type"] == "integer"
    assert tsv_card["pii"]["risk_level"] == "none"

    xlsx = tmp_path / "clinical.xlsx"
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    shared = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<si><t>姓名</t></si><si><t>年龄</t></si>"
        f"<si><t>{RAW_NAME_1}</t></si><si><t>{RAW_NAME_2}</t></si>"
        "</sst>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c>'
        '<c r="B2"><v>45</v></c></row>'
        '<row r="3"><c r="A3" t="s"><v>3</v></c>'
        '<c r="B3"><v>52</v></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(xlsx, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/sharedStrings.xml", shared)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)

    # Force the pure-stdlib XML path even when openpyxl is installed.
    monkeypatch.setitem(sys.modules, "openpyxl", None)
    card = inspect_data_health(xlsx)
    assert card["kind"] == "table"
    assert card["row_count"] == 2
    assert card["col_count"] == 2
    assert [col["name"] for col in card["columns"]] == ["姓名", "年龄"]
    assert card["columns"][1]["inferred_type"] == "integer"
    assert card["columns"][1]["min"] == 45
    assert card["pii"]["risk_level"] == "high"
    assert RAW_NAME_1 not in json.dumps(card, ensure_ascii=False)
    assert card["pii"]["findings"][0]["sample_masked"] == "张**"

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    keys = tmp_path / "keys"
    out = workspace / "anonymized.csv"
    result = anonymize_tabular_file(xlsx, out, keys)
    assert result["anonymized_columns"] == ["姓名"]
    assert _read_csv(out) == [
        ["姓名", "年龄"],
        ["PAT_0001", "45"],
        ["PAT_0002", "52"],
    ]

    # Malicious XML declarations are rejected before parsing.
    evil = tmp_path / "evil.xlsx"
    with zipfile.ZipFile(evil, "w") as archive:
        archive.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]>'
            "<workbook/>",
        )
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><sheetData><row r="1">'
            '<c r="A1" t="inlineStr"><is><t>x</t></is></c>'
            "</row></sheetData></worksheet>",
        )
    with pytest.raises(ValueError, match="DTD|ENTITY"):
        inspect_data_health(evil)


def test_xlsx_openpyxl_reader_when_installed(tmp_path: Path) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    src = tmp_path / "openpyxl.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["患者姓名", "住院号", "年龄"])
    sheet.append([RAW_NAME_1, RAW_MRN_1, 45])
    sheet.append([RAW_NAME_2, RAW_MRN_2, 52])
    book.save(src)
    card = inspect_data_health(src)
    assert card["kind"] == "table"
    assert card["row_count"] == 2
    assert card["pii"]["risk_level"] == "high"
    assert RAW_NAME_1 not in json.dumps(card, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Bibliography / PDF / matrix / unknown health cards
# ---------------------------------------------------------------------------


def test_bibliography_and_pdf_health_cards(tmp_path: Path) -> None:
    bib = tmp_path / "refs.bib"
    bib.write_text(
        "@article{a1,\n  title={Synthetic study one}\n}\n"
        "@book{b1,\n  title={Synthetic book}\n}\n"
        "@string{journal = {Test}}\n",
        encoding="utf-8",
    )
    bib_card = inspect_data_health(bib)
    assert bib_card["kind"] == "bibliography"
    assert bib_card["entry_count"] == 2
    assert bib_card["entry_types"] == {"article": 1, "book": 1}
    assert bib_card["size_bytes"] == bib.stat().st_size
    assert bib_card["warnings"] == []

    empty_bib = tmp_path / "empty.bib"
    empty_bib.write_text("not bibtex", encoding="utf-8")
    assert inspect_data_health(empty_bib)["entry_count"] == 0
    assert inspect_data_health(empty_bib)["warnings"]

    ris = tmp_path / "refs.ris"
    ris.write_text(
        "TY  - JOUR\nTI  - Synthetic\nER  - \n"
        "TY  - BOOK\nTI  - Synthetic book\nER  - \n",
        encoding="utf-8",
    )
    ris_card = inspect_data_health(ris)
    assert ris_card["kind"] == "bibliography"
    assert ris_card["entry_count"] == 2
    assert ris_card["size_bytes"] == ris.stat().st_size
    assert ris_card["warnings"] == []

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Page /Resources << /Font 1 0 R >> >>\n"
        b"2 0 obj << /Type /Page >>\n"
        b"3 0 obj << /Type /Pages /Count 2 >>\n"
        b"%%EOF\n"
    )
    pdf_card = inspect_data_health(pdf)
    assert pdf_card["kind"] == "pdf"
    assert pdf_card["size_bytes"] == pdf.stat().st_size
    assert pdf_card["page_count"] == 2
    assert pdf_card["page_count_estimate"] == 2
    assert pdf_card["has_text_hint"] is True
    assert isinstance(pdf_card["warnings"], list)

    image_pdf = tmp_path / "scan.pdf"
    image_pdf.write_bytes(
        b"%PDF-1.4\n1 0 obj << /Type /Page /Resources << /XObject 1 0 R >> >>\n%%EOF\n"
    )
    image_card = inspect_data_health(image_pdf)
    assert image_card["page_count"] == 1
    assert image_card["has_text_hint"] is False
    assert any("OCR" in warning for warning in image_card["warnings"])


def test_matrix_and_unknown_health_cards(tmp_path: Path) -> None:
    h5ad = tmp_path / "matrix.h5ad"
    h5ad.write_bytes(b"\x89HDF\r\n\x1a\n" + b"\x00" * 128)
    h5_card = inspect_data_health(h5ad)
    assert h5_card["kind"] == "matrix"
    assert h5_card["size_bytes"] == h5ad.stat().st_size
    assert h5_card["header_valid"] is True
    assert "scanpy" in h5_card["hint_en"]
    assert "scanpy" in h5_card["hint_zh"]
    assert "远端计算" in h5_card["hint_zh"]
    assert "remote compute" in h5_card["hint_en"]

    # Large sparse file: inspection must read only the magic bytes.
    huge = tmp_path / "huge.h5ad"
    with huge.open("w+b") as fh:
        fh.write(b"\x89HDF\r\n\x1a\n")
        fh.truncate(2 * 1024**3)
    huge_card = inspect_data_health(huge)
    assert huge_card["size_bytes"] == 2 * 1024**3
    assert huge_card["header_valid"] is True
    assert any("large" in warning.lower() for warning in huge_card["warnings"])

    bad_h5 = tmp_path / "bad.h5ad"
    bad_h5.write_bytes(b"not hdf5")
    bad_h5_card = inspect_data_health(bad_h5)
    assert bad_h5_card["kind"] == "matrix"
    assert bad_h5_card["header_valid"] is False
    assert bad_h5_card["warnings"]

    rds_gzip = tmp_path / "gzip.rds"
    rds_gzip.write_bytes(gzip.compress(b"synthetic-r-object"))
    rds_gzip_card = inspect_data_health(rds_gzip)
    assert rds_gzip_card["kind"] == "matrix"
    assert rds_gzip_card["header_valid"] is True
    assert "readRDS" in rds_gzip_card["hint_en"]
    assert "readRDS" in rds_gzip_card["hint_zh"]

    rds_plain = tmp_path / "plain.rds"
    rds_plain.write_bytes(b"X\n\x00\x00\x00\x03" + b"\x00" * 32)
    assert inspect_data_health(rds_plain)["header_valid"] is True

    rds_bad = tmp_path / "bad.rds"
    rds_bad.write_bytes(b"not-an-rds")
    rds_bad_card = inspect_data_health(rds_bad)
    assert rds_bad_card["header_valid"] is False
    assert rds_bad_card["warnings"]

    unknown = tmp_path / "notes.xyz"
    unknown.write_text("synthetic", encoding="utf-8")
    unknown_card = inspect_data_health(unknown)
    assert unknown_card["kind"] == "unknown"
    assert unknown_card["size_bytes"] == unknown.stat().st_size
    assert unknown_card["warnings"]


# ---------------------------------------------------------------------------
# Pure stdlib import
# ---------------------------------------------------------------------------


def test_module_imports_under_isolated_stdlib_python() -> None:
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "import openscidesk.preview.data_health as dh\n"
        "assert 'openpyxl' not in sys.modules\n"
        "assert dh.is_valid_prc_id_18('110105198001020011')\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


# ---------------------------------------------------------------------------
# Anonymization must not leak: adversarial tables
# ---------------------------------------------------------------------------


def _anonymize(tmp_path: Path, text: str, **kwargs):
    src = tmp_path / "in.csv"
    src.write_text(text, encoding="utf-8")
    out = tmp_path / "ws" / "out.csv"
    result = anonymize_tabular_file(src, out, tmp_path / "keys", **kwargs)
    return result, out.read_text(encoding="utf-8")


def test_anonymize_finds_pii_that_first_appears_after_the_sampled_rows(
    tmp_path: Path,
) -> None:
    ordinary = "".join(f"{n},stable\n" for n in range(6000))
    result, out = _anonymize(
        tmp_path, f"id,notes\n{ordinary}6000,call {RAW_PHONE_1} or {RAW_EMAIL_1}\n"
    )
    assert RAW_PHONE_1 not in out and RAW_EMAIL_1 not in out
    assert result["anonymized_columns"] == ["notes"]


def test_anonymize_covers_cells_beyond_the_header(tmp_path: Path) -> None:
    ordinary = "".join(f"{n},1\n" for n in range(6000))
    _result, out = _anonymize(tmp_path, f"id,x\n{ordinary}7,1,{RAW_EMAIL_1}\n")
    assert RAW_EMAIL_1 not in out


def test_anonymize_covers_every_column_with_a_repeated_name(tmp_path: Path) -> None:
    text = f"email,email\n{RAW_EMAIL_1},{RAW_EMAIL_2}\n"
    _result, out = _anonymize(tmp_path, text, columns=["email"])
    assert RAW_EMAIL_1 not in out and RAW_EMAIL_2 not in out


def test_explicit_columns_report_the_pii_they_leave_behind(tmp_path: Path) -> None:
    result, out = _anonymize(
        tmp_path, f"name,phone,age\nJohn Smith,{RAW_PHONE_1},41\n", columns=["name"]
    )
    assert RAW_PHONE_1 in out  # the caller asked for exactly one column ...
    assert result["remaining_pii_columns"] == ["phone"]  # ... and is told so


def test_headerless_table_is_refused_and_never_echoed(tmp_path: Path) -> None:
    text = f"{RAW_PHONE_1},{RAW_EMAIL_1}\n{RAW_PHONE_2},{RAW_EMAIL_2}\n"
    with pytest.raises(ValueError, match="header row"):
        _anonymize(tmp_path, text)
    for report in (
        scan_file_pii(tmp_path / "in.csv"),
        inspect_data_health(tmp_path / "in.csv"),
    ):
        blob = json.dumps(report)
        assert RAW_PHONE_1 not in blob and RAW_EMAIL_1 not in blob
        assert "column_1" in blob


@pytest.mark.parametrize(
    "cell",
    [
        f"{RAW_EMAIL_1}, John Smith, MRN 123456",
        f"John Smith, {RAW_EMAIL_1}",
        f"call {RAW_PHONE_1}, John Smith",
        f"John Smith {RAW_PHONE_1} ward Smith",
    ],
)
def test_masked_free_text_reveals_nothing_around_the_match(
    tmp_path: Path, cell: str
) -> None:
    path = tmp_path / "in.csv"
    _write_csv(path, [["contact"], [f'"{cell}"']])
    sample = scan_file_pii(path)["findings"][0]["sample_masked"]
    for secret in ("Smith", "mith", "John", "MRN", "123456", RAW_PHONE_1, RAW_EMAIL_1):
        assert secret not in sample


def test_direct_identifiers_in_common_formats_are_found(tmp_path: Path) -> None:
    row = ["John", "Smith", "123-45-6789", "138 1234 5678", "(555) 234-5678", f"ID {ID_1} ok"]
    header = ["first_name", "last_name", "govt", "a", "b", "note"]
    result, out = _anonymize(tmp_path, ",".join(header) + "\n" + ",".join(row) + "\n")
    assert result["anonymized_columns"] == header
    assert not any(value in out for value in row)


def test_measurements_are_not_mistaken_for_identifiers(tmp_path: Path) -> None:
    text = (
        "sample,mrna_expression,pre_mRNA,mobile_phase,immobile_fraction,phoneme,p_value,reads\n"
        "s1,3.25,1.5,acetonitrile,0.25,ah,0.13812345678,13812345678.5\n"
    )
    result, out = _anonymize(tmp_path, text)
    assert result["anonymized_columns"] == []
    assert out == text


@pytest.mark.parametrize("header", ["MRN", "patient_mrn", "MRNumber", "mrn_admission", "mobile_no", "Mobile"])
def test_real_identifier_headers_are_still_recognised(tmp_path: Path, header: str) -> None:
    result, _out = _anonymize(tmp_path, f"{header}\nX99\n")
    assert result["anonymized_columns"] == [header]


def test_mapping_of_another_copy_is_never_overwritten(tmp_path: Path) -> None:
    keys = tmp_path / "keys"
    results = {}
    for folder, email in (("a", RAW_EMAIL_1), ("b", RAW_EMAIL_2)):
        src = tmp_path / folder / "data.csv"
        src.parent.mkdir()
        _write_csv(src, [["email"], [email]])
        out = tmp_path / "ws" / folder / "data_anonymized.csv"
        results[email] = anonymize_tabular_file(src, out, keys)

    assert len({item["mapping_path"] for item in results.values()}) == 2
    for number, (email, result) in enumerate(results.items()):
        restored = tmp_path / f"restored{number}.csv"
        deanonymize_table(result["out_path"], result["mapping_path"], restored)
        assert _read_csv(restored) == [["email"], [email]]
        if os.name == "posix":
            assert stat.S_IMODE(Path(result["mapping_path"]).stat().st_mode) == 0o600

    # Repeating an identical run reuses its mapping instead of piling up keys.
    src = tmp_path / "b" / "data.csv"
    again = anonymize_tabular_file(src, results[RAW_EMAIL_2]["out_path"], keys)
    assert again["mapping_path"] == results[RAW_EMAIL_2]["mapping_path"]
    assert len(list(keys.iterdir())) == 2


def test_health_card_says_when_rows_were_not_checked_for_pii(tmp_path: Path) -> None:
    path = tmp_path / "in.csv"
    _write_csv(path, [["note"], *([["ok"]] * 30), [RAW_PHONE_1]])
    report = inspect_data_health(path, max_rows=10)
    assert any("only the first 10 of 31 rows" in item for item in report["warnings"])


# ---------------------------------------------------------------------------
# Hostile and legacy input files
# ---------------------------------------------------------------------------


def _xlsx(path: Path, part: bytes, name: str = "xl/worksheets/sheet1.xml") -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, part)
    return path


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("name", ["xl/worksheets/sheet1.xml", "xl/worksheets/sheet1.dat"])
def test_xlsx_dtd_is_rejected_in_every_encoding(
    tmp_path: Path, encoding: str, name: str
) -> None:
    declared = "UTF-16" if "16" in encoding else "UTF-8"
    text = (
        f'<?xml version="1.0" encoding="{declared}"?>'
        '<!DOCTYPE w [<!ENTITY a "boom">]><worksheet><sheetData><row>'
        '<c t="inlineStr"><is><t>&a;</t></is></c></row></sheetData></worksheet>'
    )
    path = _xlsx(tmp_path / "x.xlsx", text.encode(encoding), name)
    with pytest.raises(ValueError, match="DTD"):
        scan_file_pii(path)


def test_xlsx_unusual_xml_encoding_is_rejected(tmp_path: Path) -> None:
    part = b'<?xml version="1.0" encoding="cp037"?>' + "<worksheet/>".encode("cp037")
    with pytest.raises(ValueError, match="encoding"):
        scan_file_pii(_xlsx(tmp_path / "x.xlsx", part))


def test_xlsx_column_reference_cannot_allocate_an_unbounded_row(tmp_path: Path) -> None:
    sheet = '<worksheet><sheetData><row><c r="{}1"><v>1</v></c></row></sheetData></worksheet>'
    path = _xlsx(tmp_path / "x.xlsx", sheet.format("ZZZZZZZ").encode())
    with pytest.raises(ValueError, match="out of range"):
        scan_file_pii(path)
    last = _xlsx(tmp_path / "last.xlsx", sheet.format("XFD").encode())
    assert inspect_data_health(last)["col_count"] == 16_384


@pytest.mark.parametrize("prefix", [0, 70_000, 2_100_001])
def test_legacy_encoding_is_detected_wherever_it_starts(
    tmp_path: Path, prefix: int
) -> None:
    # \u4e2d\u6587 is a two-character word; the escape keeps this file ASCII.
    path = tmp_path / "gb.csv"
    path.write_bytes(b"note\n" + b"a\n" * (prefix // 2) + "\u4e2d\u6587\n".encode("gb18030"))
    assert inspect_data_health(path)["encoding"] == "gb18030"


def test_multibyte_character_across_the_read_boundary_is_not_an_error(
    tmp_path: Path,
) -> None:
    path = tmp_path / "utf8.csv"
    for shift in range(3):
        path.write_bytes(b"n\n" + b"a" * ((1 << 20) - 3 - shift) + "\u4e2d\n".encode())
        assert dh._detect_csv_format(path)[0] == "utf-8"


def test_oversized_csv_field_is_a_controlled_error(tmp_path: Path) -> None:
    path = tmp_path / "big.csv"
    path.write_text("a\n" + "x" * 200_000 + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Unable to parse"):
        scan_file_pii(path)


def test_long_sequence_cells_are_scanned_in_linear_time() -> None:
    started = time.perf_counter()
    assert dh._cell_categories("ACGT" * 250_000) == set()
    assert dh._cell_categories("A" * 100_000 + " a.b@c.org") == {"email"}
    assert time.perf_counter() - started < 5


def test_pii_mappings_and_deanonymize_routes_round_trip(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from openai4s.store import Store
    from openscidesk.preview import routes as preview_routes

    data_dir = tmp_path / "data"
    ws = tmp_path / "ws"
    ws.mkdir()
    src = ws / "patients.csv"
    _write_csv(src, _clinical_rows())

    store = Store(data_dir / "openai4s.db")
    try:
        pid = store.create_project(name="Clinical")["project_id"]
        sid = store.new_frame(kind="turn", name="S1", project_id=pid)
        cfg = SimpleNamespace(data_dir=data_dir)
        runner = SimpleNamespace(active_workspace_for=lambda _sid: ws)

        class _Handler:
            def __init__(self, body=None, identity=None):
                self._req = body
                self._team_identity = identity
                self.status = None
                self.payload = None

            def _body(self):
                return self._req

            def _json(self, payload, status):
                self.payload = payload
                self.status = status

        # 1. Anonymize
        h1 = _Handler({"session_id": sid, "path": "patients.csv"})
        assert preview_routes.handle(h1, "POST", "/anonymize", {}, cfg, store, runner)
        assert h1.status == 200
        anon_name = h1.payload["out_path"]
        assert RAW_NAME_1 not in (ws / anon_name).read_text(encoding="utf-8")

        # 2. List mappings (metadata only, raw PII values must never leak)
        h2 = _Handler()
        assert preview_routes.handle(h2, "GET", "/pii-mappings", {"session_id": [sid]}, cfg, store, runner)
        assert h2.status == 200
        blob = json.dumps(h2.payload, ensure_ascii=False)
        assert RAW_NAME_1 not in blob and RAW_PHONE_1 not in blob
        assert len(h2.payload["mappings"]) == 1
        mapping_name = h2.payload["mappings"][0]["mapping_filename"]
        assert "values" not in h2.payload["mappings"][0]

        # 3. Deanonymize round-trip
        h3 = _Handler({"session_id": sid, "path": anon_name, "mapping_filename": mapping_name})
        assert preview_routes.handle(h3, "POST", "/deanonymize", {}, cfg, store, runner)
        assert h3.status == 200
        assert h3.payload["restored_values"] > 0
        restored_path = ws / h3.payload["out_path"]
        assert _read_csv(restored_path) == _clinical_rows()

        # 4. Path traversal & mapping escape refused
        h4 = _Handler({"session_id": sid, "path": "../outside.csv", "mapping_filename": mapping_name})
        assert preview_routes.handle(h4, "POST", "/deanonymize", {}, cfg, store, runner)
        assert h4.status == 404

        h5 = _Handler({"session_id": sid, "path": anon_name, "mapping_filename": "../evil.mapping.json"})
        assert preview_routes.handle(h5, "POST", "/deanonymize", {}, cfg, store, runner)
        assert h5.status == 400
    finally:
        store.close()
