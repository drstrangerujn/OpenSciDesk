"""Adversarial security and boundary tests for the seven v0.6.0 modules.

All secrets, names, and IP addresses in this module are synthetic.  The only
IP literal used is the RFC 5737 documentation address ``203.0.113.10``.
"""

from __future__ import annotations

import binascii
import copy
import csv
import hashlib
import json
import re
import sqlite3
import struct
import subprocess
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from openscidesk import env_doctor, lab_profile, usage_stats
from openscidesk.compute import mirror_presets, ssh_bootstrap
from openscidesk.documents import deliverable_bundle as bundle
from openscidesk.preview import data_health as dh

FAKE_IP = "203.0.113.10"
FAKE_SK = "sk-test-short"
FAKE_BEARER = "Bearer FAKE-TOKEN-0000"
FAKE_PEM = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"

_CONSERVATIVE_PNG = {
    "width_px": None,
    "height_px": None,
    "dpi_x": None,
    "dpi_y": None,
    "dpi": None,
    "is_print_ready": False,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_csv(path: Path, rows: list[list[str]], *, encoding: str = "utf-8") -> None:
    with path.open("w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)


def _read_csv(path: Path) -> list[list[str]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.reader(handle))


def _write_zip(path: Path, entries: dict[str, bytes | str]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = binascii.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(
    path: Path, *, width: int = 120, height: int = 80, dpi: float | None = None
) -> Path:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    parts = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if dpi is not None:
        ppm = int(round(dpi / 0.0254))
        parts.append(_png_chunk(b"pHYs", struct.pack(">IIB", ppm, ppm, 1)))
    parts.append(_png_chunk(b"IEND", b""))
    path.write_bytes(b"".join(parts))
    return path


def _docx_xml(path: Path) -> tuple[str, ET.Element, list[str]]:
    with zipfile.ZipFile(path) as archive:
        raw = archive.read("word/document.xml").decode("utf-8")
    root = ET.fromstring(raw)
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    texts = [node.text or "" for node in root.iter(f"{w}t")]
    return raw, root, texts


# ---------------------------------------------------------------------------
# 1. preview/data_health.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml_payload",
    [
        (
            '<?xml version="1.0"?>'
            '<!DOCTYPE workbook [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            "<workbook/>"
        ),
        (
            '<?xml version="1.0"?>'
            '<!DOCTYPE sheet [<!entity lol "lol">]>'
            "<worksheet/>"
        ),
    ],
    ids=["doctype-with-entity", "lowercase-entity"],
)
def test_xlsx_rejects_xml_dtd_and_entity_declarations(
    tmp_path: Path, xml_payload: str
) -> None:
    workbook = tmp_path / "evil.xlsx"
    _write_zip(workbook, {"xl/workbook.xml": xml_payload})

    for fn in (dh.inspect_data_health, dh.scan_file_pii):
        with pytest.raises(ValueError, match="DTD/ENTITY"):
            fn(workbook)


def test_xlsx_rejects_zip_bomb_entry_and_excessive_entry_count(tmp_path: Path) -> None:
    bomb = tmp_path / "bomb.xlsx"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", b"0" * (33 * 1024 * 1024))

    # Highly compressed in storage, above the 32 MiB per-XML-part limit expanded.
    assert bomb.stat().st_size < 2 * 1024 * 1024
    with pytest.raises(ValueError, match="safety limit"):
        dh.inspect_data_health(bomb)

    too_many = tmp_path / "too_many.xlsx"
    with zipfile.ZipFile(too_many, "w", zipfile.ZIP_DEFLATED) as archive:
        for index in range(2049):
            archive.writestr(f"padding/{index}.bin", b"")
    with pytest.raises(ValueError, match="too many entries"):
        dh.scan_file_pii(too_many)


def test_anonymize_and_deanonymize_refuse_traversal_symlinks_and_mapping_escape(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    keys = tmp_path / "keys"
    source = workspace / "src.csv"
    _write_csv(source, [["姓名", "年龄"], ["张甲乙", "30"]])
    source_bytes = source.read_bytes()

    # `..` traversal and a symlink both resolving back to the source must fail.
    with pytest.raises(ValueError, match="overwrite the source"):
        dh.anonymize_tabular_file(source, workspace / "nested" / ".." / source.name, keys)
    alias = workspace / "alias.csv"
    alias.symlink_to(source)
    with pytest.raises(ValueError, match="overwrite the source"):
        dh.anonymize_tabular_file(source, alias, keys)

    inside_keys = workspace / "inside_keys"
    inside_keys.mkdir()
    keys_link = tmp_path / "keys_link"
    keys_link.symlink_to(inside_keys)
    for bad_mapping_dir in (workspace / "nested" / "..", workspace, keys_link):
        with pytest.raises(ValueError, match="mapping_dir"):
            dh.anonymize_tabular_file(source, workspace / "out.csv", bad_mapping_dir)

    assert not (workspace / "out.csv").exists()
    assert source.read_bytes() == source_bytes

    anonymized = workspace / "anon.csv"
    result = dh.anonymize_tabular_file(source, anonymized, keys)
    anonymized_bytes = anonymized.read_bytes()
    mapping_path = result["mapping_path"]

    with pytest.raises(ValueError, match="overwrite the source"):
        dh.deanonymize_table(
            anonymized, mapping_path, workspace / "nested" / ".." / "anon.csv"
        )
    restore_link = tmp_path / "restore_link.csv"
    restore_link.symlink_to(anonymized)
    with pytest.raises(ValueError, match="overwrite the source"):
        dh.deanonymize_table(anonymized, mapping_path, restore_link)
    assert anonymized.read_bytes() == anonymized_bytes


def test_malformed_utf8_and_gb18030_bytes_handled_cleanly(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.csv"
    invalid.write_bytes(b"\xff\xfe\xfa\xfb\xfc\n")
    for fn in (dh.scan_file_pii, dh.inspect_data_health):
        with pytest.raises(ValueError, match="UTF-8 or GB18030"):
            fn(invalid)

    gbk = tmp_path / "gbk.csv"
    gbk.write_bytes("姓名,年龄\n张甲乙,30\n".encode("gb18030"))
    card = dh.inspect_data_health(gbk)
    assert card["encoding"] == "gb18030"
    assert any("GB18030" in warning for warning in card["warnings"])
    assert card["pii"]["risk_level"] == "high"
    assert dh.scan_file_pii(gbk)["risk_level"] == "high"


@pytest.mark.parametrize(
    "name,payload",
    [
        ("truncated-gb18030-tail", b"name,note\n" + "张".encode("gb18030")[:-1]),
        (
            "utf8-error-after-detection-sample",
            b"name,note\n" + b"a" * 70000 + b"\xff\n",
        ),
    ],
    ids=["truncated-gb18030-tail", "utf8-error-after-detection-sample"],
)
def test_malformed_bytes_beyond_detection_sample_raise_controlled_error(
    tmp_path: Path, name: str, payload: bytes
) -> None:
    path = tmp_path / f"{name}.csv"
    path.write_bytes(payload)
    for fn in (dh.inspect_data_health, dh.scan_file_pii):
        with pytest.raises(ValueError, match="UTF-8 or GB18030"):
            fn(path)


def test_empty_and_single_column_csv_handling(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    keys = tmp_path / "keys"

    empty = tmp_path / "empty.csv"
    empty.write_bytes(b"")
    card = dh.inspect_data_health(empty)
    assert card["kind"] == "table"
    assert card["row_count"] == 0
    assert card["col_count"] == 0
    assert card["columns"] == []
    assert card["pii"]["risk_level"] == "none"
    assert dh.scan_file_pii(empty)["has_pii"] is False

    empty_anon = workspace / "empty_anon.csv"
    empty_result = dh.anonymize_tabular_file(empty, empty_anon, keys)
    assert empty_result["row_count"] == 0
    assert empty_result["anonymized_columns"] == []
    empty_restored = dh.deanonymize_table(
        empty_anon, empty_result["mapping_path"], tmp_path / "empty_restored.csv"
    )
    assert empty_restored["row_count"] == 0

    single = tmp_path / "single.csv"
    single.write_text("姓名\n张甲乙\n李四\n", encoding="utf-8")
    single_card = dh.inspect_data_health(single)
    assert single_card["col_count"] == 1
    assert single_card["row_count"] == 2
    assert single_card["pii"]["risk_level"] == "high"

    scan = dh.scan_file_pii(single)
    assert scan["findings"][0]["column"] == "姓名"
    assert "张甲乙" not in json.dumps(scan, ensure_ascii=False)

    single_anon = workspace / "single_anon.csv"
    single_result = dh.anonymize_tabular_file(single, single_anon, keys)
    assert single_result["anonymized_columns"] == ["姓名"]
    assert single_result["row_count"] == 2
    assert single_result["unique_values_mapped"] == 2
    assert _read_csv(single_anon) == [["姓名"], ["PAT_0001"], ["PAT_0002"]]

    single_restored = tmp_path / "single_restored.csv"
    restored = dh.deanonymize_table(
        single_anon, single_result["mapping_path"], single_restored
    )
    assert restored["restored_values"] == 2
    assert _read_csv(single_restored) == [["姓名"], ["张甲乙"], ["李四"]]


@pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(),
    reason="requires Linux /proc/self/fd descriptor paths",
)
def test_descriptor_backed_inspection_uses_explicit_filename(tmp_path: Path) -> None:
    cohort = tmp_path / "cohort.csv"
    _write_csv(cohort, [["sample", "value"], ["S1", "10"], ["S2", "20"]])
    with cohort.open("rb") as handle:
        fd_path = Path(f"/proc/self/fd/{handle.fileno()}")
        assert fd_path.suffix == ""
        card = dh.inspect_data_health(fd_path, filename="cohort.csv")
    assert card["kind"] == "table"
    assert card["encoding"] == "utf-8"
    assert [column["name"] for column in card["columns"]] == ["sample", "value"]
    assert card["row_count"] == 2
    assert card["col_count"] == 2

    matrix = tmp_path / "matrix.h5ad"
    matrix.write_bytes(b"\x89HDF\r\n\x1a\n" + b"\x00" * 64)
    with matrix.open("rb") as handle:
        fd_path = Path(f"/proc/self/fd/{handle.fileno()}")
        assert fd_path.suffix == ""
        matrix_card = dh.inspect_data_health(fd_path, filename="matrix.h5ad")
    assert matrix_card["kind"] == "matrix"
    assert matrix_card["format"] == "h5ad"
    assert matrix_card["header_valid"] is True
    assert matrix_card["magic_ok"] is True
    assert matrix_card["warnings"] == []


# ---------------------------------------------------------------------------
# 2. documents/deliverable_bundle.py
# ---------------------------------------------------------------------------


def test_deliverable_bundle_rejects_symlink_and_traversal_escapes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _make_png(workspace / "inside.png")
    _write_csv(workspace / "inside.csv", [["a", "b"], ["1", "2"]])

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    _make_png(outside_dir / "outside.png")
    _write_csv(outside_dir / "outside.csv", [["a"], ["x"]])
    (workspace / "escape.png").symlink_to(outside_dir / "outside.png")
    (workspace / "escape.csv").symlink_to(outside_dir / "outside.csv")
    (workspace / "escape_dir").symlink_to(outside_dir)

    out = tmp_path / "should_not_exist"
    bad_files = [
        ["../outside/outside.png"],
        [str(outside_dir / "outside.png")],
        ["escape.png"],
        ["escape_dir/outside.png"],
        ["nested/../inside.png"],
        ["inside.png\x00.png"],
        ["..\\outside\\outside.csv"],
    ]
    for files in bad_files:
        with pytest.raises(ValueError):
            bundle.export_deliverable_bundle(workspace, out, files=files)

    bad_tables = [
        ["../outside/outside.csv"],
        [str(outside_dir / "outside.csv")],
        ["escape.csv"],
        ["escape_dir/outside.csv"],
        ["inside.png"],
    ]
    for tables in bad_tables:
        with pytest.raises(ValueError):
            bundle.export_deliverable_bundle(
                workspace, out, files=[], table_csv_paths=tables
            )

    assert not out.exists()
    assert not (tmp_path / "should_not_exist.zip").exists()

    ok_out = tmp_path / "ok_bundle"
    result = bundle.export_deliverable_bundle(
        workspace, ok_out, files=["inside.png"]
    )
    assert result["zip_path"] is not None
    assert (ok_out / "01_figures" / "inside.png").is_file()
    assert all("escape" not in path.as_posix() for path in ok_out.rglob("*"))


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x89PNG\r\n\x1a\n",
        b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + b"short",
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I4s", 0xFFFFFFFF, b"IHDR") + b"tiny",
        b"GIF89a not a png",
    ],
    ids=["empty", "signature-only", "short-ihdr", "huge-length", "non-png"],
)
def test_inspect_png_dpi_corrupt_or_truncated_headers_safe(
    tmp_path: Path, payload: bytes
) -> None:
    path = tmp_path / "bad.png"
    path.write_bytes(payload)
    assert bundle.inspect_png_dpi(path) == _CONSERVATIVE_PNG
    assert bundle.inspect_png_dpi(tmp_path / "missing.png") == _CONSERVATIVE_PNG
    assert bundle.inspect_png_dpi(tmp_path) == _CONSERVATIVE_PNG


def test_deliverable_bundle_handles_corrupt_png_with_warning(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    corrupted = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + b"x"
    (workspace / "bad.png").write_bytes(corrupted)

    out = tmp_path / "bundle"
    result = bundle.export_deliverable_bundle(workspace, out)
    assert "PNG DPI unknown (<300 DPI): bad.png" in result["warnings"]
    assert "PNG has no vector sibling (.pdf/.svg): bad.png" in result["warnings"]
    copied = out / "01_figures" / "bad.png"
    assert copied.read_bytes() == corrupted
    manifest = json.loads((out / "MANIFEST.json").read_text(encoding="utf-8"))
    assert any(
        entry["rel_path"] == "01_figures/bad.png" for entry in manifest["files"]
    )


def test_three_line_docx_escapes_xml_special_characters(tmp_path: Path) -> None:
    headers = ["<header>", "A&B", 'quote"x', "apos'y"]
    special_cell = "<script>alert(\"x\") & 'y'</script>"
    rows = [
        [special_cell, "]]>", "5 < 6 > 4 & ok", "ctrl\x00\x0btext"],
        ["&amp;", "a > b", '"d"', "'s'"],
    ]
    title = "Title <t> & \"q\" 'a'"
    footnote = "Note <f> & 'g'"
    out = tmp_path / "table.docx"
    bundle.write_three_line_table_docx(
        headers, rows, out, title=title, footnote=footnote
    )

    raw, _root, texts = _docx_xml(out)
    assert "<script>" not in raw
    assert "&lt;script&gt;" in raw
    assert "&amp;" in raw
    assert "&gt;" in raw
    assert "]]>" not in raw
    assert "]]&gt;" in raw
    for expected in (
        title,
        footnote,
        special_cell,
        "]]>",
        "5 < 6 > 4 & ok",
        "ctrltext",
        "&amp;",
        "a > b",
        '"d"',
        "'s'",
        "<header>",
        "A&B",
        'quote"x',
        "apos'y",
    ):
        assert expected in texts, expected


def test_deliverable_bundle_truncates_over_200_rows_with_marker(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    table = workspace / "big.csv"
    with table.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "value"])
        for index in range(1, 251):
            writer.writerow([f"row-{index}", str(index)])

    out = tmp_path / "bundle"
    result = bundle.export_deliverable_bundle(
        workspace, out, files=[], table_csv_paths=["big.csv"], make_zip=True
    )
    assert "Table truncated to first 200 rows: big.csv" in result["warnings"]
    manifest = json.loads((out / "MANIFEST.json").read_text(encoding="utf-8"))
    assert "Table truncated to first 200 rows: big.csv" in manifest["warnings"]

    docx = out / "02_tables" / "big_three_line.docx"
    assert docx.is_file()
    _raw, root, texts = _docx_xml(docx)
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    assert len(list(root.iter(f"{w}tr"))) == 201
    assert any(bundle._TOO_MANY_ROWS_NOTE in text for text in texts)
    assert any(
        f"Source: big.csv. {bundle._TOO_MANY_ROWS_NOTE}" in text for text in texts
    )
    assert "row-200" in texts
    assert "row-201" not in texts
    assert "row-250" not in texts


def test_empty_workspace_export_produces_valid_manifest(tmp_path: Path) -> None:
    workspace = tmp_path / "empty_workspace"
    workspace.mkdir()
    out = tmp_path / "empty_bundle"

    result = bundle.export_deliverable_bundle(
        workspace, out, title="Empty Workspace"
    )
    assert result["warnings"] == []
    assert result["file_count"] == 1

    manifest_path = Path(result["manifest_path"])
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["title"] == "Empty Workspace"
    assert manifest["warnings"] == []
    assert manifest["methods_detected"]["packages"] == []
    assert manifest["methods_detected"]["tests"] == []
    assert manifest["methods_detected"]["languages"] == []
    assert [entry["rel_path"] for entry in manifest["files"]] == [
        "03_methods/STATISTICAL_METHODS_DRAFT.md"
    ]
    methods_file = out / "03_methods" / "STATISTICAL_METHODS_DRAFT.md"
    methods_bytes = methods_file.read_bytes()
    entry = manifest["files"][0]
    assert entry["size_bytes"] == len(methods_bytes)
    assert entry["sha256"] == hashlib.sha256(methods_bytes).hexdigest()

    zip_path = Path(result["zip_path"])
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as archive:
        assert set(archive.namelist()) == {
            "MANIFEST.json",
            "03_methods/STATISTICAL_METHODS_DRAFT.md",
        }
        assert json.loads(archive.read("MANIFEST.json")) == manifest


# ---------------------------------------------------------------------------
# 3. usage_stats.py
# ---------------------------------------------------------------------------


def test_usage_sql_injection_strings_are_stored_and_queried_safely(
    tmp_path: Path,
) -> None:
    injection_session = "'); DROP TABLE osd_usage_events; --"
    injection_model = "gpt-4o'; DELETE FROM osd_usage_events; --"
    injection_role = "author' OR '1'='1"
    fixed_now = 1_800_000_000_000

    with usage_stats.UsageTracker(tmp_path / "usage") as tracker:
        first = tracker.record(
            session_id=injection_session,
            model=injection_model,
            role=injection_role,
            input_tokens=100,
            cached_tokens=10,
            output_tokens=50,
            ts_ms=fixed_now,
        )
        assert first["recorded"] is True
        second = tracker.record(
            session_id="normal-session",
            model="gpt-4o-mini",
            role="reviewer",
            input_tokens=10,
            output_tokens=5,
            ts_ms=fixed_now,
        )
        assert second["recorded"] is True

        summary = tracker.session_summary(injection_session)
        assert summary["session_id"] == injection_session
        assert summary["event_count"] == 1
        assert summary["total_tokens"] == 150
        assert set(summary["by_model"]) == {injection_model}
        assert set(summary["by_role"]) == {injection_role}

        no_leak = tracker.session_summary("' OR '1'='1")
        assert no_leak["event_count"] == 0
        assert no_leak["total_tokens"] == 0

        aggregate = tracker.aggregate_summary(window="month", now_ms=fixed_now)
        assert aggregate["event_count"] == 2
        assert aggregate["total_tokens"] == 165
        assert injection_model in aggregate["by_model"]
        assert injection_role in aggregate["by_role"]

        connection = sqlite3.connect(tracker.db_path)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM osd_usage_events"
            ).fetchone()[0]
        finally:
            connection.close()
        assert count == 2


def test_usage_malformed_token_counts_are_clamped_and_sanitized(
    tmp_path: Path,
) -> None:
    usages = [
        None,
        [],
        "bad",
        123,
        {},
        {"prompt_tokens": -1, "completion_tokens": -2},
        {"prompt_tokens": float("nan"), "completion_tokens": float("inf")},
        {"prompt_tokens": True, "completion_tokens": False, "cached_tokens": True},
        {
            "prompt_tokens": "abc",
            "cached_tokens": float("-inf"),
            "completion_tokens": {"bad": 1},
        },
        {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": float("nan")}},
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "prompt_tokens_details": {"cached_tokens": 500},
        },
    ]
    normalized = [usage_stats.extract_token_counts(item) for item in usages]
    for result in normalized:
        assert set(result) == {
            "input_tokens",
            "cached_tokens",
            "output_tokens",
            "total_tokens",
        }
        assert all(
            isinstance(value, int)
            and not isinstance(value, bool)
            and value >= 0
            for value in result.values()
        )
        assert result["cached_tokens"] <= result["input_tokens"]
        assert (
            result["total_tokens"]
            == result["input_tokens"] + result["output_tokens"]
        )
    assert normalized[-1] == {
        "input_tokens": 100,
        "cached_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
    }

    with usage_stats.UsageTracker(tmp_path / "usage") as tracker:
        zero = tracker.record(
            session_id="s",
            model="gpt-4o",
            input_tokens=-10,
            cached_tokens=True,
            output_tokens=float("nan"),
        )
        assert zero["recorded"] is False
        assert zero["input_tokens"] == 0
        assert zero["cached_tokens"] == 0
        assert zero["output_tokens"] == 0
        assert zero["total_tokens"] == 0

        weird = tracker.record(
            session_id="s",
            model="gpt-4o",
            input_tokens={"bad": 1},
            output_tokens=[999],
        )
        assert weird["recorded"] is False

        clamped = tracker.record(
            session_id="s",
            model="gpt-4o",
            input_tokens=100,
            cached_tokens=250,
            output_tokens=-5,
        )
        assert clamped["recorded"] is True
        assert (
            clamped["input_tokens"],
            clamped["cached_tokens"],
            clamped["output_tokens"],
            clamped["total_tokens"],
        ) == (100, 100, 0, 100)

        string_usage = tracker.record(
            session_id="s",
            model="gpt-4o",
            usage={
                "prompt_tokens": float("inf"),
                "completion_tokens": float("nan"),
            },
            output_tokens="7",
        )
        assert string_usage["recorded"] is True
        assert (
            string_usage["input_tokens"],
            string_usage["cached_tokens"],
            string_usage["output_tokens"],
            string_usage["total_tokens"],
        ) == (0, 0, 7, 7)

        summary = tracker.session_summary("s")
        assert summary["event_count"] == 2
        assert summary["input_tokens"] == 100
        assert summary["cached_tokens"] == 100
        assert summary["output_tokens"] == 7
        assert summary["total_tokens"] == 107


def test_usage_concurrent_record_and_aggregate_summary_consistent(
    tmp_path: Path,
) -> None:
    fixed_now = 1_800_000_000_000
    writer_count = 6
    per_writer = 25
    reader_count = 3
    reads_per_reader = 30

    def writer(tracker: usage_stats.UsageTracker, index: int) -> None:
        for _ in range(per_writer):
            recorded = tracker.record(
                session_id=f"session-{index}",
                model="gpt-4o-mini",
                role="author",
                input_tokens=10,
                cached_tokens=2,
                output_tokens=5,
                ts_ms=fixed_now,
            )
            assert recorded["recorded"] is True

    def reader(tracker: usage_stats.UsageTracker) -> int:
        last_count = 0
        for _ in range(reads_per_reader):
            snapshot = tracker.aggregate_summary(
                window="month", now_ms=fixed_now
            )
            assert snapshot["total_tokens"] == (
                snapshot["input_tokens"] + snapshot["output_tokens"]
            )
            assert snapshot["total_tokens"] % 15 == 0
            assert snapshot["event_count"] == snapshot["total_tokens"] // 15
            assert snapshot["event_count"] >= last_count
            last_count = snapshot["event_count"]
        return last_count

    with usage_stats.UsageTracker(tmp_path / "usage") as tracker:
        with ThreadPoolExecutor(
            max_workers=writer_count + reader_count
        ) as executor:
            futures = [
                executor.submit(writer, tracker, index)
                for index in range(writer_count)
            ]
            futures.extend(
                executor.submit(reader, tracker) for _ in range(reader_count)
            )
            for future in futures:
                future.result()

        final = tracker.aggregate_summary(window="month", now_ms=fixed_now)
        expected_events = writer_count * per_writer
        assert final["event_count"] == expected_events
        assert final["total_tokens"] == expected_events * 15
        assert final["input_tokens"] == expected_events * 10
        assert final["cached_tokens"] == expected_events * 2
        assert final["output_tokens"] == expected_events * 5
        assert final["by_model"]["gpt-4o-mini"]["event_count"] == expected_events


def test_usage_unpriced_modes_and_unknown_models_return_none_cost(
    tmp_path: Path,
) -> None:
    fixed_now = 1_800_000_000_000
    modes = ("chatgpt_web", "local", "subscription")
    for mode in modes:
        assert (
            usage_stats.estimate_cost_usd(
                "gpt-4o", 1_000_000, 0, 1_000_000, billing_mode=mode
            )
            is None
        )
        assert (
            usage_stats.estimate_cost_usd(
                "claude-sonnet", 1_000_000, 0, 1_000_000, billing_mode=mode
            )
            is None
        )
    assert (
        usage_stats.estimate_cost_usd("unknown-model-xyz", 1_000_000, 0, 1_000_000)
        is None
    )
    assert usage_stats.estimate_cost_usd("", 100, 0, 100) is None
    assert usage_stats.estimate_cost_usd(None, 100, 0, 100) is None

    with usage_stats.UsageTracker(tmp_path / "usage") as tracker:
        for mode in modes:
            tracker.record(
                session_id=mode,
                model="gpt-4o",
                billing_mode=mode,
                input_tokens=100,
                output_tokens=50,
                ts_ms=fixed_now,
            )
        tracker.record(
            session_id="unknown-model",
            model="mystery-model",
            billing_mode="api_key",
            input_tokens=200,
            output_tokens=100,
            ts_ms=fixed_now,
        )
        summary = tracker.aggregate_summary(window="month", now_ms=fixed_now)
        assert summary["estimated_cost_usd"] is None
        assert summary["unpriced_tokens"] == 750
        assert summary["total_tokens"] == 750
        for mode in modes:
            bucket = summary["by_billing_mode"][mode]
            assert bucket["estimated_cost_usd"] is None
            assert bucket["unpriced_tokens"] == 150
        assert summary["by_model"]["gpt-4o"]["estimated_cost_usd"] is None
        assert (
            summary["by_model"]["mystery-model"]["estimated_cost_usd"] is None
        )
        assert (
            summary["by_billing_mode"]["api_key"]["estimated_cost_usd"] is None
        )
        assert summary["daily_series"]
        assert all(
            day["estimated_cost_usd"] is None for day in summary["daily_series"]
        )


# ---------------------------------------------------------------------------
# 4. lab_profile.py
# ---------------------------------------------------------------------------


def _deep_secret_tree(levels: int = 12) -> dict:
    node: dict = {
        "leaf": "keep-me",
        "api_key": FAKE_SK,
        "bearer_note": FAKE_BEARER,
        "pem_note": FAKE_PEM,
        "location_text": f"host {FAKE_IP}",
    }
    for depth in range(levels - 1):
        node = {
            "level": depth,
            "location_text": f"host {FAKE_IP}",
            "child": node,
        }
    return node


def _tree_depth(node: dict) -> int:
    depth = 1
    current = node
    while isinstance(current, dict) and "child" in current:
        depth += 1
        current = current["child"]
    return depth


def test_lab_profile_deep_12_level_scrubbing_on_export_and_import() -> None:
    exported = lab_profile.export_lab_profile(
        None, name="Deep Lab", model_guidance=_deep_secret_tree()
    )
    stripped = exported.get("stripped_fields", [])
    assert stripped
    for blob in (
        json.dumps(exported, ensure_ascii=False),
        json.dumps(stripped, ensure_ascii=False),
    ):
        for forbidden in (
            FAKE_IP,
            FAKE_SK,
            FAKE_BEARER,
            "FAKE-TOKEN-0000",
            "PRIVATE KEY",
        ):
            assert forbidden not in blob
    guidance = exported["model_guidance"]
    assert _tree_depth(guidance) == 12
    leaf = guidance
    while "child" in leaf:
        leaf = leaf["child"]
    assert leaf["leaf"] == "keep-me"
    assert "api_key" not in leaf
    assert leaf["location_text"] == ""
    assert leaf["bearer_note"] == ""
    assert leaf["pem_note"] == ""
    assert all(isinstance(path, str) for path in stripped)
    assert any(path.endswith(".api_key") for path in stripped)
    assert any(path.endswith(".location_text") for path in stripped)

    payload = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Deep Import",
        "model_guidance": _deep_secret_tree(),
    }
    imported = lab_profile.import_lab_profile(None, payload)
    assert imported["ok"] is True
    import_stripped = imported["stripped_fields"]
    assert import_stripped
    import_blob = json.dumps(imported, ensure_ascii=False)
    for forbidden in (
        FAKE_IP,
        FAKE_SK,
        FAKE_BEARER,
        "FAKE-TOKEN-0000",
        "PRIVATE KEY",
    ):
        assert forbidden not in import_blob
    imported_guidance = imported["profile"]["model_guidance"]
    assert _tree_depth(imported_guidance) == 12
    imported_leaf = imported_guidance
    while "child" in imported_leaf:
        imported_leaf = imported_leaf["child"]
    assert imported_leaf["leaf"] == "keep-me"
    assert "api_key" not in imported_leaf
    assert imported_leaf["location_text"] == ""

    too_deep = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Too Deep",
        "model_guidance": _deep_secret_tree(levels=13),
    }
    with pytest.raises(ValueError, match="nested too deeply"):
        lab_profile.validate_lab_profile(too_deep)


