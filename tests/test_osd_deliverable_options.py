"""The export dialog's choices must reach the exported bundle."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk.documents import deliverable_bundle, routes


class _Handler:
    def __init__(self, body: dict) -> None:
        self._value = body
        self.status = 0
        self.payload: dict = {}

    def _body(self) -> dict:
        return self._value

    def _json(self, payload: dict, status: int = 200) -> None:
        self.status, self.payload = status, payload


@pytest.fixture()
def cfg(tmp_path: Path) -> SimpleNamespace:
    workspace = tmp_path / "data" / "agent-workspaces"
    workspace.mkdir(parents=True)
    (tmp_path / "artifacts").mkdir()
    (workspace / "plot.svg").write_text("<svg/>", encoding="utf-8")
    (workspace / "table1.csv").write_text("group,n\nA,12\nB,15\n", encoding="utf-8")
    return SimpleNamespace(
        data_dir=tmp_path / "data", artifacts_dir=tmp_path / "artifacts"
    )


def _export(cfg: SimpleNamespace, **options: object) -> _Handler:
    workspace = Path(cfg.data_dir) / "agent-workspaces"
    store = SimpleNamespace(
        get_frame=lambda fid: {"frame_id": fid, "root_frame_id": fid, "project_id": "default"}
    )
    runner = SimpleNamespace(active_workspace_for=lambda _sid: str(workspace))
    handler = _Handler(
        {"session_id": "s1", "cells": [{"code": "from scipy import stats"}], **options}
    )
    routes.handle(handler, "POST", "/export-deliverable", {}, cfg, store, runner)
    return handler


def _names(handler: _Handler) -> set[str]:
    assert handler.status == 200, handler.payload
    with zipfile.ZipFile(handler.payload["zip_path"]) as archive:
        return set(archive.namelist()) - {"MANIFEST.json"}


FIGURES = {"01_figures/plot.svg"}
TABLES = {"02_tables/table1.csv", "02_tables/table1_three_line.docx"}
METHODS = {"03_methods/STATISTICAL_METHODS_DRAFT.md"}


def test_default_export_contains_the_promised_word_table(cfg) -> None:
    exported = _export(cfg)
    assert _names(exported) == FIGURES | TABLES | METHODS
    docx = Path(exported.payload["out_dir"]) / "02_tables/table1_three_line.docx"
    with zipfile.ZipFile(docx) as archive:
        document = archive.read("word/document.xml").decode("utf-8")
    assert all(f">{cell}<" in document for cell in ("group", "n", "12", "15"))


@pytest.mark.parametrize(
    ("option", "left_out"),
    [
        ("include_figures", FIGURES),
        ("include_tables", TABLES),
        ("include_methods", METHODS),
    ],
)
def test_an_unticked_section_is_not_in_the_bundle(cfg, option, left_out) -> None:
    exported = _export(cfg, **{option: False})
    assert _names(exported) == (FIGURES | TABLES | METHODS) - left_out
    manifest = json.loads(Path(exported.payload["manifest_path"]).read_text("utf-8"))
    assert {entry["rel_path"] for entry in manifest["files"]} == _names(exported)
    if option == "include_methods":
        assert "scipy" not in json.dumps(manifest)


def test_unticked_section_also_drops_explicitly_named_files(cfg) -> None:
    exported = _export(
        cfg,
        files=["plot.svg", "table1.csv"],
        table_csv_paths=["table1.csv"],
        include_tables=False,
    )
    assert _names(exported) == FIGURES | METHODS


@pytest.mark.parametrize(
    "options",
    [
        {"include_figures": "no"},
        {
            "include_figures": False,
            "include_tables": False,
            "include_methods": False,
        },
    ],
)
def test_invalid_choices_are_refused(cfg, options) -> None:
    assert _export(cfg, **options).status == 400


def test_a_table_wider_than_word_allows_is_reported(cfg, tmp_path: Path) -> None:
    workspace = tmp_path / "data" / "agent-workspaces"
    (workspace / "wide.csv").write_text(
        ",".join(f"g{i}" for i in range(64)) + "\n" + ",".join("1" * 64) + "\n",
        encoding="utf-8",
    )
    exported = _export(cfg)
    assert "02_tables/wide.csv" in _names(exported)
    assert "02_tables/wide_three_line.docx" not in _names(exported)
    assert any("64 columns" in text for text in exported.payload["warnings"])


def test_library_callers_still_opt_in_to_word_tables(cfg, tmp_path: Path) -> None:
    result = deliverable_bundle.export_deliverable_bundle(
        tmp_path / "data" / "agent-workspaces", tmp_path / "out", make_zip=False
    )
    manifest = json.loads(Path(result["manifest_path"]).read_text("utf-8"))
    names = {entry["rel_path"] for entry in manifest["files"]}
    assert names == FIGURES | METHODS | {"02_tables/table1.csv"}
