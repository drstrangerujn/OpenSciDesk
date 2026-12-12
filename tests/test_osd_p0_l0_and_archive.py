"""Phase 0: bounded PPTX/XLSX L0 probes and a strictly read-only archive search.

Two guarantees are proven here:

- L0 reports a delivered deck or sheet that still carries a template
  placeholder, naming the exact slide or cell, and never mistakes code (fenced,
  inline, or a legal index like ``[0]``/``[str]``) for one.
- ``search_archive`` and ``read_archive_entry`` return exact hits without
  writing either database: the file ``mtime_ns``/``size`` and the bytes are
  identical before and after, whether or not the FTS index was warmed and even
  when new rows were inserted after the last warm.
"""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from zipfile import ZipFile

import pytest

_DRAWING = (
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
)
_SHEET = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_REL = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
_OFFICE_REL = (
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)


# --------------------------------------------------------------- fixtures


def _slide_xml(texts: list[str]) -> str:
    paragraphs = "".join(
        f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>" for text in texts
    )
    return (
        f"<p:sld {_DRAWING}><p:cSld><p:spTree><p:sp><p:txBody>"
        f"{paragraphs}</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )


def _write_pptx(path, slides: list[list[str]]) -> None:
    with ZipFile(path, "w") as deck:
        for number, texts in enumerate(slides, start=1):
            deck.writestr(f"ppt/slides/slide{number}.xml", _slide_xml(texts))


def _write_xlsx(path, rows: list[list[object]], name: str = "Results") -> None:
    with ZipFile(path, "w") as book:
        book.writestr(
            "xl/workbook.xml",
            f"<workbook {_SHEET} {_OFFICE_REL}><sheets>"
            f'<sheet name="{name}" sheetId="1" r:id="rId1"/>'
            f"</sheets></workbook>",
        )
        book.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships {_REL}>'
            f'<Relationship Id="rId1" Type="worksheet" '
            f'Target="worksheets/sheet1.xml"/></Relationships>',
        )
        shared: list[str] = []
        cells = []
        for row_number, row in enumerate(rows, start=1):
            parts = []
            for column, value in zip("ABCDEFGH", row):
                reference = f"{column}{row_number}"
                if isinstance(value, str):
                    shared.append(value)
                    parts.append(f'<c r="{reference}" t="s"><v>{len(shared) - 1}</v></c>')
                else:
                    parts.append(f'<c r="{reference}"><v>{value}</v></c>')
            cells.append(f'<row r="{row_number}">{"".join(parts)}</row>')
        book.writestr(
            "xl/sharedStrings.xml",
            f'<sst {_SHEET}>'
            + "".join(f"<si><t>{text}</t></si>" for text in shared)
            + "</sst>",
        )
        book.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet {_SHEET}><sheetData>{"".join(cells)}</sheetData></worksheet>',
        )


