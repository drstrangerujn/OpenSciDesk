"""Tests for curated biomedical research workflow templates."""

from __future__ import annotations

import ast
import copy
import subprocess
import sys
from pathlib import Path

import pytest

from openscidesk import research_templates

REPO = Path(__file__).resolve().parents[1]

EXPECTED_IDS = {
    "clinical_baseline_table1",
    "survival_km_cox",
    "differential_expression_volcano",
    "single_cell_qc_cluster",
    "diagnostic_roc_calibration",
    "manuscript_revision_audit",
}

REQUIRED_FIELDS = {
    "id",
    "title_zh",
    "title_en",
    "summary_zh",
    "summary_en",
    "category",
    "language",
    "required_packages",
    "methodology_guards",
    "starter_code",
    "expected_deliverables",
}

CORE_GUARD_IDS = {
    "effect_size_ci",
    "association_not_causality",
    "qc_batch_missingness",
    "preserve_null_results",
    "publication_figure_export",
    "no_fabricated_values",
    "multiple_testing",
}


def test_catalog_validates_and_contains_expected_templates() -> None:
    assert research_templates.validate_research_templates() == []
    assert set(research_templates.RESEARCH_TEMPLATES) == EXPECTED_IDS
    for template_id, template in research_templates.RESEARCH_TEMPLATES.items():
        assert REQUIRED_FIELDS <= set(template)
        assert template["id"] == template_id
        assert template["category"] in (
            research_templates.RESEARCH_TEMPLATE_CATEGORIES
        )
        assert template["language"] in (
            research_templates.RESEARCH_TEMPLATE_LANGUAGES
        )
        assert template["expected_deliverables"]
        assert template["methodology_guards"]
        assert isinstance(template["required_packages"], list)


def test_python_starter_code_parses_with_ast_and_has_todos() -> None:
    python_templates = [
        template
        for template in research_templates.RESEARCH_TEMPLATES.values()
        if template["language"] == "python"
    ]
    assert len(python_templates) == 5
    for template in python_templates:
        ast.parse(template["starter_code"])
        assert "TODO" in template["starter_code"]
        assert template["required_packages"]


def test_checklist_template_shape() -> None:
    checklist = research_templates.get_research_template(
        "manuscript_revision_audit"
    )
    assert checklist["category"] == "writing"
    assert checklist["language"] == "checklist"
    assert checklist["required_packages"] == []
    assert "TODO" in checklist["starter_code"]
    assert "- [ ]" in checklist["starter_code"]


def test_template_specific_categories_packages_and_figure_guards() -> None:
    clinical = research_templates.get_research_template(
        "clinical_baseline_table1"
    )
    assert clinical["category"] == "clinical_stats"
    assert clinical["language"] == "python"
    assert {"pandas", "scipy", "statsmodels"} <= set(
        clinical["required_packages"]
    )

    survival = research_templates.get_research_template("survival_km_cox")
    assert survival["category"] == "clinical_stats"
    assert {"pandas", "lifelines", "matplotlib"} <= set(
        survival["required_packages"]
    )
    assert "pdf.fonttype" in survival["starter_code"]
    assert "svg.fonttype" in survival["starter_code"]
    assert "dpi=300" in survival["starter_code"]

    de = research_templates.get_research_template(
        "differential_expression_volcano"
    )
    assert de["category"] == "omics"
    assert {"pandas", "numpy", "scipy", "matplotlib"} <= set(
        de["required_packages"]
    )

    single_cell = research_templates.get_research_template(
        "single_cell_qc_cluster"
    )
    assert single_cell["category"] == "omics"
    assert {"scanpy", "anndata", "matplotlib"} <= set(
        single_cell["required_packages"]
    )

    roc = research_templates.get_research_template(
        "diagnostic_roc_calibration"
    )
    assert roc["category"] == "modeling"
    assert {"numpy", "pandas", "scikit-learn", "matplotlib"} <= set(
        roc["required_packages"]
    )


