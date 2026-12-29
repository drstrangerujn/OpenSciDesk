"""Tests for the deterministic clinical statistical test advisor."""

from __future__ import annotations

import math

import pytest

from openscidesk import stat_advisor
from openscidesk.stat_advisor import format_table1_footnote, recommend_stat_test

OUTCOME_TYPES = (
    "continuous",
    "binary",
    "categorical",
    "ordinal",
    "survival",
    "count",
    "correlation",
)

REQUIRED_RESULT_KEYS = {
    "primary_test",
    "alternative_tests",
    "effect_size_metric",
    "assumptions_to_check",
    "python_call_hint",
    "r_call_hint",
    "rationale_zh",
    "rationale_en",
    "guards",
}


def _codes(result: dict) -> set[str]:
    return {guard["code"] for guard in result["guards"]}


def _assert_well_formed(result: dict) -> None:
    assert REQUIRED_RESULT_KEYS.issubset(result)
    assert isinstance(result["primary_test"], str) and result["primary_test"].strip()
    assert isinstance(result["alternative_tests"], list)
    assert all(isinstance(item, str) and item.strip() for item in result["alternative_tests"])
    assert "95% CI" in result["effect_size_metric"]
    assert isinstance(result["assumptions_to_check"], list) and result["assumptions_to_check"]
    assert isinstance(result["python_call_hint"], str) and result["python_call_hint"].strip()
    assert isinstance(result["r_call_hint"], str) and result["r_call_hint"].strip()
    assert isinstance(result["rationale_zh"], str) and result["rationale_zh"].strip()
    assert isinstance(result["rationale_en"], str) and result["rationale_en"].strip()
    assert any("\u4e00" <= char <= "\u9fff" for char in result["rationale_zh"])
    assert isinstance(result["guards"], list) and result["guards"]
    for guard in result["guards"]:
        assert set(guard) == {"code", "severity", "message_zh", "message_en"}
        assert guard["code"].strip()
        assert guard["severity"].strip()
        assert guard["message_zh"].strip()
        assert guard["message_en"].strip()
    assert "effect_size_and_ci" in _codes(result)


def test_module_exports_public_api() -> None:
    assert "recommend_stat_test" in stat_advisor.__all__
    assert "format_table1_footnote" in stat_advisor.__all__


# ---------------------------------------------------------------------------
# Continuous outcome advice
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"normal": True}, "One-sample t-test"),
        ({"normal": False}, "Wilcoxon signed-rank"),
        ({"normal": None, "min_group_n": 10}, "Wilcoxon signed-rank"),
        ({"normal": None, "min_group_n": 20}, "One-sample t-test"),
        ({"normal": None}, "One-sample t-test"),
    ],
)
def test_continuous_one_group(kwargs: dict, expected: str) -> None:
    result = recommend_stat_test("continuous", 1, **kwargs)
    _assert_well_formed(result)
    assert expected in result["primary_test"]


@pytest.mark.parametrize(
    ("kwargs", "expected", "forbidden_primary"),
    [
        ({"normal": True}, "Welch's t-test", "Student"),
        ({"normal": True, "equal_variance": False}, "Welch's t-test", "Student"),
        ({"normal": True, "equal_variance": True}, "Student's t-test", "Welch"),
        ({"normal": False}, "Mann-Whitney U", "Welch"),
        ({"normal": None, "min_group_n": 14}, "Mann-Whitney U", "Welch"),
        ({"normal": None, "min_group_n": 15}, "Welch's t-test", "Mann-Whitney"),
        ({"normal": None}, "Welch's t-test", "Mann-Whitney"),
    ],
)
def test_continuous_two_independent_groups(
    kwargs: dict, expected: str, forbidden_primary: str
) -> None:
    result = recommend_stat_test("continuous", 2, **kwargs)
    _assert_well_formed(result)
    assert expected in result["primary_test"]
    assert forbidden_primary not in result["primary_test"]
    combined = result["primary_test"] + " " + " ".join(result["alternative_tests"])
    assert "Mann-Whitney" in combined


