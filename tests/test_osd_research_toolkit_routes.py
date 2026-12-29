"""Tests for the lazy ``/osd/toolkit/*`` HTTP routes."""

from __future__ import annotations

import ast
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from openscidesk import research_toolkit_routes as toolkit_routes
from openscidesk import router

REPO = Path(__file__).resolve().parents[1]
_NO_BODY = object()


class _ToolkitRouteHandler:
    def __init__(self, body: object = _NO_BODY) -> None:
        self._raw = {} if body is _NO_BODY else body
        self.responses: list[tuple[int, dict]] = []

    def _body(self) -> object:
        return self._raw

    def _json(self, payload: dict, status: int = 200) -> None:
        self.responses.append((status, payload))


def _cfg(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(data_dir=tmp_path / "data")


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "data" / "agent-workspaces"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + chunk_type
        + payload
        + struct.pack(">I", zlib.crc32(chunk_type + payload) & 0xFFFFFFFF)
    )


def _make_png(
    width: int = 900,
    height: int = 600,
    *,
    dpi: float = 300.0,
) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ppu = round(dpi / 0.0254)
    chunks = [
        b"\x89PNG\r\n\x1a\n",
        _png_chunk(b"IHDR", ihdr),
        _png_chunk(b"pHYs", struct.pack(">IIB", ppu, ppu, 1)),
        _png_chunk(b"IEND", b""),
    ]
    return b"".join(chunks)


def _write_figure(workspace: Path, name: str = "figure.png") -> Path:
    figure = workspace / name
    figure.write_bytes(_make_png())
    figure.with_suffix(".svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="85mm" height="60mm"></svg>',
        encoding="utf-8",
    )
    return figure


def _call(
    method: str,
    sub: str,
    *,
    body: object = _NO_BODY,
    cfg: object = None,
) -> tuple[bool, _ToolkitRouteHandler]:
    handler = _ToolkitRouteHandler(body)
    matched = toolkit_routes.handle(
        handler,
        method,
        sub,
        {},
        cfg,
        None,
        None,
    )
    return matched, handler


def _last(handler: _ToolkitRouteHandler) -> tuple[int, dict]:
    assert handler.responses, "route produced no response"
    return handler.responses[-1]


# ---------------------------------------------------------------------------
# Module hygiene and dispatch scaffolding
# ---------------------------------------------------------------------------