def test_lab_profile_redacts_bearer_pem_and_stripped_fields_paths_only() -> None:
    payload = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Redact",
        "description": f"cert {FAKE_PEM}",
        "custom_system_prompt": (
            f"Authorization: {FAKE_BEARER} key {FAKE_SK} ip {FAKE_IP}"
        ),
        "model_guidance": {
            "auth": FAKE_BEARER,
            "pem": f"prefix {FAKE_PEM}",
            "safe": "keep",
        },
        "mcp_presets": [
            {
                "name": "ok",
                "headers": {"Authorization": FAKE_BEARER, "X-Safe": "1"},
                "pem": FAKE_PEM,
                "endpoint": f"https://{FAKE_IP}/x",
            }
        ],
    }
    validated = lab_profile.validate_lab_profile(payload)
    profile = validated["profile"]
    stripped = validated["stripped_fields"]

    assert profile["description"] == ""
    assert profile["custom_system_prompt"] == ""
    assert profile["model_guidance"]["auth"] == ""
    assert profile["model_guidance"]["pem"] == ""
    assert profile["model_guidance"]["safe"] == "keep"
    preset = profile["mcp_presets"][0]
    assert preset["name"] == "ok"
    assert "Authorization" not in preset["headers"]
    assert preset["headers"]["X-Safe"] == "1"
    assert preset["pem"] == ""
    assert preset["endpoint"] == ""

    combined = json.dumps(
        {"profile": profile, "stripped_fields": stripped}, ensure_ascii=False
    )
    for forbidden in (
        FAKE_IP,
        FAKE_SK,
        FAKE_BEARER,
        "FAKE-TOKEN-0000",
        FAKE_PEM,
        "PRIVATE KEY",
    ):
        assert forbidden not in combined
    assert all(isinstance(item, str) for item in stripped)
    assert all(
        re.fullmatch(r"[A-Za-z0-9_.\[\]-]+", item) for item in stripped
    )
    assert "custom_system_prompt" in stripped
    assert any(item.endswith("headers.Authorization") for item in stripped)
    assert any(item.endswith(".pem") for item in stripped)

    exported = lab_profile.export_lab_profile(
        None,
        name="Redact Export",
        description=f"token {FAKE_BEARER}",
        custom_system_prompt=FAKE_PEM,
        model_guidance=FAKE_BEARER,
        mcp_presets=[{"name": "p", "pem": FAKE_PEM}],
    )
    export_blob = json.dumps(exported, ensure_ascii=False)
    for forbidden in (
        FAKE_IP,
        FAKE_SK,
        FAKE_BEARER,
        "FAKE-TOKEN-0000",
        "PRIVATE KEY",
    ):
        assert forbidden not in export_blob
    assert exported["description"] == ""
    assert exported["custom_system_prompt"] == ""
    assert exported["model_guidance"] == ""
    assert exported["mcp_presets"] == [{"name": "p", "pem": ""}]