def test_student_ttest_only_when_equal_variance_explicitly_true() -> None:
    explicit = recommend_stat_test("continuous", 2, normal=True, equal_variance=True)
    default = recommend_stat_test("continuous", 2, normal=True)
    false_flag = recommend_stat_test("continuous", 2, normal=True, equal_variance=False)
    assert explicit["primary_test"] == "Student's t-test"
    assert default["primary_test"] == "Welch's t-test"
    assert false_flag["primary_test"] == "Welch's t-test"
    assert "equal_var=True" in explicit["python_call_hint"]
    assert "equal_var=False" in default["python_call_hint"]
    assert "var.equal = TRUE" in explicit["r_call_hint"]
    assert "var.equal = FALSE" in default["r_call_hint"]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"paired": True, "normal": True}, "Paired t-test"),
        ({"paired": True, "normal": False}, "Wilcoxon signed-rank"),
        ({"paired": True, "normal": None, "min_group_n": 10}, "Wilcoxon signed-rank"),
        ({"paired": True, "normal": None, "min_group_n": 25}, "Paired t-test"),
    ],
)
def test_continuous_two_paired_groups(kwargs: dict, expected: str) -> None:
    result = recommend_stat_test("continuous", 2, **kwargs)
    _assert_well_formed(result)
    assert expected in result["primary_test"]
    assert "95% CI" in result["effect_size_metric"]


def test_continuous_three_independent_groups() -> None:
    welch = recommend_stat_test("continuous", 3, normal=True)
    _assert_well_formed(welch)
    assert "Welch ANOVA" in welch["primary_test"]
    assert "Games-Howell" in welch["primary_test"]

    student = recommend_stat_test("continuous", 4, normal=True, equal_variance=True)
    assert "One-way ANOVA" in student["primary_test"]
    assert "Tukey HSD" in student["primary_test"]

    nonnormal = recommend_stat_test("continuous", 3, normal=False)
    assert "Kruskal-Wallis" in nonnormal["primary_test"]
    assert "Dunn" in nonnormal["primary_test"]
    assert "BH-FDR" in nonnormal["primary_test"]

    small = recommend_stat_test("continuous", 3, normal=None, min_group_n=12)
    assert "Kruskal-Wallis" in small["primary_test"]

    large = recommend_stat_test("continuous", 3, normal=None, min_group_n=30)
    assert "Welch ANOVA" in large["primary_test"]


def test_continuous_three_paired_groups() -> None:
    rm = recommend_stat_test("continuous", 3, paired=True, normal=True)
    _assert_well_formed(rm)
    assert "RM-ANOVA" in rm["primary_test"]
    assumptions = " ".join(rm["assumptions_to_check"]).lower()
    assert "sphericity" in assumptions
    assert "mauchly" in assumptions

    friedman = recommend_stat_test("continuous", 3, paired=True, normal=False)
    assert "Friedman" in friedman["primary_test"]
    assert "Wilcoxon" in friedman["primary_test"]
    assert "BH-FDR" in friedman["primary_test"]

    small = recommend_stat_test(
        "continuous", 4, paired=True, normal=None, min_group_n=9
    )
    assert "Friedman" in small["primary_test"]


# ---------------------------------------------------------------------------
# Ordinal outcome advice
# ---------------------------------------------------------------------------


def test_ordinal_rule_variants() -> None:
    one = recommend_stat_test("ordinal", 1)
    _assert_well_formed(one)
    assert "Wilcoxon signed-rank" in one["primary_test"]

    independent_two = recommend_stat_test("ordinal", 2, normal=True)
    _assert_well_formed(independent_two)
    assert "Mann-Whitney U" in independent_two["primary_test"]

    paired_two = recommend_stat_test("ordinal", 2, paired=True, normal=True)
    assert "Wilcoxon signed-rank" in paired_two["primary_test"]

    independent_three = recommend_stat_test("ordinal", 3, normal=True)
    assert "Kruskal-Wallis" in independent_three["primary_test"]
    assert "Dunn" in independent_three["primary_test"]
    assert "BH-FDR" in independent_three["primary_test"]

    paired_three = recommend_stat_test("ordinal", 3, paired=True, normal=True)
    assert "Friedman" in paired_three["primary_test"]
    assert "Wilcoxon" in paired_three["primary_test"]
    assert "BH-FDR" in paired_three["primary_test"]