def test_list_returns_deep_copies() -> None:
    listed = research_templates.list_research_templates()
    assert [item["id"] for item in listed] == list(
        research_templates.RESEARCH_TEMPLATES
    )
    listed[0]["title_zh"] = "mutated"
    listed[0]["required_packages"].append("evil-package")
    listed[0]["methodology_guards"][0]["en"] = "mutated guard"
    listed[0]["methodology_guards"].clear()
    listed[0]["expected_deliverables"].append("mutated deliverable")
    original = research_templates.RESEARCH_TEMPLATES[listed[0]["id"]]
    assert original["title_zh"] != "mutated"
    assert "evil-package" not in original["required_packages"]
    assert original["methodology_guards"]
    assert original["methodology_guards"][0]["en"] != "mutated guard"
    assert "mutated deliverable" not in original["expected_deliverables"]


def test_get_returns_deep_copy_and_rejects_unknown_id() -> None:
    template = research_templates.get_research_template("survival_km_cox")
    assert template == research_templates.RESEARCH_TEMPLATES["survival_km_cox"]
    template["starter_code"] = "mutated"
    template["methodology_guards"][0]["zh"] = "mutated"
    template["expected_deliverables"].clear()
    original = research_templates.RESEARCH_TEMPLATES["survival_km_cox"]
    assert original["starter_code"] != "mutated"
    assert original["methodology_guards"][0]["zh"] != "mutated"
    assert original["expected_deliverables"]

    with pytest.raises(KeyError):
        research_templates.get_research_template("does_not_exist")
    with pytest.raises(KeyError):
        research_templates.get_research_template("")
    with pytest.raises(KeyError):
        research_templates.get_research_template(None)  # type: ignore[arg-type]


def test_list_filtering_by_category_and_language() -> None:
    clinical = research_templates.list_research_templates(
        category="clinical_stats"
    )
    assert {item["id"] for item in clinical} == {
        "clinical_baseline_table1",
        "survival_km_cox",
    }
    assert all(item["category"] == "clinical_stats" for item in clinical)

    omics = research_templates.list_research_templates(category="omics")
    assert {item["id"] for item in omics} == {
        "differential_expression_volcano",
        "single_cell_qc_cluster",
    }

    modeling = research_templates.list_research_templates(category="modeling")
    assert [item["id"] for item in modeling] == ["diagnostic_roc_calibration"]

    writing = research_templates.list_research_templates(category="writing")
    assert [item["id"] for item in writing] == ["manuscript_revision_audit"]

    python_only = research_templates.list_research_templates(language="python")
    assert len(python_only) == 5
    assert all(item["language"] == "python" for item in python_only)

    checklist_only = research_templates.list_research_templates(
        language="checklist"
    )
    assert [item["id"] for item in checklist_only] == ["manuscript_revision_audit"]

    combined = research_templates.list_research_templates(
        category="omics", language="python"
    )
    assert {item["id"] for item in combined} == {
        "differential_expression_volcano",
        "single_cell_qc_cluster",
    }

    assert (
        research_templates.list_research_templates(
            category="writing", language="python"
        )
        == []
    )


def test_list_rejects_unknown_category_and_language() -> None:
    for bad_category in ("chemistry", "", "clinical", 123):
        with pytest.raises(ValueError):
            research_templates.list_research_templates(
                category=bad_category  # type: ignore[arg-type]
            )
    for bad_language in ("julia", "", "Python", 123):
        with pytest.raises(ValueError):
            research_templates.list_research_templates(
                language=bad_language  # type: ignore[arg-type]
            )


def test_render_prompt_zh_and_en_without_data_path() -> None:
    zh = research_templates.render_starter_prompt("survival_km_cox")
    assert "生存分析" in zh
    assert "方法学护栏" in zh
    assert "效应量" in zh and "95% 置信区间" in zh
    assert "交付物" in zh
    assert "Kaplan-Meier figure" in zh
    assert "TODO" in zh
    assert "```python" in zh
    assert "尚未提供数据路径" in zh

    en = research_templates.render_starter_prompt("survival_km_cox", lang="en")
    assert "Survival Analysis" in en
    assert "Methodology guards" in en
    assert "95% confidence intervals" in en
    assert "Required deliverables" in en
    assert "Kaplan-Meier figure" in en
    assert "```python" in en
    assert "No data path provided yet" in en