def test_route_module_imports_with_stdlib_only() -> None:
    script = (
        "import importlib, sys\n"
        "try:\n"
        "    importlib.import_module('pytest')\n"
        "except ModuleNotFoundError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('isolation check failed: pytest importable')\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "mod = importlib.import_module('openscidesk.research_toolkit_routes')\n"
        "assert callable(mod.handle)\n"
        "print('STDLIB_OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "STDLIB_OK"


@pytest.mark.parametrize(
    ("method", "sub"),
    [
        ("GET", "/"),
        ("GET", "/unknown"),
        ("POST", "/journals"),
        ("GET", "/journals/audit"),
        ("DELETE", "/checklists"),
        ("GET", "/osd/toolkit/journals"),
    ],
)
def test_handle_returns_false_for_unmatched_routes(method: str, sub: str) -> None:
    matched, handler = _call(method, sub)
    assert matched is False
    assert handler.responses == []


# ---------------------------------------------------------------------------
# Journal routes
# ---------------------------------------------------------------------------


def test_get_journals_lists_all_presets_with_ids() -> None:
    matched, handler = _call("GET", "/journals")
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    ids = [item["id"] for item in payload["journals"]]
    assert ids == ["nature", "science", "cell", "nejm", "lancet", "general_sci"]
    for item in payload["journals"]:
        assert item["name_en"]
        assert item["single_col_mm"] > 0
        assert "min_dpi" in item


def test_journal_audit_happy_path(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    _write_figure(workspace)
    cfg = _cfg(tmp_path)
    matched, handler = _call(
        "POST",
        "/journals/audit",
        body={"path": "figure.png", "journal_id": "general_sci"},
        cfg=cfg,
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    audit = payload["audit"]
    assert audit["journal_id"] == "general_sci"
    assert audit["format"] == "png"
    assert audit["status"] == "pass"
    assert audit["measured"]["dpi"] >= 300


def test_journal_audit_uses_handler_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "handler-workspace"
    workspace.mkdir()
    _write_figure(workspace)
    handler = _ToolkitRouteHandler({"path": "figure.png"})
    handler.workspace = workspace  # type: ignore[attr-defined]
    assert (
        toolkit_routes.handle(
            handler,
            "POST",
            "/journals/audit",
            {},
            None,
            None,
            None,
        )
        is True
    )
    status, payload = _last(handler)
    assert status == 200
    assert payload["audit"]["journal_id"] == "general_sci"


def test_journal_audit_unknown_journal_and_missing_file_404(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    _write_figure(workspace)
    cfg = _cfg(tmp_path)

    matched, handler = _call(
        "POST",
        "/journals/audit",
        body={"path": "figure.png", "journal_id": "unknown_journal"},
        cfg=cfg,
    )
    assert matched is True
    assert _last(handler)[0] == 404
    assert handler.responses[-1][1]["ok"] is False

    matched, handler = _call(
        "POST",
        "/journals/audit",
        body={"path": "missing.png", "journal_id": "general_sci"},
        cfg=cfg,
    )
    assert matched is True
    assert _last(handler)[0] == 404
    assert handler.responses[-1][1]["ok"] is False


def test_journal_audit_rejects_invalid_options_and_bodies(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    _write_figure(workspace)
    cfg = _cfg(tmp_path)
    bad_bodies = [
        {"path": "figure.png", "layout": "triple_column"},
        {"path": "figure.png", "kind": "poster"},
        {"path": "figure.png", "journal_id": 123},
        {},
        [],
        "not-an-object",
        b"{broken json",
    ]
    for body in bad_bodies:
        matched, handler = _call(
            "POST", "/journals/audit", body=body, cfg=cfg
        )
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


def test_journal_audit_path_safety(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    _write_figure(workspace)
    outside = tmp_path / "outside.png"
    outside.write_bytes(_make_png())
    (workspace / "escape.png").symlink_to(outside)
    (workspace / "nested").mkdir()
    cfg = _cfg(tmp_path)

    bad_paths = [
        "../outside.png",
        "nested/../../outside.png",
        str(outside),
        str(workspace / "figure.png"),
        "figure.png\x00.png",
        "",
        "   ",
        "escape.png",
        "nested",
    ]
    for bad_path in bad_paths:
        matched, handler = _call(
            "POST",
            "/journals/audit",
            body={"path": bad_path, "journal_id": "general_sci"},
            cfg=cfg,
        )
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (bad_path, status, payload)
        assert payload["ok"] is False


def test_journal_audit_ignores_client_workspace_dir(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    _write_figure(workspace)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret.png").write_bytes(_make_png())
    cfg = _cfg(tmp_path)
    matched, handler = _call(
        "POST",
        "/journals/audit",
        body={
            "path": "secret.png",
            "journal_id": "general_sci",
            "workspace_dir": str(outside_dir),
        },
        cfg=cfg,
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 404
    assert payload["ok"] is False


# ---------------------------------------------------------------------------
# Matplotlib rc route
# ---------------------------------------------------------------------------


def test_matplotlib_rc_happy_path() -> None:
    matched, handler = _call(
        "POST",
        "/journals/matplotlib-rc",
        body={"journal_id": "nature", "layout": "double_column", "include_cjk": True},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["journal_id"] == "nature"
    assert payload["layout"] == "double_column"
    assert "mpl.rcParams.update" in payload["snippet"]
    assert "Noto Sans CJK SC" in payload["snippet"]
    ast.parse(payload["snippet"])

    matched, handler = _call("POST", "/journals/matplotlib-rc", body={})
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["journal_id"] == "general_sci"
    assert payload["layout"] == "single_column"


def test_matplotlib_rc_errors() -> None:
    matched, handler = _call(
        "POST",
        "/journals/matplotlib-rc",
        body={"journal_id": "unknown"},
    )
    assert matched is True
    assert _last(handler)[0] == 404
    assert handler.responses[-1][1]["ok"] is False

    bad_bodies = [
        {"layout": "triple_column"},
        {"include_cjk": "yes"},
        {"journal_id": 123},
        [],
        b"{bad",
    ]
    for body in bad_bodies:
        matched, handler = _call(
            "POST", "/journals/matplotlib-rc", body=body
        )
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


# ---------------------------------------------------------------------------
# Stat advisor routes
# ---------------------------------------------------------------------------


def test_stat_advisor_happy_path_and_invalid_params() -> None:
    matched, handler = _call(
        "POST",
        "/stat-advisor",
        body={
            "outcome_type": "continuous",
            "group_count": 2,
            "normal": True,
            "paired": False,
        },
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert "Welch's t-test" in payload["primary_test"]
    assert payload["rationale_zh"]
    assert payload["rationale_en"]

    bad_bodies = [
        {"outcome_type": "unknown", "group_count": 2},
        {"outcome_type": "continuous", "group_count": 0},
        {"outcome_type": "continuous"},
        {"group_count": 2},
        {"outcome_type": "continuous", "group_count": 2, "paired": "no"},
        [],
        b"{broken",
    ]
    for body in bad_bodies:
        matched, handler = _call("POST", "/stat-advisor", body=body)
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


def test_stat_advisor_footnote_happy_path_and_invalid() -> None:
    matched, handler = _call(
        "POST",
        "/stat-advisor/footnote",
        body={
            "tests_used": ["Welch's t-test", "Chi-square test"],
            "alpha": 0.05,
            "two_sided": True,
            "fdr_method": "bh",
            "multiple_comparisons": 7,
            "lang": "en",
        },
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert "Table 1 footnote" in payload["footnote"]
    assert "Benjamini-Hochberg" in payload["footnote"]
    assert "across 7 comparisons" in payload["footnote"]

    bad_bodies = [
        {},
        {"tests_used": ["Welch's t-test"], "alpha": 2.0},
        {"tests_used": ["Welch's t-test"], "lang": "fr"},
        {"tests_used": [123]},
        [],
        b"{bad",
    ]
    for body in bad_bodies:
        matched, handler = _call(
            "POST", "/stat-advisor/footnote", body=body
        )
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


# ---------------------------------------------------------------------------
# Reporting checklist routes
# ---------------------------------------------------------------------------


def test_checklists_list_and_audit_happy_path() -> None:
    matched, handler = _call("GET", "/checklists")
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    ids = [item["id"] for item in payload["checklists"]]
    assert ids == ["strobe", "consort", "prisma", "arrive", "tripod_ai"]
    assert all("item_count" in item for item in payload["checklists"])

    text = (
        "Abstract: a cohort study.\n"
        "Background and rationale.\n"
        "Objectives and hypothesis.\n"
        "Study design: cohort.\n"
        "Setting and eligibility criteria.\n"
    )
    matched, handler = _call(
        "POST",
        "/checklists/audit",
        body={"text": text, "checklist_id": "strobe", "lang": "en"},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["checklist_id"] == "strobe"
    assert payload["present_count"] >= 1
    assert "EQUATOR Reporting Checklist Audit" in payload["markdown"]
    assert payload["markdown"].count("|") >= 8


def test_checklist_audit_unknown_and_invalid() -> None:
    matched, handler = _call(
        "POST",
        "/checklists/audit",
        body={"text": "anything", "checklist_id": "unknown"},
    )
    assert matched is True
    assert _last(handler)[0] == 404
    assert handler.responses[-1][1]["ok"] is False

    bad_bodies = [
        {"text": 123, "checklist_id": "strobe"},
        {"text": "x", "checklist_id": ""},
        {"text": "x", "checklist_id": 1},
        {"text": "x", "checklist_id": "strobe", "lang": "fr"},
        {},
        [],
        b"{bad",
    ]
    for body in bad_bodies:
        matched, handler = _call(
            "POST", "/checklists/audit", body=body
        )
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


# ---------------------------------------------------------------------------
# Bibliography routes
# ---------------------------------------------------------------------------

_BIBTEX = r"""
@article{Alpha2020,
  title = {A Synthetic Study},
  author = {Alpha, A.},
  journal = {Synthetic Journal},
  year = {2020},
  doi = {10.1234/abc},
}
"""

_DUP_BIBTEX = r"""
@article{Alpha2020,
  title = {A Synthetic Study},
  author = {Alpha, A.},
  journal = {Synthetic Journal},
  year = {2020},
  doi = {10.1234/abc},
}
@article{Beta2020,
  title = {A Synthetic Study},
  author = {Alpha, A.},
  journal = {Synthetic Journal},
  year = {2020},
  doi = {https://doi.org/10.1234/ABC},
}
"""

_RIS = (
    "TY  - JOUR\n"
    "AU  - Alpha, A.\n"
    "TI  - A Synthetic Study\n"
    "JF  - Synthetic Journal\n"
    "PY  - 2020\n"
    "DO  - 10.1234/abc\n"
    "ID  - Alpha2020\n"
    "ER  - \n"
)


def test_bib_audit_happy_path_bibtex_and_ris() -> None:
    matched, handler = _call(
        "POST",
        "/bib-audit",
        body={"format": "bibtex", "content": _BIBTEX},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["total_entries"] == 1
    assert payload["missing_fields"] == []

    matched, handler = _call(
        "POST",
        "/bib-audit",
        body={
            "format": "ris",
            "content": _RIS,
            "manuscript_text": r"See \cite{Alpha2020}.",
        },
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["total_entries"] == 1
    assert payload["missing_in_bib"] == []
    assert payload["uncited_in_manuscript"] == []


def test_bib_audit_reports_manuscript_mismatch() -> None:
    matched, handler = _call(
        "POST",
        "/bib-audit",
        body={
            "format": "bibtex",
            "content": _BIBTEX,
            "manuscript_text": r"Missing \cite{Missing2021}.",
        },
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is False
    assert payload["missing_in_bib"] == ["Missing2021"]
    assert payload["uncited_in_manuscript"] == ["Alpha2020"]


def test_bib_audit_invalid_bodies() -> None:
    bad_bodies = [
        {"format": "endnote", "content": _BIBTEX},
        {"format": "bibtex"},
        {"format": "bibtex", "content": 123},
        {"format": "bibtex", "content": _BIBTEX, "manuscript_text": 123},
        {},
        [],
        b"{bad",
    ]
    for body in bad_bodies:
        matched, handler = _call("POST", "/bib-audit", body=body)
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


def test_bib_deduplicate_happy_path_and_invalid() -> None:
    matched, handler = _call(
        "POST",
        "/bib-audit/deduplicate",
        body={"format": "bibtex", "content": _DUP_BIBTEX},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert len(payload["kept"]) == 1
    assert len(payload["removed"]) == 1
    assert payload["duplicate_groups"]

    matched, handler = _call(
        "POST",
        "/bib-audit/deduplicate",
        body={"format": "ris", "content": _RIS},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert len(payload["kept"]) == 1
    assert payload["removed"] == []

    bad_bodies = [
        {"format": "csl", "content": _BIBTEX},
        {"format": "bibtex", "content": None},
        {},
        [],
        b"{bad",
    ]
    for body in bad_bodies:
        matched, handler = _call(
            "POST", "/bib-audit/deduplicate", body=body
        )
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


# ---------------------------------------------------------------------------
# Sample-size routes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("two_means", {"mean_diff": 5.0, "sd": 10.0, "alpha": 0.05, "power": 0.8}),
        (
            "two_proportions",
            {"p1": 0.30, "p2": 0.50, "alpha": 0.05, "power": 0.8},
        ),
        (
            "paired_means",
            {"mean_diff": 5.0, "sd_diff": 10.0, "alpha": 0.05, "power": 0.8},
        ),
        (
            "survival_logrank",
            {"hr": 0.70, "event_prob": 0.50, "alpha": 0.05, "power": 0.8},
        ),
        (
            "single_proportion_ci",
            {"expected_prop": 0.50, "half_width": 0.05, "confidence": 0.95},
        ),
    ],
)
def test_sample_size_happy_paths(method: str, params: dict) -> None:
    matched, handler = _call(
        "POST",
        "/sample-size",
        body={"method": method, **params},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["method"] == method
    assert payload["n_group1"] >= 1
    assert payload["n_total"] >= payload["n_group1"]
    assert "Sample size justification" in payload["justification_en"]
    assert payload["justification_zh"]


def test_sample_size_invalid_params_and_bodies() -> None:
    bad_bodies = [
        {},
        {"method": "unknown"},
        {"method": "two_means"},
        {"method": "two_means", "mean_diff": 5.0, "sd": 10.0, "unknown": 1},
        {"method": "two_proportions", "p1": 0.5, "p2": 0.5},
        {"method": "two_means", "mean_diff": 5.0, "sd": -1.0},
        {"method": "paired_means", "mean_diff": 5.0, "sd_diff": 10.0, "power": 1.0},
        {"method": "single_proportion_ci", "expected_prop": 0.5, "half_width": 0},
        [],
        b"{bad",
    ]
    for body in bad_bodies:
        matched, handler = _call("POST", "/sample-size", body=body)
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


# ---------------------------------------------------------------------------
# Reproducibility audit route
# ---------------------------------------------------------------------------


def test_repro_audit_clean_python_and_r() -> None:
    matched, handler = _call(
        "POST",
        "/repro-audit",
        body={"source": "x = 1\nprint(x)\n"},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["passed"] is True
    assert payload["score"] == 100
    assert payload["language"] == "python"
    assert payload["filename"] == "analysis.py"
    assert payload["summary_zh"]
    assert payload["summary_en"]
    assert payload["findings"] == []

    matched, handler = _call(
        "POST",
        "/repro-audit",
        body={
            "source": "x <- 1 + 2\nprint(x)\n",
            "filename": "analysis.R",
        },
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["passed"] is True
    assert payload["score"] == 100
    assert payload["language"] == "r"
    assert payload["filename"] == "analysis.R"
    assert payload["findings"] == []


def test_repro_audit_hazardous_python_and_r() -> None:
    matched, handler = _call(
        "POST",
        "/repro-audit",
        body={"source": "import numpy as np\nx = np.random.rand(3)\nprint(x)\n"},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["passed"] is False
    assert payload["language"] == "python"
    assert payload["findings"]
    assert any(
        item["code"] == "missing_random_seed"
        for item in payload["findings"]
    )

    matched, handler = _call(
        "POST",
        "/repro-audit",
        body={
            "source": "x <- sample(1:10, 3)\nprint(x)\n",
            "filename": "analysis.R",
        },
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["passed"] is False
    assert payload["language"] == "r"
    assert payload["findings"]
    assert any(
        item["code"] == "missing_random_seed"
        for item in payload["findings"]
    )


def test_repro_audit_python_syntax_error_is_structured() -> None:
    matched, handler = _call(
        "POST",
        "/repro-audit",
        body={"source": "def broken(:\n    pass\n"},
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["passed"] is False
    assert payload["score"] == 0
    assert payload["language"] == "python"
    codes = [item["code"] for item in payload["findings"]]
    assert codes == ["syntax_error"]
    syntax_finding = payload["findings"][0]
    assert syntax_finding["severity"] == "high"
    assert syntax_finding["line"] >= 1
    assert syntax_finding["message_zh"]
    assert syntax_finding["message_en"]
    assert syntax_finding["fix_zh"]
    assert syntax_finding["fix_en"]


def test_repro_audit_rejects_bad_source_language_and_filename() -> None:
    bad_bodies = [
        {},
        {"source": None},
        {"source": 123},
        {"source": ["x = 1"]},
        {"source": "x = 1\n", "language": "julia"},
        {"source": "x = 1\n", "language": 123},
        {"source": "x = 1\n", "filename": "bad\nname.py"},
        {"source": "x = 1\n", "filename": "bad\x00name.py"},
        {"source": "x = 1\n", "filename": "bad\x7fname.py"},
        {"source": "x = 1\n", "filename": ""},
        {"source": "x = 1\n", "filename": 123},
        {"source": "x" * 2_000_001},
    ]
    for body in bad_bodies:
        matched, handler = _call("POST", "/repro-audit", body=body)
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


def test_repro_audit_rejects_malformed_json_body() -> None:
    for body in ([], "not-an-object", b"{broken json"):
        matched, handler = _call("POST", "/repro-audit", body=body)
        assert matched is True
        status, payload = _last(handler)
        assert status == 400, (body, status, payload)
        assert payload["ok"] is False


def test_repro_audit_accepts_explicit_language_without_extension() -> None:
    matched, handler = _call(
        "POST",
        "/repro-audit",
        body={
            "source": "x <- 1 + 2\nprint(x)\n",
            "filename": "snippet",
            "language": "R",
        },
    )
    assert matched is True
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["passed"] is True
    assert payload["language"] == "r"


# ---------------------------------------------------------------------------
# Router dispatch
# ---------------------------------------------------------------------------


def test_router_dispatches_osd_toolkit_prefix(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    _write_figure(workspace)
    cfg = _cfg(tmp_path)

    handler = _ToolkitRouteHandler()
    assert (
        router.handle(
            handler,
            "GET",
            "/osd/toolkit/journals",
            {},
            cfg,
            None,
            None,
        )
        is True
    )
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert len(payload["journals"]) == 6

    handler = _ToolkitRouteHandler({"path": "figure.png"})
    assert (
        router.handle(
            handler,
            "POST",
            "/osd/toolkit/journals/audit",
            {},
            cfg,
            None,
            None,
        )
        is True
    )
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["audit"]["status"] == "pass"

    handler = _ToolkitRouteHandler()
    assert (
        router.handle(
            handler,
            "GET",
            "/osd/toolkit/checklists",
            {},
            cfg,
            None,
            None,
        )
        is True
    )
    status, payload = _last(handler)
    assert status == 200
    assert len(payload["checklists"]) == 5

    handler = _ToolkitRouteHandler(
        {
            "outcome_type": "binary",
            "group_count": 2,
        }
    )
    assert (
        router.handle(
            handler,
            "POST",
            "/osd/toolkit/stat-advisor",
            {},
            cfg,
            None,
            None,
        )
        is True
    )
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True


def test_router_dispatches_osd_toolkit_repro_audit() -> None:
    handler = _ToolkitRouteHandler(
        {
            "source": "import random\nprint(random.random())\n",
            "filename": "analysis.py",
        }
    )
    assert (
        router.handle(
            handler,
            "POST",
            "/osd/toolkit/repro-audit",
            {},
            None,
            None,
            None,
        )
        is True
    )
    status, payload = _last(handler)
    assert status == 200
    assert payload["ok"] is True
    assert payload["passed"] is False
    assert payload["language"] == "python"
    assert payload["findings"]


def test_router_returns_false_for_unmatched_toolkit_paths() -> None:
    for method, sub in (
        ("GET", "/osd/toolkit"),
        ("GET", "/osd/toolkit/unknown"),
        ("POST", "/osd/toolkit/journals"),
    ):
        handler = _ToolkitRouteHandler()
        matched = router.handle(
            handler,
            method,
            sub,
            {},
            None,
            None,
            None,
        )
        assert matched is False
        assert handler.responses == []