# ---------------------------------------------------------------------------
# Binary outcome advice
# ---------------------------------------------------------------------------


def test_binary_rule_variants() -> None:
    one = recommend_stat_test("binary", 1)
    _assert_well_formed(one)
    assert "Exact binomial" in one["primary_test"]

    independent_default = recommend_stat_test("binary", 2)
    _assert_well_formed(independent_default)
    assert "Pearson chi-square" in independent_default["primary_test"]

    independent_adequate = recommend_stat_test("binary", 2, min_expected_cell=5)
    assert "Pearson chi-square" in independent_adequate["primary_test"]

    independent_sparse = recommend_stat_test("binary", 2, min_expected_cell=4)
    assert "Fisher's exact test" in independent_sparse["primary_test"]

    independent_zero = recommend_stat_test("binary", 2, min_expected_cell=0)
    assert "Fisher's exact test" in independent_zero["primary_test"]

    independent_larger_sparse = recommend_stat_test("binary", 3, min_expected_cell=3)
    assert "Fisher's exact test" in independent_larger_sparse["primary_test"]
    joined = " ".join(
        independent_larger_sparse["alternative_tests"]
        + independent_larger_sparse["assumptions_to_check"]
        + [independent_larger_sparse["rationale_en"]]
    )
    assert "Freeman-Halton" in joined or "Monte Carlo" in joined

    paired_two = recommend_stat_test("binary", 2, paired=True)
    _assert_well_formed(paired_two)
    assert "McNemar" in paired_two["primary_test"]

    paired_three = recommend_stat_test("binary", 3, paired=True)
    assert "Cochran's Q" in paired_three["primary_test"]


# ---------------------------------------------------------------------------
# Categorical outcome advice
# ---------------------------------------------------------------------------


def test_categorical_rule_variants() -> None:
    one = recommend_stat_test("categorical", 1)
    _assert_well_formed(one)
    assert "goodness-of-fit" in one["primary_test"]

    independent_default = recommend_stat_test("categorical", 2)
    _assert_well_formed(independent_default)
    assert "Pearson chi-square" in independent_default["primary_test"]

    independent_adequate = recommend_stat_test("categorical", 3, min_expected_cell=5)
    assert "Pearson chi-square" in independent_adequate["primary_test"]

    independent_sparse = recommend_stat_test("categorical", 2, min_expected_cell=4)
    assert "Fisher's exact test" in independent_sparse["primary_test"]

    sparse_rxc = recommend_stat_test("categorical", 3, min_expected_cell=2)
    assert "Fisher's exact test" in sparse_rxc["primary_test"]
    joined = " ".join(
        sparse_rxc["alternative_tests"]
        + sparse_rxc["assumptions_to_check"]
        + [sparse_rxc["rationale_en"]]
    )
    assert "Freeman-Halton" in joined
    assert "Monte Carlo" in joined

    paired_two = recommend_stat_test("categorical", 2, paired=True)
    _assert_well_formed(paired_two)
    assert "Stuart-Maxwell" in paired_two["primary_test"]
    assert any("Bhapkar" in item for item in paired_two["alternative_tests"])

    paired_three = recommend_stat_test("categorical", 3, paired=True)
    combined = " ".join(
        [
            paired_three["primary_test"],
            *paired_three["alternative_tests"],
            paired_three["rationale_en"],
        ]
    )
    assert "marginal homogeneity" in combined.lower()
    assert "Stuart-Maxwell" in combined
    assert "Bhapkar" in combined