def test_lab_profile_rejects_invalid_json_format_and_schema_cleanly() -> None:
    valid = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Valid",
    }
    bad_payloads = [
        ("{not valid json", "JSON object"),
        ("[]", "JSON object"),
        ([], "JSON object"),
        (None, "JSON object"),
        ({**copy.deepcopy(valid), "format": "other-format"}, "format"),
        ({**copy.deepcopy(valid), "format": None}, "format"),
        ({**copy.deepcopy(valid), "schema_version": 2}, "schema_version"),
        ({**copy.deepcopy(valid), "schema_version": 0}, "schema_version"),
        ({**copy.deepcopy(valid), "schema_version": "1"}, "schema_version"),
        ({**copy.deepcopy(valid), "schema_version": True}, "schema_version"),
        ({**copy.deepcopy(valid), "schema_version": 1.0}, "schema_version"),
        ({"schema_version": 1}, "format"),
    ]
    for payload, message in bad_payloads:
        with pytest.raises(ValueError, match=message):
            lab_profile.validate_lab_profile(payload)
        with pytest.raises(ValueError, match=message):
            lab_profile.import_lab_profile(None, payload)

    class _Handler:
        def __init__(self, body=None, *, raise_json=False):
            self._payload = body
            self._raise_json = raise_json
            self.status = None
            self.response = None

        def _body(self):
            if self._raise_json:
                raise json.JSONDecodeError("bad json", "{", 0)
            return self._payload

        def _json(self, payload, status=200):
            self.response = payload
            self.status = status

    bad_bodies = [
        "{not valid json",
        [],
        {**copy.deepcopy(valid), "schema_version": 99},
        {**copy.deepcopy(valid), "format": "x"},
    ]
    for body in bad_bodies:
        handler = _Handler(body)
        assert (
            lab_profile.handle(
                handler, "POST", "/import", {}, None, None, None
            )
            is True
        )
        assert handler.status == 400
        assert handler.response["ok"] is False

    malformed_handler = _Handler(raise_json=True)
    assert (
        lab_profile.handle(
            malformed_handler, "POST", "/import", {}, None, None, None
        )
        is True
    )
    assert malformed_handler.status == 400
    assert malformed_handler.response["ok"] is False


