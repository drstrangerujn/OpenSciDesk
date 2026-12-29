"""A bundle loses no file, stays bounded, and warns before personal data leaves."""

from __future__ import annotations

import csv
import os
import re
import zipfile
from pathlib import Path

import pytest

from openscidesk.documents import deliverable_bundle as bundle
from openscidesk.documents.deliverable_bundle import (
    export_deliverable_bundle,
    extract_statistical_methods_draft,
)


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _zip_names(result: dict) -> list[str]:
    with zipfile.ZipFile(result["zip_path"]) as archive:
        return archive.namelist()


def test_names_that_differ_only_in_case_or_form_stay_separate_files(tmp_path):
    """macOS and Windows would extract both to one file and lose the other."""
    ws = tmp_path / "ws"
    _touch(ws / "a" / "Table.csv", b"g,n\na,1\n")
    _touch(ws / "b" / "table.csv", b"g,n\nb,2\n")
    _touch(ws / "c" / "\u00e9.png")
    _touch(ws / "d" / "e\u0301.png")
    names = _zip_names(export_deliverable_bundle(ws, tmp_path / "out"))
    folded = {name.casefold().replace("e\u0301", "\u00e9") for name in names}
    assert len(folded) == len(names) == 6  # four files, the manifest, the draft
    assert {"02_tables/Table.csv", "02_tables/table_2.csv"} <= set(names)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_link_and_its_target_are_bundled_once(tmp_path):
    ws = tmp_path / "ws"
    _touch(ws / "fig.png")
    (ws / "latest.png").symlink_to(ws / "fig.png")
    names = _zip_names(export_deliverable_bundle(ws, tmp_path / "out"))
    assert [name for name in names if name.startswith("01_figures/")] == ["01_figures/fig.png"]


def test_an_oversized_bundle_is_refused_and_the_previous_one_survives(
    tmp_path, monkeypatch
):
    ws, out = tmp_path / "ws", tmp_path / "out"
    _touch(ws / "small.csv", b"a\n1\n")
    export_deliverable_bundle(ws, out)
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    monkeypatch.setattr(bundle, "_MAX_BUNDLE_BYTES", 5000)
    _touch(ws / "scan" / "huge.png", b"x" * 4000)
    _touch(ws / "big.png", b"x" * 1500)
    with pytest.raises(ValueError, match=r"scan/huge\.png .*big\.png"):
        export_deliverable_bundle(ws, out)
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before
    # Leaving the large file out is enough.
    export_deliverable_bundle(ws, out, files=["small.csv", "big.png"])


def test_zip_reads_one_file_at_a_time(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    for i in range(3):
        _touch(ws / f"f{i}.png", bytes([i]) * 10)
    events = []
    real_read, real_write = Path.read_bytes, zipfile.ZipFile.writestr
    monkeypatch.setattr(
        Path, "read_bytes", lambda self: events.append("read") or real_read(self)
    )
    monkeypatch.setattr(
        zipfile.ZipFile,
        "writestr",
        lambda self, info, data: events.append("write") or real_write(self, info, data),
    )
    export_deliverable_bundle(ws, tmp_path / "out", include_methods=False)
    assert events == ["read", "write"] * 3 + ["write"]


def test_personal_tables_are_named_in_the_warnings_without_their_values(tmp_path):
    ws = tmp_path / "ws"
    _touch(ws / "cohort.csv", b"patient_name,phone,age\nJohn Smith,13800138000,41\n")
    _touch(ws / "clean.csv", b"arm,score\nA,1\nB,2\n")
    _touch(ws / "broken.xlsx", b"not a workbook")
    result = export_deliverable_bundle(ws, tmp_path / "out")
    privacy = [w for w in result["warnings"] if "personal data" in w or "Privacy" in w]
    assert privacy == [
        "Privacy check could not read this table, review it before sharing: broken.xlsx",
        "Table may contain personal data, anonymize it before sharing: "
        "cohort.csv [patient_name (patient_name); phone (phone)]",
    ]
    manifest = Path(result["manifest_path"]).read_text(encoding="utf-8")
    assert "Smith" not in manifest and "13800138000" not in manifest


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a;b\n1,5;2\n3,5;4\n", ";"),
        ("a;b\n", ";"),
        ("a,b\n1;2,3\n", ","),
        ('a,b\n"x;y",2\n', ","),
        ("a,b,c\n1,2\n", ","),
        ("only\nvalue\n", ","),
        ("a\tb\n1\t2\n", "\t"),
    ],
)
def test_word_table_follows_the_delimiter_in_the_file(tmp_path, text, expected):
    path = _touch(tmp_path / "ws" / "t.csv", text.encode())
    assert bundle._table_delimiter(path) == expected
    export_deliverable_bundle(path.parent, tmp_path / "out", word_tables=True)
    with zipfile.ZipFile(tmp_path / "out" / "02_tables" / "t_three_line.docx") as docx:
        xml = docx.read("word/document.xml").decode()
    header = next(csv.reader(text.splitlines(), delimiter=expected))
    assert len(re.findall("<w:gridCol ", xml)) == len(header)


def _detected(code: str, language: str) -> set[str]:
    draft = extract_statistical_methods_draft([{"language": language, "code": code}])
    return {*draft["packages"], *draft["tests"]}


@pytest.mark.parametrize(
    ("language", "code"),
    [
        ("python", "# TODO: maybe use lifelines and ttest_ind\nx = 1"),
        ("python", '"""Not mannwhitneyu,\nnor scanpy."""\nx = 1'),
        ("python", "ax.set_title('limma results')  # pearsonr\n"),
        ("python", 'print("it\'s not kruskal")\nprint(\'say \\\'glm\\\' twice\')'),
        ("python", "!pip install lifelines\n%conda install scanpy"),
        ("r", "# library(limma)\nx <- 1"),
        ("r", 'cat("first line\nt.test on line two")'),
        ("r", 'cat(r"(a "limma" quote)")'),
        ("r", 'install.packages("edgeR")'),
    ],
)
def test_comments_and_strings_are_not_methods(language, code):
    assert _detected(code, language) == set()


@pytest.mark.parametrize(
    ("language", "code", "expected"),
    [
        ("python", "import lifelines  # comment", {"lifelines"}),
        ("python", 's = "#"; import scanpy', {"scanpy"}),
        ("python", "multipletests(p, 0.05, 'fdr_bh')", {"multipletests", "fdr_bh"}),
        ("python", 'mod = importlib.import_module("scanpy")', {"scanpy"}),
        ("python", "s = 'unterminated\nimport scanpy", {"scanpy"}),
        ("r", 'library("limma"); require(\'edgeR\')', {"limma", "edgeR"}),
        ("r", 'FindMarkers(x, test.use = "DESeq2")', {"DESeq2"}),
        ("r", 'stat_compare_means(method = "t.test")', {"t.test"}),
        ("r", "s <- '#'\nfit <- coxph(Surv(t, e) ~ g)", {"coxph", "survival"}),
        ("julia", "# keeps other languages as before: glm", {"glm"}),
    ],
)
def test_used_methods_are_still_found(language, code, expected):
    assert _detected(code, language) == expected