# ---------------------------------------------------------------------------
# Survival, count, and correlation advice
# ---------------------------------------------------------------------------


def test_survival_rule_variants() -> None:
    for group_count in (1, 2, 3):
        result = recommend_stat_test("survival", group_count)
        _assert_well_formed(result)
        assert "Kaplan-Meier" in result["primary_test"]
        assert "Cox" in result["primary_test"]
        assumptions = " ".join(result["assumptions_to_check"])
        assert "Schoenfeld" in assumptions
        assert "cox.zph" in result["r_call_hint"]
        assert "logrank" in result["python_call_hint"].lower()
        joined = " ".join([result["primary_test"], *result["alternative_tests"]])
        assert "log-rank" in joined
    assert "log-rank" in recommend_stat_test("survival", 2)["primary_test"]


def test_count_rule_variants() -> None:
    for group_count in (1, 2, 3):
        result = recommend_stat_test("count", group_count)
        _assert_well_formed(result)
        assert "Poisson" in result["primary_test"]
        assert "Negative Binomial" in result["primary_test"]
        assert any("Negative Binomial" in item for item in result["alternative_tests"])
        assumptions = " ".join(result["assumptions_to_check"]).lower()
        assert "overdispersion" in assumptions
        assert "overdispersion" in result["rationale_en"].lower()

    paired = recommend_stat_test("count", 2, paired=True)
    _assert_well_formed(paired)
    assert "Poisson" in paired["primary_test"]
    assert "Negative Binomial" in paired["primary_test"]


def test_correlation_rule_variants() -> None:
    pearson = recommend_stat_test("correlation", 1, normal=True)
    _assert_well_formed(pearson)
    assert "Pearson" in pearson["primary_test"]
    assert any("Spearman" in item for item in pearson["alternative_tests"])

    spearman = recommend_stat_test("correlation", 1, normal=False)
    _assert_well_formed(spearman)
    assert "Spearman" in spearman["primary_test"]

    unknown = recommend_stat_test("correlation", 1, normal=None)
    assert "Spearman" in unknown["primary_test"]


# ---------------------------------------------------------------------------
# Structured coverage and guards
# ---------------------------------------------------------------------------


def test_all_outcomes_and_grouping_variants_are_well_formed() -> None:
    for outcome_type in OUTCOME_TYPES:
        for group_count in (1, 2, 3, 4):
            for paired in (False, True):
                for normal in (None, True, False):
                    result = recommend_stat_test(
                        outcome_type,
                        group_count,
                        paired=paired,
                        normal=normal,
                    )
                    _assert_well_formed(result)
                    assert result["outcome_type"] == outcome_type
                    assert result["group_count"] == group_count
                    assert result["paired"] is paired


def test_cross_sectional_causal_guard() -> None:
    result = recommend_stat_test("continuous", 2, normal=True, study_design="cross_sectional")
    guard = next(g for g in result["guards"] if g["code"] == "no_causal_claim")
    assert guard["severity"] == "high"
    assert "因果" in guard["message_zh"]
    assert "driver" in guard["message_en"].lower()
    assert "causal" in guard["message_en"].lower()

    for design in ("observational", "cohort", "case_control", "rct", "experimental"):
        other = recommend_stat_test("continuous", 2, normal=True, study_design=design)
        assert "no_causal_claim" not in _codes(other)


def test_small_sample_guard() -> None:
    small = recommend_stat_test("continuous", 2, normal=False, min_group_n=10)
    guard = next(g for g in small["guards"] if g["code"] == "small_sample")
    assert guard["severity"] == "medium"
    assert "Shapiro-Wilk" in guard["message_zh"]
    assert "Shapiro-Wilk" in guard["message_en"]
    assert "95% CI" in guard["message_en"]

    boundary = recommend_stat_test("continuous", 2, normal=False, min_group_n=15)
    assert "small_sample" not in _codes(boundary)

    zero = recommend_stat_test("continuous", 2, normal=False, min_group_n=0)
    assert "small_sample" in _codes(zero)

    unknown = recommend_stat_test("continuous", 2, normal=False)
    assert "small_sample" not in _codes(unknown)