def test_render_prompt_with_data_path_in_both_languages() -> None:
    zh = research_templates.render_starter_prompt(
        "clinical_baseline_table1", lang="zh", data_path="data/cohort.csv"
    )
    assert "`data/cohort.csv`" in zh
    assert "本地脱敏数据路径" in zh
    assert "尚未提供数据路径" not in zh

    en = research_templates.render_starter_prompt(
        "clinical_baseline_table1",
        lang="en",
        data_path="  /lab/private/cohort_2026.csv  ",
    )
    assert "`/lab/private/cohort_2026.csv`" in en
    assert "  /lab/private" not in en
    assert "local de-identified data path" in en


def test_render_prompt_checklist_language_fence_and_sections() -> None:
    zh = research_templates.render_starter_prompt(
        "manuscript_revision_audit", lang="zh"
    )
    assert "论文修回" in zh
    assert "```checklist" in zh
    assert "pdf.fonttype=42" in zh
    assert "300-DPI" in zh or "300-DPI PNG" in zh
    assert "无（纯文本核查清单）" in zh

    en = research_templates.render_starter_prompt(
        "manuscript_revision_audit", lang="en"
    )
    assert "```checklist" in en
    assert "none (plain-text audit checklist)" in en
    assert "negative" in en.lower() and "null" in en.lower()


def test_render_prompt_rejects_invalid_language_and_template_id() -> None:
    with pytest.raises(ValueError):
        research_templates.render_starter_prompt("survival_km_cox", lang="fr")
    with pytest.raises(ValueError):
        research_templates.render_starter_prompt("survival_km_cox", lang="")
    with pytest.raises(KeyError):
        research_templates.render_starter_prompt("unknown_template")


def test_render_prompt_rejects_control_chars_and_path_injection() -> None:
    bad_paths = [
        "",
        "   ",
        "data/cohort.csv\nrm -rf /",
        "data/cohort.csv\rreturn",
        "data/cohort\x00.csv",
        "data/cohort\x7f.csv",
        "data/cohort\u2028.csv",
        "data/../secret.csv",
        "..",
        "../../etc/passwd",
        "data;whoami",
        "data|cat",
        "data$(whoami)",
        "data`id`",
        "data>out",
        "data<in",
        "data && rm",
        "data\\..\\secret.csv",
        "x" * 513,
    ]
    for bad_path in bad_paths:
        with pytest.raises(ValueError):
            research_templates.render_starter_prompt(
                "survival_km_cox", data_path=bad_path
            )
    with pytest.raises(ValueError):
        research_templates.render_starter_prompt(
            "survival_km_cox", data_path=123  # type: ignore[arg-type]
        )
    # Absolute and Windows-style local paths without traversal remain valid.
    ok_zh = research_templates.render_starter_prompt(
        "survival_km_cox", data_path="C:\\lab data\\cohort.csv"
    )
    assert "`C:\\lab data\\cohort.csv`" in ok_zh
    ok_en = research_templates.render_starter_prompt(
        "survival_km_cox", lang="en", data_path="/data/deid/cohort.csv"
    )
    assert "`/data/deid/cohort.csv`" in ok_en


def test_scientific_rigor_guards_present_across_all_templates() -> None:
    for template_id in EXPECTED_IDS:
        template = research_templates.get_research_template(template_id)
        guards = template["methodology_guards"]
        guard_ids = {guard["id"] for guard in guards}
        assert CORE_GUARD_IDS <= guard_ids
        combined_en = " ".join(guard["en"] for guard in guards)
        combined_zh = " ".join(guard["zh"] for guard in guards)
        for token in (
            "effect sizes",
            "95% confidence intervals",
            "causality",
            "cross-sectional",
            "quality control",
            "batch effects",
            "missingness",
            "negative",
            "null",
            "limitations",
            "pdf.fonttype=42",
            'svg.fonttype="none"',
            "300-DPI",
            "Arial",
            "DejaVu Sans",
        ):
            assert token in combined_en, f"{token!r} missing from {template_id}"
        for token in (
            "效应量",
            "95% 置信区间",
            "因果",
            "横断面",
            "批次效应",
            "缺失",
            "阴性",
            "局限性",
            "pdf.fonttype=42",
            "300-DPI",
            "Arial",
        ):
            assert token in combined_zh, f"{token!r} missing from {template_id}"