def test_lab_profile_stripped_fields_never_leak_raw_values_used_as_keys() -> None:
    payload = {
        "format": lab_profile.PROFILE_FORMAT,
        "schema_version": lab_profile.PROFILE_SCHEMA_VERSION,
        "name": "Key Leak",
        "model_guidance": {FAKE_IP: FAKE_BEARER},
        "mcp_presets": {FAKE_BEARER: f"host {FAKE_IP}"},
    }
    result = lab_profile.import_lab_profile(None, payload)
    stripped_blob = json.dumps(result["stripped_fields"], ensure_ascii=False)
    result_blob = json.dumps(result, ensure_ascii=False)
    assert FAKE_IP not in stripped_blob
    assert FAKE_IP not in result_blob
    assert "FAKE-TOKEN-0000" not in stripped_blob
    assert FAKE_BEARER not in result_blob


# ---------------------------------------------------------------------------
# 5. compute/ssh_bootstrap.py and compute/mirror_presets.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["alias", "hostname", "user", "proxy_jump"])
@pytest.mark.parametrize(
    "payload",
    ["node; id", "node$(id)", "node`id`", "node\nnext", "node\x00next"],
    ids=["semicolon", "command-substitution", "backticks", "newline", "null-byte"],
)
def test_ssh_bootstrap_rejects_shell_metacharacters(
    tmp_path: Path, field: str, payload: str
) -> None:
    kwargs = {
        "alias": "lab-node",
        "hostname": FAKE_IP,
        "user": "researcher",
        "password": "OneTime-Test-Password",
        "port": 22,
        "proxy_jump": "",
    }
    kwargs[field] = payload
    calls: list[tuple] = []
    ssh_dir = tmp_path / ".ssh"

    with pytest.raises(ValueError):
        ssh_bootstrap.deploy_ssh_key_with_onetime_password(
            **kwargs,
            ssh_dir=ssh_dir,
            runner=lambda *args, **kw: calls.append((args, kw)),
        )
    assert calls == []
    assert not ssh_dir.exists()