def test_multiple_testing_guard() -> None:
    result = recommend_stat_test("continuous", 3, multiple_comparisons=3)
    guard = next(g for g in result["guards"] if g["code"] == "multiple_testing")
    assert guard["severity"] == "medium"
    assert "Benjamini-Hochberg" in guard["message_zh"]
    assert "Holm-Bonferroni" in guard["message_zh"]
    assert "Benjamini-Hochberg" in guard["message_en"]
    assert "Holm-Bonferroni" in guard["message_en"]

    single = recommend_stat_test("continuous", 3, multiple_comparisons=1)
    assert "multiple_testing" not in _codes(single)

    two = recommend_stat_test("continuous", 3, multiple_comparisons=2)
    assert "multiple_testing" in _codes(two)


def test_effect_size_and_ci_guard_always_present_and_bilingual() -> None:
    for outcome_type in OUTCOME_TYPES:
        for group_count in (1, 2, 3):
            result = recommend_stat_test(outcome_type, group_count)
            guards = {g["code"]: g for g in result["guards"]}
            assert "effect_size_and_ci" in guards
            guard = guards["effect_size_and_ci"]
            assert guard["severity"] == "high"
            assert "95% CI" in guard["message_zh"]
            assert "95% CI" in guard["message_en"]
            assert "效应量" in guard["message_zh"]
            assert "p-value" in guard["message_en"].lower()


def test_deterministic_and_no_shared_mutable_state() -> None:
    first = recommend_stat_test("continuous", 3, normal=True, min_group_n=8)
    second = recommend_stat_test("continuous", 3, normal=True, min_group_n=8)
    assert first == second
    first["alternative_tests"].append("mutated")
    first["guards"][0]["code"] = "mutated"
    third = recommend_stat_test("continuous", 3, normal=True, min_group_n=8)
    assert third == second
    assert third["guards"][0]["code"] != "mutated"


@pytest.mark.parametrize(
    "design",
    ["observational", "cross_sectional", "cohort", "case_control", "rct", "experimental"],
)
def test_all_study_designs_accepted(design: str) -> None:
    result = recommend_stat_test("binary", 2, study_design=design)
    assert result["study_design"] == design


# ---------------------------------------------------------------------------
# Strict validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_outcome", ["time_to_event", "", "CONTINUOUS", None, 3, ["binary"]])
def test_invalid_outcome_type_raises(bad_outcome) -> None:
    with pytest.raises(ValueError):
        recommend_stat_test(bad_outcome, 2)


@pytest.mark.parametrize("bad_group_count", [0, -1, -5, True, False, 1.5, "2", None, [2]])
def test_invalid_group_count_raises(bad_group_count) -> None:
    with pytest.raises(ValueError):
        recommend_stat_test("continuous", bad_group_count)


@pytest.mark.parametrize("bad_design", ["survey", "", "CROSS_SECTIONAL", None, 1, True])
def test_invalid_study_design_raises(bad_design) -> None:
    with pytest.raises(ValueError):
        recommend_stat_test("continuous", 2, study_design=bad_design)


@pytest.mark.parametrize("bad_comparisons", [0, -1, True, False, 1.5, "2", None, [1]])
def test_invalid_multiple_comparisons_raises(bad_comparisons) -> None:
    with pytest.raises(ValueError):
        recommend_stat_test("continuous", 2, multiple_comparisons=bad_comparisons)


@pytest.mark.parametrize("bad_min_n", [-1, -15, True, False, 2.5, "12", [12]])
def test_invalid_min_group_n_raises(bad_min_n) -> None:
    with pytest.raises(ValueError):
        recommend_stat_test("continuous", 2, min_group_n=bad_min_n)


@pytest.mark.parametrize("bad_min_expected", [-1, -0.5, True, False, math.nan, math.inf, "3", [3]])
def test_invalid_min_expected_cell_raises(bad_min_expected) -> None:
    with pytest.raises(ValueError):
        recommend_stat_test("binary", 2, min_expected_cell=bad_min_expected)


