"""Every Python starter script runs on synthetic data with answers known by hand."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from openscidesk import research_templates

pd = pytest.importorskip("pandas")
np = pytest.importorskip("numpy")


def _run(template_id: str, monkeypatch, tmp_path: Path, data, **settings) -> Path:
    path = tmp_path / ("in.h5ad" if hasattr(data, "write_h5ad") else "in.csv")
    if path.suffix == ".h5ad":
        data.write_h5ad(path)
    else:
        data.to_csv(path, index=False)
    monkeypatch.chdir(tmp_path)
    namespace: dict = {"__name__": "starter"}
    code = research_templates.RESEARCH_TEMPLATES[template_id]["starter_code"]
    exec(code, namespace)  # noqa: S102 — the code under test
    namespace.update(settings, DATA_PATH=path)
    namespace["main"]()
    return tmp_path / "results"


def _figure(results: Path, stem: str) -> None:
    for suffix in ("pdf", "svg", "png"):
        assert (results / f"{stem}.{suffix}").stat().st_size > 1000


def _cohort(counts: dict[str, dict[str, int]]):
    return pd.DataFrame(
        [
            {"arm": arm, "level": level, "x": index % 7}
            for arm, levels in counts.items()
            for level, n in levels.items()
            for index in range(n)
        ]
    )


def _table1(monkeypatch, tmp_path, data):
    pytest.importorskip("scipy")
    results = _run(
        "clinical_baseline_table1", monkeypatch, tmp_path, data,
        GROUP_COL="arm", CONTINUOUS_COLS=["x"], CATEGORICAL_COLS=["level"],
    )
    table = pd.read_csv(results / "table1_baseline.csv", keep_default_na=True)
    return results, table.set_index("variable")


@pytest.mark.parametrize(
    ("counts", "test", "p_value", "smd"),
    [
        # chi2 = 4 with 1 df; (0.6 - 0.4) / sqrt(0.24)
        ({"a": {"no": 30, "yes": 20}, "b": {"no": 20, "yes": 30}},
         "Pearson chi-square", 0.0455003, 0.4082483),
        # Expected counts below 5; two-sided Fisher p = 176 / 1716
        ({"a": {"no": 6, "yes": 1}, "b": {"no": 2, "yes": 4}},
         "Fisher exact", 0.1025641, None),
        # chi2 = 2 * 100/40 + 0 + 2 * 100/30 = 11.667, p = exp(-chi2 / 2) with 2 df.
        # SMD: difference (0, 0.2), mean covariance [[.21, -.09], [-.09, .20]],
        # so sqrt(0.2 ** 2 * 0.21 / 0.0339).
        ({"a": {"1": 50, "2": 30, "3": 20}, "b": {"1": 30, "2": 30, "3": 40}},
         "Pearson chi-square", 0.0029283, 0.4977827),
        ({"a": {"1": 5, "2": 5}, "b": {"1": 5, "2": 5}}, "Pearson chi-square", 1.0, 0.0),
    ],
)
def test_table1_tests_each_categorical_variable_once(
    monkeypatch, tmp_path, counts, test, p_value, smd
):
    _results, table = _table1(monkeypatch, tmp_path, _cohort(counts))
    row = table.loc["level"]
    assert row["test"] == test
    assert row["p_value"] == pytest.approx(p_value, abs=1e-6)
    if smd is not None:
        assert row["effect_size_smd"] == pytest.approx(smd, abs=1e-6)
    levels = table[table.index.str.startswith("level = ")]
    assert levels["p_value"].isna().all()


def test_table1_sparse_and_one_level_variables_say_so(monkeypatch, tmp_path):
    data = _cohort({"a": {"1": 2, "2": 9, "3": 1}, "b": {"1": 1, "2": 8, "3": 2}})
    _results, table = _table1(monkeypatch, tmp_path, data)
    assert table.loc["level", "test"] == "Pearson chi-square (expected count < 5)"
    data["level"] = "same"
    _results, table = _table1(monkeypatch, tmp_path, data)
    assert table.loc["level", "test"] == "not tested (one level)"
    assert pd.isna(table.loc["level", "p_value"])


def test_table1_names_the_groups_and_leaves_ungrouped_rows_out(monkeypatch, tmp_path):
    data = _cohort({"drug": {"no": 3, "yes": 1}, "placebo": {"no": 2, "yes": 2}})
    stray = pd.DataFrame({"arm": [None] * 4, "level": ["yes"] * 4, "x": [1000] * 4})
    results, table = _table1(monkeypatch, tmp_path, pd.concat([stray, data]))
    assert list(table.loc["arm", ["overall", "group_1", "group_2"]]) == [
        "all (n=8)", "drug (n=4)", "placebo (n=4)",
    ]
    assert table.loc["level = yes", "overall"] == "3 (37.5%)"
    assert table.loc["x", "overall"] == "0.50 [0.00, 1.00]"
    with (results / "table1_qc_overview.csv").open(newline="") as handle:
        (qc,) = csv.DictReader(handle)
    assert (qc["n_rows"], qc["missing_group"]) == ("12", "4")


def _survival(**extra):
    n = 60
    data = {
        "t": [1.0 + (i * 7 % 23) for i in range(n)],
        "e": [int(i % 4 != 0) for i in range(n)],
        "arm": ["ctl" if i % 2 else "drug" for i in range(n)],
        "age": [50 + i % 11 for i in range(n)],
        "sex": ["F" if i % 3 else "M" for i in range(n)],
        "stage": ["I", "II", "III", "II", "I"] * 12,
    }
    return pd.DataFrame({**data, **extra})


def _run_survival(monkeypatch, tmp_path, data, covariates=("age",)):
    pytest.importorskip("lifelines")
    return _run(
        "survival_km_cox", monkeypatch, tmp_path, data,
        TIME_COL="t", EVENT_COL="e", GROUP_COL="arm", COVARIATES=list(covariates),
    )


def test_cox_accepts_text_covariates_against_their_first_level(monkeypatch, tmp_path):
    results = _run_survival(monkeypatch, tmp_path, _survival(), ("age", "sex", "stage"))
    _figure(results, "km_survival")
    text = pd.read_csv(results / "cox_hazard_ratios.csv", index_col=0)
    assert set(text.index) == {
        "arm: ctl vs drug", "age", "sex_M", "stage_II", "stage_III",
    }
    # The same model with the columns coded by hand.
    by_hand = _survival()
    by_hand["sex"] = (by_hand["sex"] == "M").astype(int)
    by_hand["two"] = (by_hand["stage"] == "II").astype(int)
    by_hand["three"] = (by_hand["stage"] == "III").astype(int)
    results = _run_survival(monkeypatch, tmp_path, by_hand, ("age", "sex", "two", "three"))
    numbers = pd.read_csv(results / "cox_hazard_ratios.csv", index_col=0)
    assert list(text["exp(coef)"]) == pytest.approx(list(numbers["exp(coef)"]), rel=1e-6)


def test_patients_without_a_group_get_no_survival_curve(monkeypatch, tmp_path):
    arms = [None if i < 6 else "ctl" if i % 2 else "drug" for i in range(60)]
    results = _run_survival(monkeypatch, tmp_path, _survival(arm=arms))
    figure = (results / "km_survival.svg").read_text(encoding="utf-8")
    assert ">ctl<" in figure and ">drug<" in figure and ">nan<" not in figure
    counts = pd.read_csv(results / "survival_qc_by_group.csv")
    assert counts["count"].sum() == 60  # still reported


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"e": [0] * 60}, "No events recorded"),
        ({"age": [None if i % 2 else 50 + i for i in range(60)]}, "Complete cases lack a group"),
    ],
)
def test_impossible_survival_models_say_why(monkeypatch, tmp_path, extra, message):
    with pytest.raises(ValueError, match=message):
        _run_survival(monkeypatch, tmp_path, _survival(**extra))


def test_volcano_adjusts_and_counts_by_hand(monkeypatch, tmp_path):
    pytest.importorskip("matplotlib")
    data = pd.DataFrame(
        {
            "gene": ["a", "b", "c", "d", "e", "f"],
            "fc": [2.0, -3.0, 0.2, 1.5, -1.2, 9.0],
            "p": [0.001, 0.0, 0.002, 0.04, 0.5, None],
        }
    )
    results = _run(
        "differential_expression_volcano", monkeypatch, tmp_path, data,
        GENE_COL="gene", LOG2FC_COL="fc", PVALUE_COL="p",
        ABS_LOG2FC_CUTOFF=1.0, FDR_CUTOFF=0.05, LABEL_TOP_N=2,
    )
    _figure(results, "de_volcano")
    table = pd.read_csv(results / "de_results_with_fdr.csv").set_index("gene")
    assert list(table["fdr_bh"]) == pytest.approx([0.0025, 0.0, 0.002 * 5 / 3, 0.05, 0.5])
    assert list(table["direction"]) == [
        "up", "down", "not_significant", "up", "not_significant",
    ]
    assert np.isfinite(table["neg_log10_fdr"]).all()


def test_roc_metrics_by_hand_and_one_class_is_refused(monkeypatch, tmp_path):
    pytest.importorskip("sklearn")
    data = pd.DataFrame({"y": [0, 0, 1, 1] * 5, "s": [0.1, 0.4, 0.35, 0.8] * 5})
    settings = {"OUTCOME_COL": "y", "SCORE_COL": "s", "N_BOOTSTRAP": 200}
    results = _run("diagnostic_roc_calibration", monkeypatch, tmp_path, data, **settings)
    _figure(results, "roc_calibration")
    metrics = pd.read_csv(results / "roc_metrics.csv").set_index("metric")["value"]
    assert metrics["auc"] == pytest.approx(0.75)
    assert metrics["brier_score"] == pytest.approx((0.01 + 0.16 + 0.4225 + 0.04) / 4)
    assert metrics["auc_ci_low"] < 0.75 < metrics["auc_ci_high"]
    missing = pd.read_csv(results / "roc_missingness.csv", index_col=0)
    assert list(missing.index) == ["s", "y"]
    data["y"] = 1
    with pytest.raises(ValueError, match="both cases"):
        _run("diagnostic_roc_calibration", monkeypatch, tmp_path, data, **settings)


def test_single_cell_workflow_separates_two_cell_types(monkeypatch, tmp_path):
    pytest.importorskip("scanpy")
    pytest.importorskip("leidenalg")
    anndata = pytest.importorskip("anndata")
    rng = np.random.default_rng(1)
    kind = np.arange(120) % 2
    rates = np.ones((120, 200))
    rates[kind == 0, 20:40] = 15
    rates[kind == 1, 40:60] = 15
    genes = [f"MT-{i}" if i < 5 else f"gene{i}" for i in range(200)]
    data = anndata.AnnData(
        rng.poisson(rates).astype("float32"),
        obs=pd.DataFrame({"batch": ["s1"] * 60 + ["s2"] * 60}, index=[f"c{i}" for i in range(120)]),
        var=pd.DataFrame(index=genes),
    )
    results = _run(
        "single_cell_qc_cluster", monkeypatch, tmp_path, data,
        SAMPLE_COL="batch", MIN_GENES=10, MIN_COUNTS=10, MAX_MITO_PCT=50, RESOLUTION=0.2,
    )
    _figure(results, "sc_umap_qc_clusters")
    markers = pd.read_csv(results / "sc_leiden_markers.csv")
    top = markers.groupby("group").head(10)
    assert top["group"].nunique() == 2
    sides = {
        frozenset(20 <= int(name[4:]) < 40 for name in rows["names"])
        for _group, rows in top.groupby("group")
    }
    assert sides == {frozenset({True}), frozenset({False})}


def test_every_python_template_is_run_here():
    source = Path(__file__).read_text(encoding="utf-8")
    for template_id, template in research_templates.RESEARCH_TEMPLATES.items():
        assert template["language"] != "python" or f'"{template_id}"' in source