@pytest.mark.parametrize(
    "bad_name",
    [
        "pkg; rm -rf /",
        "pkg$(id)",
        "pkg`id`",
        "pkg\nnext",
        "pkg\x00next",
        'pkg"; system("id")',
        "../pkg",
        "-rf",
        "pkg/../../x",
        "pkg | cat /etc/passwd",
    ],
    ids=[
        "semicolon",
        "command-substitution",
        "backticks",
        "newline",
        "null-byte",
        "quote-r",
        "parent-traversal",
        "option",
        "path-separator",
        "pipe",
    ],
)
def test_mirror_presets_reject_r_package_injection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    cran_url = mirror_presets.MIRROR_PROFILES["tsinghua"]["cran_url"]
    with pytest.raises(ValueError, match="Invalid R package name"):
        mirror_presets._r_install_expression([bad_name], cran_url)

    monkeypatch.setitem(
        mirror_presets.RESEARCH_ENV_PRESETS["clinical_stats"],
        "r_packages",
        [bad_name],
    )
    with pytest.raises(ValueError, match="Invalid R package name"):
        mirror_presets.build_preset_install_plan(
            "clinical_stats", include_r=True, data_dir=tmp_path
        )


@pytest.mark.parametrize("bad_preset", ["unknown", "", "Clinical_Stats", None, 123])
def test_mirror_presets_unknown_preset_rejected_with_valueerror(bad_preset) -> None:
    with pytest.raises(ValueError):
        mirror_presets.build_preset_install_plan(bad_preset)