@pytest.mark.parametrize("bad_flag", ["yes", 1, 0, [], {}, 1.5])
def test_invalid_boolean_flags_raise(bad_flag) -> None:
    with pytest.raises(ValueError):
        recommend_stat_test("continuous", 2, paired=bad_flag)
    with pytest.raises(ValueError):
        recommend_stat_test("continuous", 2, normal=bad_flag)
    with pytest.raises(ValueError):
        recommend_stat_test("continuous", 2, equal_variance=bad_flag)


def test_none_and_zero_optional_hints_accepted() -> None:
    result = recommend_stat_test(
        "binary",
        2,
        min_group_n=None,
        min_expected_cell=0,
        normal=None,
        equal_variance=None,
    )
    _assert_well_formed(result)
    assert "Fisher's exact test" in result["primary_test"]

    zero_n = recommend_stat_test("continuous", 2, min_group_n=0)
    assert "small_sample" in _codes(zero_n)


# ---------------------------------------------------------------------------
# Table 1 footnote formatting
# ---------------------------------------------------------------------------


def test_format_table1_footnote_zh_and_en() -> None:
    tests = [
        "Welch's t-test",
        "Pearson chi-square test",
        "Welch's t-test",
        "  Pearson   chi-square test  ",
        "Fisher's exact test",
    ]
    zh = format_table1_footnote(tests)
    en = format_table1_footnote(tests, lang="en")

    assert "表 1" in zh
    assert "α = 0.05" in zh
    assert "双侧" in zh
    assert "95% CI" in zh
    assert zh.count("Welch's t-test") == 1
    assert zh.count("Pearson chi-square test") == 1
    assert "Fisher's exact test" in zh
    assert "未进行多重比较校正" in zh
    assert zh != en

    assert "Table 1" in en
    assert "α = 0.05" in en
    assert "two-sided" in en
    assert "95% CI" in en
    assert en.count("Welch's t-test") == 1
    assert en.count("Pearson chi-square test") == 1
    assert "Fisher's exact test" in en
    assert "No multiplicity correction was applied." in en


def test_format_table1_footnote_order_preserved_dedup() -> None:
    out = format_table1_footnote(
        ["Fisher's exact test", "Welch's t-test", "fisher's exact test"],
        lang="en",
    )
    assert out.index("Fisher's exact test") < out.index("Welch's t-test")
    assert out.count("isher's exact test") == 1


def test_format_table1_footnote_alpha_sided_and_fdr() -> None:
    zh = format_table1_footnote(
        "Mann-Whitney U test",
        alpha=0.01,
        two_sided=False,
        fdr_method="BH",
    )
    assert "单侧" in zh
    assert "双侧" not in zh
    assert "α = 0.01" in zh
    assert "Benjamini-Hochberg (BH)" in zh
    assert "Mann-Whitney U test" in zh
    assert zh.count("Mann-Whitney U test") == 1

    en = format_table1_footnote(
        ["Kruskal-Wallis test", "Dunn test"],
        alpha=0.001,
        two_sided=False,
        fdr_method="holm",
        lang="en",
    )
    assert "one-sided" in en
    assert "α = 0.001" in en
    assert "Holm-Bonferroni (Holm)" in en
    assert "Kruskal-Wallis test, Dunn test" in en

    custom = format_table1_footnote(
        ["Spearman rank correlation"],
        fdr_method="custom-fdr",
        lang="en",
    )
    assert "custom-fdr" in custom

    by = format_table1_footnote(["Welch's t-test"], fdr_method="BY", lang="en")
    assert "Benjamini-Yekutieli (BY)" in by