def _write_docx(path, paragraphs: list[str]) -> None:
    body = "".join(
        f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'
        for text in paragraphs
    )
    xml = (
        '<w:document xmlns:w='
        '"http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with ZipFile(path, "w") as document:
        document.writestr("word/document.xml", xml)


def _digest(path) -> tuple[int, int, str]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size, hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------- L0 probes


def test_pptx_and_xlsx_probes_extract_bounded_text(tmp_path):
    from openscidesk.review.readonly_probes import (
        extract_pptx_slides,
        extract_xlsx_sheets,
        inspect_pptx_slide,
        inspect_xlsx_sheet,
    )

    _write_pptx(tmp_path / "deck.pptx", [["封面"], ["曾获［奖项名称］"]])
    with open(tmp_path / "deck.pptx", "rb") as stream:
        deck = extract_pptx_slides(stream)
    assert deck["slide_count"] == 2
    assert [slide["slide"] for slide in deck["slides"]] == [1, 2]
    assert deck["slides"][1]["text"] == "曾获［奖项名称］"
    assert deck["partial_check"] is False
    assert inspect_pptx_slide(tmp_path, "deck.pptx", slide=2)["text"] == "曾获［奖项名称］"
    assert "error" in inspect_pptx_slide(tmp_path, "deck.pptx", slide=9)

    _write_xlsx(tmp_path / "book.xlsx", [["参数", "取值"], ["单位", 3.5]])
    with open(tmp_path / "book.xlsx", "rb") as stream:
        book = extract_xlsx_sheets(stream)
    assert book["sheet_count"] == 1
    sheet = book["sheets"][0]
    assert (sheet["name"], sheet["rows"], sheet["columns"]) == ("Results", 2, 2)
    assert [cell["text"] for cell in sheet["cells"]] == ["参数", "取值", "单位", "3.5"]
    assert inspect_xlsx_sheet(tmp_path, "book.xlsx", "Results")["rows"] == 2


def test_pptx_extraction_is_bounded_and_rejects_a_doctype(tmp_path):
    from openscidesk.review.readonly_probes import extract_pptx_slides

    _write_pptx(tmp_path / "many.pptx", [["页一"], ["页二"], ["页三"]])
    with open(tmp_path / "many.pptx", "rb") as stream:
        deck = extract_pptx_slides(stream, max_slides=2)
    assert deck["slides_read"] == 2 and deck["truncated"] is True
    assert deck["partial_check"] is True

    with ZipFile(tmp_path / "evil.pptx", "w") as deck:
        deck.writestr(
            "ppt/slides/slide1.xml",
            "<!DOCTYPE x [<!ENTITY e SYSTEM 'file:///etc/passwd'>]>"
            f"<p:sld {_DRAWING}><p:cSld><p:spTree><p:sp><p:txBody><a:p>"
            "<a:r><a:t>&e;</a:t></a:r></a:p></p:txBody></p:sp></p:spTree>"
            "</p:cSld></p:sld>",
        )
    with open(tmp_path / "evil.pptx", "rb") as stream:
        with pytest.raises(ValueError):
            extract_pptx_slides(stream)


def test_l0_flags_pptx_placeholders_per_slide_as_needing_user_input(tmp_path):
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    _write_pptx(
        tmp_path / "resume.pptx",
        [["个人简历"], ["曾获［奖项名称］", "参与［科研课题名称］"]],
    )
    receipt = run_deterministic_gates("Here is your resume.", tmp_path, ["resume.pptx"])
    placeholders = [
        finding
        for finding in receipt["findings"]
        if finding["category"] == "unfilled_placeholder"
    ]
    assert {(item["claim_ref"], item["anchor"]["index"]) for item in placeholders} == {
        ("［奖项名称］", 2),
        ("［科研课题名称］", 2),
    }
    assert all(item["anchor"]["kind"] == "pptx_slide" for item in placeholders)
    assert all(item["repairability"] == "needs_user_input" for item in placeholders)
    assert receipt["passed"] is False
    assert receipt["coverage"]["files_checked"] == 1
    assert receipt["coverage"]["files_uninspected"] == 0
    assert receipt["coverage"]["content_inspected"] is True


def test_l0_flags_xlsx_and_docx_cells_but_not_code_or_indexes(tmp_path):
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    _write_xlsx(tmp_path / "budget.xlsx", [["课题名称", "［科研课题名称］"]])
    _write_docx(tmp_path / "report.docx", ["作者：&lt;待补&gt;"])
    text = (
        "Take row [0] and column [str] as-is.\n\n"
        "```python\n"
        "TODO = '[奖项名称]'\n"
        "```\n\n"
        "Inline `［奖项名称］` is code too.\n\n"
        "See {{artifact:a-803f1f72bb64}} for the deck."
    )
    receipt = run_deterministic_gates(
        text, tmp_path, ["budget.xlsx", "report.docx"]
    )
    found = {
        (item["anchor"]["kind"], item["claim_ref"], item["anchor"]["index"])
        for item in receipt["findings"]
        if item["category"] == "unfilled_placeholder"
    }
    assert found == {
        ("xlsx_cell", "［科研课题名称］", 1),
        ("docx_paragraph", "<待补>", 0),
    }


def test_l0_covers_prose_templates_and_repairability(tmp_path):
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    receipt = run_deterministic_gates(
        "本项目题目：[待填写]，单位：<TBD>，见 {待补充} 与 TODO。",
        tmp_path,
        [],
    )
    placeholders = [
        item for item in receipt["findings"] if item["category"] == "unfilled_placeholder"
    ]
    assert {item["claim_ref"] for item in placeholders} == {
        "[待填写]",
        "<TBD>",
        "{待补充}",
        "TODO",
    }
    assert all(item["repairability"] == "needs_user_input" for item in placeholders)
    assert all(item["anchor"]["kind"] == "markdown_line" for item in placeholders)


def test_actionable_findings_are_marked_repairable(tmp_path):
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    (tmp_path / "empty.csv").touch()
    receipt = run_deterministic_gates("N=3", tmp_path, ["empty.csv"])
    categories = {item["category"]: item["repairability"] for item in receipt["findings"]}
    assert categories["empty_artifact"] == "actionable_fix"


def test_gate_receipt_keeps_its_existing_fields(tmp_path):
    from openscidesk.review.deterministic_gates import run_deterministic_gates

    receipt = run_deterministic_gates("Clean prose.", tmp_path, [])
    assert receipt["passed"] is True
    assert receipt["tokens_used"] == 0
    for key in (
        "findings",
        "artifacts",
        "table_summaries",
        "citation_checks",
        "docx_checks",
        "style_violations",
        "coverage",
    ):
        assert key in receipt
    assert receipt["coverage"] == {
        "file_integrity": True,
        "content_inspected": True,
        "files_checked": 0,
        "files_uninspected": 0,
        "partial_checks": [],
        "allow_download": True,
    }


def test_precheck_surfaces_coverage_and_findings(tmp_path):
    from openscidesk.review.bridge import run_osd_precheck

    _write_pptx(tmp_path / "deck.pptx", [["曾获［奖项名称］"]])
    result = run_osd_precheck(
        {"candidate_answer": "Delivered.", "artifacts": ["deck.pptx"]},
        workspace=tmp_path,
    )
    assert result["coverage"] == result["gate_receipt"]["coverage"]
    assert result["coverage"]["files_checked"] == 1
    assert any(
        item["category"] == "unfilled_placeholder" for item in result["findings"]
    )


# ------------------------------------------------- read-only archive search


def _archive(tmp_path):
    """A warmed knowledge+native archive with one hit of each archive kind."""
    from openscidesk.migration.archive_search import warm_archive_index
    from openscidesk.migration.evidence_memory import connect_knowledge_db

    with closing(connect_knowledge_db(tmp_path)) as db, db:
        db.execute(
            "INSERT INTO osd_projects(source_origin,source_id,name,description)"
            " VALUES('fixture','1','校准项目','calibration 校准 context')"
        )
        db.execute(
            "INSERT INTO osd_frames(source_origin,source_id,project_id)"
            " VALUES('fixture','f','p')"
        )
        db.execute(
            "INSERT INTO osd_compaction_archives"
            "(source_origin,source_id,frame_id,messages,summary)"
            " VALUES('fixture','entry','f','verbatim calibration 原文','résumé')"
        )
    with closing(sqlite3.connect(tmp_path / "openai4s.db")) as store:
        store.execute(
            "CREATE TABLE cells(cell_id TEXT, frame_id TEXT, project_id TEXT,"
            " language TEXT, code TEXT)"
        )
        store.execute(
            "INSERT INTO cells VALUES('c','f','p','python','print(\"calibration\")')"
        )
        store.commit()
    warm_archive_index(tmp_path)


def _database_snapshot(data_dir) -> dict:
    return {
        name: _digest(data_dir / name)
        for name in ("osd_knowledge.db", "openai4s.db")
        if (data_dir / name).exists()
    }


def test_warmed_search_and_read_leave_both_databases_untouched(tmp_path):
    from openscidesk.migration.archive_search import read_archive_entry, search_archive

    _archive(tmp_path)
    before = _database_snapshot(tmp_path)
    for query, kind in (
        ("calibration", "project"),
        ("calibration", "compaction"),
        ("calibration", "cell"),
    ):
        hits = search_archive(tmp_path, query, kind=kind)
        assert hits and hits[0]["kind"] == kind
        assert read_archive_entry(tmp_path, hits[0]["ref_id"], kind=kind)["total_length"]
    assert _database_snapshot(tmp_path) == before


def test_unwarmed_inserts_search_exactly_with_zero_writes(tmp_path):
    from openscidesk.migration.archive_search import search_archive

    _archive(tmp_path)
    with closing(sqlite3.connect(tmp_path / "osd_knowledge.db")) as writer:
        writer.execute(
            "INSERT INTO osd_projects(source_origin,source_id,name)"
            " VALUES('later','2','未热身 新记录')"
        )
        writer.commit()
    with closing(sqlite3.connect(tmp_path / "openai4s.db")) as store:
        store.execute(
            "INSERT INTO cells VALUES('c2','f','p','python','print(\"未热身\")')"
        )
        store.commit()

    before = _database_snapshot(tmp_path)
    hits = search_archive(tmp_path, "未热身")
    assert {hit["kind"] for hit in hits} == {"project", "cell"}
    assert _database_snapshot(tmp_path) == before


def test_search_without_any_index_does_not_create_a_database(tmp_path):
    from openscidesk.migration.archive_search import search_archive

    (tmp_path / "osd_knowledge.db").write_bytes(b"")
    (tmp_path / "osd_knowledge.db").unlink()

    with closing(sqlite3.connect(tmp_path / "openai4s.db")) as store:
        store.execute(
            "CREATE TABLE cells(cell_id TEXT, frame_id TEXT, project_id TEXT,"
            " language TEXT, code TEXT)"
        )
        store.execute(
            "INSERT INTO cells VALUES('c','f','p','python','calibration 校准')"
        )
        store.commit()

    hits = search_archive(tmp_path, "calibration")
    assert [hit["kind"] for hit in hits] == ["cell"]
    # A pure read must never materialize an empty knowledge database.
    assert not (tmp_path / "osd_knowledge.db").exists()


def test_search_from_a_read_only_directory_returns_exact_hits(tmp_path):
    from openscidesk.migration.archive_search import search_archive

    _archive(tmp_path)
    before = _database_snapshot(tmp_path)
    (tmp_path / "read-only").mkdir()
    _archive(tmp_path / "read-only")
    ro_dir = tmp_path / "read-only"
    ro_before = _database_snapshot(ro_dir)
    ro_dir.chmod(0o555)
    try:
        hits = search_archive(ro_dir, "calibration")
        assert {hit["kind"] for hit in hits} >= {"project", "compaction", "cell"}
    finally:
        ro_dir.chmod(0o755)
    assert _database_snapshot(ro_dir) == ro_before
    assert _database_snapshot(tmp_path) == before


def test_sync_archive_index_is_the_explicit_writer(tmp_path):
    from openscidesk.migration.archive_search import (
        search_archive,
        sync_archive_index,
    )

    _archive(tmp_path)
    with closing(sqlite3.connect(tmp_path / "osd_knowledge.db")) as writer:
        writer.execute(
            "INSERT INTO osd_projects(source_origin,source_id,name)"
            " VALUES('later','2','同步后 命中')"
        )
        writer.commit()

    # Before a sync the row is still found, from the in-memory scan.
    assert any(
        hit["kind"] == "project" for hit in search_archive(tmp_path, "同步后")
    )
    assert sync_archive_index(tmp_path) is True
    hits = search_archive(tmp_path, "同步后")
    assert [hit["kind"] for hit in hits] == ["project"]