@pytest.mark.parametrize("bad_mirror", ["unknown", "", "TSINGHUA", None, 123])
def test_mirror_presets_unknown_mirror_rejected_with_valueerror(bad_mirror) -> None:
    with pytest.raises(ValueError):
        mirror_presets.list_presets(bad_mirror)
    with pytest.raises(ValueError):
        mirror_presets.build_preset_install_plan(
            "clinical_stats", mirror=bad_mirror
        )


def test_ssh_bootstrap_password_scrubbed_from_echoed_subprocess_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "OneTime-Test-Password-9f2c"
    askpass_paths: list[Path] = []
    captured_cmds: list[list[str]] = []
    upsert_calls: list[dict] = []

    monkeypatch.setattr(
        ssh_bootstrap,
        "read_or_create_ssh_key",
        lambda *args, **kwargs: {
            "has_key": True,
            "public_key": (
                "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeTestPublicKeyOnly"
            ),
            "key_path": str(tmp_path / "id_ed25519"),
        },
    )

    def fake_upsert(**kwargs):
        upsert_calls.append(kwargs)
        raise AssertionError("upsert must not run after a failed deployment")

    def fake_test_ssh_host(*args, **kwargs):
        raise AssertionError("verification must not run after a failed deployment")

    monkeypatch.setattr(ssh_bootstrap, "upsert_ssh_host", fake_upsert)
    monkeypatch.setattr(ssh_bootstrap, "test_ssh_host", fake_test_ssh_host)

    state = {"mode": "nonzero"}

    def fake_run(cmd, **kwargs):
        captured_cmds.append(list(cmd))
        askpass = Path(kwargs["env"]["SSH_ASKPASS"])
        askpass_paths.append(askpass)
        assert secret not in askpass.read_text(encoding="utf-8")
        assert secret not in " ".join(cmd)
        assert kwargs["env"]["OSD_SSH_ONETIME_PASS"] == secret
        if state["mode"] == "nonzero":
            return SimpleNamespace(
                returncode=255,
                stdout=f"stdout echo {secret}\n",
                stderr=f"Permission denied (publickey); stderr echo {secret}\n",
            )
        raise subprocess.TimeoutExpired(
            cmd=list(cmd),
            timeout=5,
            output=f"timeout stdout {secret}",
            stderr=f"timeout stderr {secret}",
        )

    monkeypatch.setattr(ssh_bootstrap.subprocess, "run", fake_run)

    result = ssh_bootstrap.deploy_ssh_key_with_onetime_password(
        alias="lab-node",
        hostname=FAKE_IP,
        user="researcher",
        password=secret,
        ssh_dir=tmp_path / ".ssh",
        timeout=5,
    )
    assert len(captured_cmds) == 1
    assert result["ok"] is False
    assert result["key_deployed"] is False
    assert result["passwordless_verified"] is False
    assert secret not in json.dumps(result)
    assert secret not in result["detail"]
    assert "[redacted]" in result["detail"]
    assert "Permission denied" in result["detail"]
    assert upsert_calls == []
    assert askpass_paths and not askpass_paths[0].parent.exists()

    state["mode"] = "timeout"
    with pytest.raises(subprocess.TimeoutExpired) as exc_info:
        ssh_bootstrap.deploy_ssh_key_with_onetime_password(
            alias="lab-node",
            hostname=FAKE_IP,
            user="researcher",
            password=secret,
            ssh_dir=tmp_path / ".ssh",
            timeout=5,
        )
    message = str(exc_info.value)
    assert secret not in message
    assert secret not in str(exc_info.value.output)
    assert secret not in str(exc_info.value.stderr)
    assert "[redacted]" in str(exc_info.value.output)
    assert "[redacted]" in str(exc_info.value.stderr)
    assert askpass_paths[-1] and not askpass_paths[-1].parent.exists()