def test_format_table1_footnote_accepts_generators_tuples_and_empty() -> None:
    from_generator = format_table1_footnote(
        (name for name in ["McNemar's test", "McNemar's test", "Cochran's Q test"]),
        lang="en",
    )
    assert from_generator.count("McNemar's test") == 1
    assert "Cochran's Q test" in from_generator

    from_tuple = format_table1_footnote(("Welch's t-test", "Mann-Whitney U test"))
    assert "Welch's t-test" in from_tuple
    assert "Mann-Whitney U test" in from_tuple

    empty_zh = format_table1_footnote([])
    empty_en = format_table1_footnote([], lang="en")
    assert "未指定具体统计检验方法" in empty_zh
    assert "No specific statistical tests were specified" in empty_en

    blanks = format_table1_footnote(["  ", "Welch's t-test", ""], lang="en")
    assert blanks.count("Welch's t-test") == 1


@pytest.mark.parametrize(
    "bad_alpha",
    [0, 1, -0.1, 1.5, 10, True, False, "0.05", None, math.nan, math.inf, -math.inf],
)
def test_format_table1_footnote_invalid_alpha(bad_alpha) -> None:
    with pytest.raises(ValueError):
        format_table1_footnote(["Welch's t-test"], alpha=bad_alpha)


@pytest.mark.parametrize("bad_lang", ["fr", "", "ZH", "EN", None, 1, True])
def test_format_table1_footnote_invalid_lang(bad_lang) -> None:
    with pytest.raises(ValueError):
        format_table1_footnote(["Welch's t-test"], lang=bad_lang)


@pytest.mark.parametrize("bad_tests", [None, 123, [123], ["ok", None], [["nested"]]])
def test_format_table1_footnote_invalid_tests_used(bad_tests) -> None:
    with pytest.raises(ValueError):
        format_table1_footnote(bad_tests)


@pytest.mark.parametrize("bad_fdr", ["", "   ", 123, True, ["BH"]])
def test_format_table1_footnote_invalid_fdr_method(bad_fdr) -> None:
    with pytest.raises(ValueError):
        format_table1_footnote(["Welch's t-test"], fdr_method=bad_fdr)


@pytest.mark.parametrize("bad_two_sided", ["yes", 1, 0, None, []])
def test_format_table1_footnote_invalid_two_sided(bad_two_sided) -> None:
    with pytest.raises(ValueError):
        format_table1_footnote(["Welch's t-test"], two_sided=bad_two_sided)


# ---------------------------------------------------------------------------
# Regressions: advice that was wrong or could not be run
# ---------------------------------------------------------------------------


def _every_plan() -> list[dict]:
    return [
        recommend_stat_test(
            outcome,
            groups,
            paired=paired,
            normal=normal,
            min_group_n=min_n,
            min_expected_cell=expected,
            study_design=design,
        )
        for outcome in OUTCOME_TYPES
        for groups in (1, 2, 3)
        for paired in (False, True)
        for normal in (True, False, None)
        for min_n in (3, 40)
        for expected in (2.5, 20)
        for design in ("cohort", "case_control")
    ]


def test_expected_cell_counts_may_be_fractional() -> None:
    # Rows 9/11, columns 10/10: the smallest expected count is 9 * 10 / 20 = 4.5.
    assert recommend_stat_test("binary", 2, min_expected_cell=4.5)["primary_test"] == "Fisher's exact test"
    assert "Pearson" in recommend_stat_test("binary", 2, min_expected_cell=5.5)["primary_test"]


def test_code_hints_only_name_functions_that_exist() -> None:
    for plan in _every_plan():
        code = plan["python_call_hint"] + plan["r_call_hint"]
        assert "welch_ttest" not in code  # pingouin has ttest(correction=True)
        assert "'monte-carlo'" not in code  # scipy wants a MonteCarloMethod instance
        assert "cochran.Q(" not in code


def test_two_sample_brunner_munzel_is_not_offered_for_three_groups() -> None:
    for plan in _every_plan():
        if plan["group_count"] >= 3:
            assert "Brunner-Munzel" not in str(plan)
    assert "Brunner-Munzel" in str(recommend_stat_test("ordinal", 2))