def test_validate_reports_broken_catalog_entries() -> None:
    original = copy.deepcopy(research_templates.RESEARCH_TEMPLATES)
    try:
        broken = copy.deepcopy(original["survival_km_cox"])
        broken.pop("title_en")
        broken["category"] = "not-a-category"
        broken["language"] = "python"
        broken["required_packages"] = []
        broken["methodology_guards"] = [
            {"id": "effect_size_ci", "zh": "", "en": ""}
        ]
        broken["starter_code"] = "def broken(:\n    pass\n"
        broken["expected_deliverables"] = []
        research_templates.RESEARCH_TEMPLATES["survival_km_cox"] = broken

        errors = research_templates.validate_research_templates()
        joined = "\n".join(errors)
        assert "missing required field 'title_en'" in joined
        assert "unknown category" in joined
        assert "python templates must declare required_packages" in joined
        assert "missing core methodology guards" in joined
        assert "failed ast.parse" in joined
        assert "expected_deliverables must be a non-empty list" in joined

        broken["language"] = "julia"
        joined = "\n".join(research_templates.validate_research_templates())
        assert "unknown language" in joined
    finally:
        research_templates.RESEARCH_TEMPLATES.clear()
        research_templates.RESEARCH_TEMPLATES.update(original)
    assert research_templates.validate_research_templates() == []