# ---------------------------------------------------------------------------
# 6. env_doctor.py
# ---------------------------------------------------------------------------


def test_translate_error_hostile_oversized_binary_unicode_inputs_complete_quickly() -> None:
    cases = {
        "ascii-oversized": "A" * 100_000,
        "embedded-module-oversized": (
            "ModuleNotFoundError: No module named '" + "a." * 50_000 + "'"
        ),
        "embedded-r-oversized": (
            "there is no package called \u2018" + "A" * 100_000 + "\u2019"
        ),
        "binary-looking": bytes(range(256)).decode("latin-1") * 400,
        "unicode-mixed": "错误🩺\u202e\u0301" * 20_000,
        "whitespace-tail": "permission denied" + " " * 100_000 + "x",
    }
    required = {
        "code",
        "title_zh",
        "title_en",
        "explanation_zh",
        "explanation_en",
        "message",
        "actions",
        "raw_excerpt",
    }
    for name, raw in cases.items():
        started = time.perf_counter()
        result = env_doctor.translate_error(raw, lang="en")
        elapsed = time.perf_counter() - started
        assert elapsed < 2.0, f"{name} took {elapsed:.3f}s"
        assert required <= set(result)
        assert len(result["raw_excerpt"]) <= 500
        assert isinstance(result["message"], str) and result["message"]
        assert result["actions"]
        assert all(action["id"] for action in result["actions"])

    oversized_module = env_doctor.translate_error(cases["embedded-module-oversized"])
    assert oversized_module["code"] == "missing_python_module"
    assert oversized_module["actions"][0]["payload"] is None