def test_small_sample_rank_sum_hint_keeps_the_exact_distribution() -> None:
    plan = recommend_stat_test("continuous", 2, min_group_n=6)
    assert plan["primary_test"] == "Mann-Whitney U test"
    assert "exact = FALSE" not in plan["r_call_hint"]


def test_bhapkar_is_not_described_as_a_symmetry_test() -> None:
    plan = recommend_stat_test("categorical", 2, paired=True)
    assert "symmetry constraints" not in str(plan)


@pytest.mark.parametrize("groups", [2, 3])
def test_paired_survival_and_counts_keep_the_pairing(groups) -> None:
    survival = recommend_stat_test("survival", groups, paired=True)
    assert "Stratified log-rank" in survival["primary_test"]
    assert "strata" in survival["python_call_hint"] and "strata(" in survival["r_call_hint"]
    counts = recommend_stat_test("count", groups, paired=True)
    assert "sm.GEE(" in counts["python_call_hint"] and "id = subject" in counts["r_call_hint"]
    assert "strat" not in recommend_stat_test("survival", groups)["primary_test"].lower()


@pytest.mark.parametrize("groups", [2, 3])
@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("expected", [2, 20])
def test_case_control_reports_odds_ratios_only(groups, paired, expected) -> None:
    plan = recommend_stat_test(
        "binary", groups, paired=paired, min_expected_cell=expected, study_design="case_control"
    )
    advice = plan["effect_size_metric"] + plan["rationale_en"] + str(plan["alternative_tests"])
    assert "dds ratio" in advice
    assert "risk difference" not in advice.lower()
    assert "difference in paired proportions" not in advice.lower()
    assert "odds_ratio_only" in _codes(plan)
    cohort = recommend_stat_test("binary", groups, study_design="cohort")
    assert "odds_ratio_only" not in _codes(cohort)


def test_samples_that_cannot_reach_significance_are_flagged() -> None:
    # Smallest two-sided exact p: rank-sum 2 / C(n+m, n), signed-rank 2 / 2**n.
    assert 2 / math.comb(6, 3) > 0.05 > 2 / math.comb(8, 4)
    assert 2 / 2**5 > 0.05 > 2 / 2**6
    code = "exact_test_cannot_reach_alpha"
    assert code in _codes(recommend_stat_test("continuous", 2, min_group_n=3))
    assert code not in _codes(recommend_stat_test("continuous", 2, min_group_n=4))
    assert code in _codes(recommend_stat_test("continuous", 2, paired=True, min_group_n=5))
    assert code not in _codes(recommend_stat_test("continuous", 2, paired=True, min_group_n=6))
    assert code not in _codes(recommend_stat_test("continuous", 2, normal=True, min_group_n=3))


def test_format_table1_footnote_states_the_number_of_comparisons() -> None:
    tests = ["Welch's t-test"]
    plain = format_table1_footnote(tests, lang="en")
    assert format_table1_footnote(tests, lang="en", multiple_comparisons=1) == plain
    assert "No multiplicity correction was applied." in plain
    many = format_table1_footnote(tests, lang="en", multiple_comparisons=12)
    assert "No multiplicity correction was applied for the 12 comparisons." in many
    holm = format_table1_footnote(
        tests, lang="en", multiple_comparisons=12, fdr_method="Holm", alpha=0.01
    )
    assert "Multiplicity across 12 comparisons was controlled using the Holm" in holm
    assert "α = 0.01" in holm and "0.05" not in holm
    for method in (None, "BH"):
        chinese = format_table1_footnote(tests, multiple_comparisons=12, fdr_method=method)
        assert "m = 12" in chinese
        assert "m =" not in format_table1_footnote(tests, fdr_method=method)


@pytest.mark.parametrize("bad", [0, -1, 1.5, "3", True, None])
def test_format_table1_footnote_invalid_comparisons(bad) -> None:
    with pytest.raises(ValueError, match="multiple_comparisons"):
        format_table1_footnote(["Welch's t-test"], multiple_comparisons=bad)