def test_module_imports_cleanly_with_pure_stdlib() -> None:
    script = (
        "import importlib, sys\n"
        "try:\n"
        "    importlib.import_module('pytest')\n"
        "except ModuleNotFoundError:\n"
        "    pass\n"
        "else:\n"
        "    raise SystemExit('isolation check failed: pytest importable')\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "mod = importlib.import_module('openscidesk.research_templates')\n"
        "assert mod.validate_research_templates() == []\n"
        "assert len(mod.list_research_templates()) == 6\n"
        "assert mod.render_starter_prompt('survival_km_cox', lang='en')\n"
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


_NO_BODY = object()


class _TemplateRouteHandler:
    def __init__(self, body: object = _NO_BODY) -> None:
        self._raw = {} if body is _NO_BODY else body
        self.responses: list[tuple[int, dict]] = []

    def _body(self) -> object:
        return self._raw

    def _json(self, payload: dict, status: int = 200) -> None:
        self.responses.append((status, payload))


def test_handle_get_list_and_filters() -> None:
    handler = _TemplateRouteHandler()
    assert (
        research_templates.handle(handler, "GET", "/", {}, None, None, None)
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["ok"] is True
    assert len(payload["templates"]) == 6

    handler = _TemplateRouteHandler()
    assert (
        research_templates.handle(
            handler,
            "GET",
            "/list",
            {"category": ["clinical_stats"]},
            None,
            None,
            None,
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert {
        template["id"] for template in payload["templates"]
    } == {"clinical_baseline_table1", "survival_km_cox"}

    handler = _TemplateRouteHandler()
    assert (
        research_templates.handle(
            handler,
            "GET",
            "/list",
            {"category": "writing", "language": "checklist"},
            None,
            None,
            None,
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert [template["id"] for template in payload["templates"]] == [
        "manuscript_revision_audit"
    ]


@pytest.mark.parametrize(
    "query",
    [
        {"category": "chemistry"},
        {"category": ""},
        {"category": 123},
        {"language": "julia"},
        {"language": ["julia"]},
        {"category": ["bad"]},
    ],
)
def test_handle_list_rejects_invalid_filter_with_400(query: dict) -> None:
    handler = _TemplateRouteHandler()
    assert (
        research_templates.handle(
            handler, "GET", "/list", query, None, None, None
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 400
    assert payload["ok"] is False
    assert payload["error"]


def test_handle_render_valid_requests() -> None:
    handler = _TemplateRouteHandler(
        {
            "template_id": "survival_km_cox",
            "lang": "en",
            "data_path": "/data/deid/cohort.csv",
        }
    )
    assert (
        research_templates.handle(
            handler, "POST", "/render", {}, None, None, None
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["ok"] is True
    assert payload["template_id"] == "survival_km_cox"
    assert "Survival Analysis" in payload["prompt"]
    assert "`/data/deid/cohort.csv`" in payload["prompt"]
    assert "Methodology guards" in payload["prompt"]

    handler = _TemplateRouteHandler(
        {"template_id": "clinical_baseline_table1"}
    )
    assert (
        research_templates.handle(
            handler, "POST", "/render", {}, None, None, None
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["template_id"] == "clinical_baseline_table1"
    assert "临床基线" in payload["prompt"]
    assert "尚未提供数据路径" in payload["prompt"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        [],
        "not-an-object",
        b"{broken json",
        {"template_id": "unknown_template", "lang": "zh"},
        {"template_id": "", "lang": "zh"},
        {"template_id": 123, "lang": "zh"},
        {"template_id": "survival_km_cox\n", "lang": "zh"},
        {"template_id": "survival_km_cox", "lang": "fr"},
        {"template_id": "survival_km_cox", "lang": 1},
        {"template_id": "survival_km_cox", "lang": "zh", "data_path": 123},
        {
            "template_id": "survival_km_cox",
            "lang": "zh",
            "data_path": "data/cohort.csv\nrm -rf /",
        },
        {
            "template_id": "survival_km_cox",
            "lang": "zh",
            "data_path": "../secret.csv",
        },
    ],
)
def test_handle_render_rejects_invalid_or_unknown(body: object) -> None:
    handler = _TemplateRouteHandler(body)
    assert (
        research_templates.handle(
            handler, "POST", "/render", {}, None, None, None
        )
        is True
    )
    status, payload = handler.responses[-1]
    expected = 404 if body == {
        "template_id": "unknown_template",
        "lang": "zh",
    } else 400
    assert status == expected
    assert payload["ok"] is False
    assert payload["error"]


@pytest.mark.parametrize(
    ("method", "sub"),
    [
        ("POST", "/"),
        ("GET", "/render"),
        ("GET", "/unknown"),
        ("DELETE", "/list"),
        ("GET", "/list/extra"),
        ("GET", "/osd/templates"),
    ],
)
def test_handle_returns_false_for_unmatched_routes(
    method: str, sub: str
) -> None:
    handler = _TemplateRouteHandler()
    assert (
        research_templates.handle(
            handler, method, sub, {}, None, None, None
        )
        is False
    )
    assert handler.responses == []


def test_router_dispatches_osd_templates_prefix() -> None:
    from openscidesk import router

    handler = _TemplateRouteHandler()
    assert (
        router.handle(
            handler, "GET", "/osd/templates", {}, None, None, None
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["ok"] is True
    assert len(payload["templates"]) == 6

    handler = _TemplateRouteHandler()
    assert (
        router.handle(
            handler,
            "GET",
            "/osd/templates/list",
            {"category": "omics"},
            None,
            None,
            None,
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert {
        template["id"] for template in payload["templates"]
    } == {"differential_expression_volcano", "single_cell_qc_cluster"}

    handler = _TemplateRouteHandler(
        {"template_id": "manuscript_revision_audit", "lang": "en"}
    )
    assert (
        router.handle(
            handler,
            "POST",
            "/osd/templates/render",
            {},
            None,
            None,
            None,
        )
        is True
    )
    status, payload = handler.responses[-1]
    assert status == 200
    assert payload["template_id"] == "manuscript_revision_audit"


# ---------------------------------------------------------------------------
# Regressions: run the starter code on data with a known answer
# ---------------------------------------------------------------------------


def _run_starter(template_id: str, monkeypatch, tmp_path, **settings) -> None:
    monkeypatch.chdir(tmp_path)
    namespace: dict = {"__name__": "starter"}
    exec(research_templates.RESEARCH_TEMPLATES[template_id]["starter_code"], namespace)  # noqa: S102
    namespace.update(settings)
    namespace["main"]()


def test_table1_percentages_exclude_missing_values(monkeypatch, tmp_path) -> None:
    pd = pytest.importorskip("pandas")
    pytest.importorskip("scipy")
    data = tmp_path / "cohort.csv"
    pd.DataFrame(
        {
            "arm": ["a"] * 4 + ["b"] * 4,
            "sex": ["F", "F", "M", None, "F", "M", None, None],
            "lab": ["1", "2", "<5", "4", "5", "6", "7", "8"],
        }
    ).to_csv(data, index=False)
    _run_starter(
        "clinical_baseline_table1",
        monkeypatch,
        tmp_path,
        DATA_PATH=data,
        GROUP_COL="arm",
        CONTINUOUS_COLS=["lab"],
        CATEGORICAL_COLS=["sex"],
    )
    table = pd.read_csv(tmp_path / "results" / "table1_baseline.csv").set_index("variable")
    # Five of eight have a recorded sex: 3 F, 2 M.  Arm a: 2 F, 1 M.  Arm b: 1 F, 1 M.
    female = table.loc["sex = F"]
    assert list(female[["overall", "group_1", "group_2"]]) == ["3 (60.0%)", "2 (66.7%)", "1 (50.0%)"]
    assert table.loc["sex = M", "overall"] == "2 (40.0%)"
    assert female["missing_n"] == 3
    # "<5" is left out of the median, so it has to be counted as missing.
    assert table.loc["lab", "missing_n"] == 1


def test_cox_model_reports_the_adjusted_group_hazard_ratio(monkeypatch, tmp_path) -> None:
    pd = pytest.importorskip("pandas")
    pytest.importorskip("lifelines")
    rows = [
        {"t": 1.0 + index * (1.0 if arm == "drug" else 2.0), "e": 1, "arm": arm, "age": index % 5}
        for arm in ("ctl", "drug")
        for index in range(20)
    ]
    data = tmp_path / "survival.csv"
    pd.DataFrame(rows).to_csv(data, index=False)
    _run_starter(
        "survival_km_cox",
        monkeypatch,
        tmp_path,
        DATA_PATH=data,
        TIME_COL="t",
        EVENT_COL="e",
        GROUP_COL="arm",
        COVARIATES=["age"],
    )
    ratios = pd.read_csv(tmp_path / "results" / "cox_hazard_ratios.csv", index_col=0)
    assert set(ratios.index) == {"arm: drug vs ctl", "age"}
    assert ratios.loc["arm: drug vs ctl", "exp(coef)"] > 1  # the drug arm fails sooner


def test_volcano_labels_work_with_ordinary_column_names(monkeypatch, tmp_path) -> None:
    pd = pytest.importorskip("pandas")
    pytest.importorskip("matplotlib")
    data = tmp_path / "de.csv"
    pd.DataFrame({"gene name": ["a", "b"], "log2.FC": [2, -2], "P Value": [1e-5, 1e-4]}).to_csv(
        data, index=False
    )
    _run_starter(
        "differential_expression_volcano",
        monkeypatch,
        tmp_path,
        DATA_PATH=data,
        GENE_COL="gene name",
        LOG2FC_COL="log2.FC",
        PVALUE_COL="P Value",
        ABS_LOG2FC_CUTOFF=1.0,
        FDR_CUTOFF=0.05,
        LABEL_TOP_N=2,
    )
    assert (tmp_path / "results" / "de_volcano.pdf").is_file()


def test_single_cell_markers_use_unscaled_expression_of_all_genes() -> None:
    code = research_templates.RESEARCH_TEMPLATES["single_cell_qc_cluster"]["starter_code"]
    steps = ["sc.pp.log1p(", "adata.raw = adata", 'adata.var["highly_variable"]', "sc.pp.scale(", "use_raw=True"]
    positions = [code.index(step) for step in steps]
    assert positions == sorted(positions)