def test_translate_error_missing_package_injection_payloads_are_sanitized() -> None:
    python_cases = [
        ("'; rm -rf /", None),
        ('"; rm -rf /', None),
        ("$(id)", None),
        ("`id`", None),
        ("../evil", None),
        ("pandas; rm -rf /", "pandas"),
        ("pandas$(id)", "pandas"),
        ("pandas`id`", "pandas"),
        ("pandas\nrm -rf /", "pandas"),
        ("pandas\x00evil", "pandas"),
        ("pandas|cat /etc/passwd", "pandas"),
        ("pandas && id", "pandas"),
        ("pandas' --version", "pandas"),
    ]
    for payload, expected in python_cases:
        raw = "ModuleNotFoundError: No module named '" + payload + "'"
        result = env_doctor.translate_error(raw)
        assert result["code"] == "missing_python_module", payload
        assert result["actions"][0]["id"] == "install_python_module"
        extracted = result["actions"][0]["payload"]
        assert extracted == expected, (payload, extracted)
        if extracted is not None:
            assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", extracted)
        assert payload not in json.dumps(result["actions"])

    r_cases = [
        ("'; rm -rf /", None),
        ('"; rm -rf /', None),
        ("$(id)", None),
        ("`id`", None),
        ("../evil", None),
        ("ggplot2; rm -rf /", "ggplot2"),
        ("ggplot2$(id)", "ggplot2"),
        ("ggplot2`id`", "ggplot2"),
        ("ggplot2\nrm -rf /", "ggplot2"),
        ("ggplot2\x00evil", "ggplot2"),
        ("ggplot2|cat /etc/passwd", "ggplot2"),
        ("ggplot2 && id", "ggplot2"),
        ("ggplot2' --version", "ggplot2"),
    ]
    for payload, expected in r_cases:
        raw = (
            "Error in library(foo): there is no package called \u2018"
            + payload
            + "\u2019"
        )
        result = env_doctor.translate_error(raw)
        assert result["code"] == "missing_r_package", payload
        assert result["actions"][0]["id"] == "install_r_package"
        extracted = result["actions"][0]["payload"]
        assert extracted == expected, (payload, extracted)
        if extracted is not None:
            assert re.fullmatch(r"[A-Za-z][A-Za-z0-9._]{0,63}", extracted)
        assert payload not in json.dumps(result["actions"])
