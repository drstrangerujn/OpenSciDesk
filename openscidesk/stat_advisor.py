"""Deterministic clinical statistical test advisor and Table 1 footnote formatter.

This module is pure Python standard library so it imports cleanly under
``python -I -S`` and can be used by the core runtime without optional
scientific packages.  The advice encodes conservative medical-statistics
defaults: Welch's t-test rather than Student's t-test for independent groups,
exact inference for sparse contingency tables, rank-based methods when
normality is doubtful or samples are small, and mandatory effect-size/95% CI
reporting.  It produces guidance strings only and never invents data values.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

__all__ = [
    "OUTCOME_TYPES",
    "STUDY_DESIGNS",
    "recommend_stat_test",
    "format_table1_footnote",
]

OUTCOME_TYPES: tuple[str, ...] = (
    "continuous",
    "binary",
    "categorical",
    "ordinal",
    "survival",
    "count",
    "correlation",
)

STUDY_DESIGNS: tuple[str, ...] = (
    "observational",
    "cross_sectional",
    "cohort",
    "case_control",
    "rct",
    "experimental",
)

_OUTCOME_TYPE_SET = frozenset(OUTCOME_TYPES)
_STUDY_DESIGN_SET = frozenset(STUDY_DESIGNS)
_SMALL_SAMPLE_THRESHOLD = 15
_SPARSE_EXPECTED_CELL_THRESHOLD = 5


def _validate_bool(value: Any, name: str, *, allow_none: bool = False) -> None:
    if allow_none and value is None:
        return
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool{ ' or None' if allow_none else ''}")


def _validate_non_negative_int(value: Any, name: str, *, allow_none: bool = True) -> None:
    if allow_none and value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer{' or None' if allow_none else ''}")


def _validate_expected_cell(value: Any, name: str) -> None:
    """Expected counts are row total x column total / N, so they are rarely whole."""

    if value is None:
        return
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be a finite non-negative number or None")


def _exact_test_floor(primary_test: str, min_group_n: int | None) -> str | None:
    """Name the exact design whose smallest two-sided p-value exceeds 0.05, if any.

    Signed-rank: 2 / 2**n, so n <= 5 pairs gives at least 0.0625.  Rank-sum:
    2 / C(n + m, n), so 3 versus 3 gives at least 0.10 and 2 versus 7 at least 0.056.
    """

    if min_group_n is None:
        return None
    if "signed-rank" in primary_test and min_group_n <= 5:
        return "signed_rank"
    if primary_test == "Mann-Whitney U test" and min_group_n <= 3:
        return "rank_sum"
    return None


def _is_small_sample(min_group_n: int | None) -> bool:
    return min_group_n is not None and min_group_n < _SMALL_SAMPLE_THRESHOLD


def _make_guard(code: str, severity: str, message_zh: str, message_en: str) -> dict[str, str]:
    return {
        "code": code,
        "severity": severity,
        "message_zh": message_zh,
        "message_en": message_en,
    }


def recommend_stat_test(
    outcome_type: str,
    group_count: int,
    *,
    paired: bool = False,
    normal: bool | None = None,
    equal_variance: bool | None = None,
    min_group_n: int | None = None,
    min_expected_cell: float | None = None,
    study_design: str = "observational",
    multiple_comparisons: int = 1,
) -> dict[str, Any]:
    """Recommend a deterministic statistical test plan for a clinical outcome.

    Parameters are validated strictly: invalid outcome types, study designs,
    group counts, comparison counts, sample-size hints, expected-cell hints, or
    non-boolean flags raise :class:`ValueError`.
    """

    if not isinstance(outcome_type, str) or outcome_type not in _OUTCOME_TYPE_SET:
        raise ValueError(
            f"Unsupported outcome_type {outcome_type!r}; expected one of {sorted(_OUTCOME_TYPE_SET)}"
        )
    if isinstance(group_count, bool) or not isinstance(group_count, int) or group_count < 1:
        raise ValueError("group_count must be an integer >= 1")
    if not isinstance(study_design, str) or study_design not in _STUDY_DESIGN_SET:
        raise ValueError(
            f"Unsupported study_design {study_design!r}; expected one of {sorted(_STUDY_DESIGN_SET)}"
        )
    if (
        isinstance(multiple_comparisons, bool)
        or not isinstance(multiple_comparisons, int)
        or multiple_comparisons < 1
    ):
        raise ValueError("multiple_comparisons must be an integer >= 1")
    _validate_bool(paired, "paired")
    _validate_bool(normal, "normal", allow_none=True)
    _validate_bool(equal_variance, "equal_variance", allow_none=True)
    _validate_non_negative_int(min_group_n, "min_group_n")
    _validate_expected_cell(min_expected_cell, "min_expected_cell")

    small_sample = _is_small_sample(min_group_n)
    sparse_table = (
        min_expected_cell is not None
        and min_expected_cell < _SPARSE_EXPECTED_CELL_THRESHOLD
    )
    normal_parametric = normal is True or (normal is None and not small_sample)

    primary_test = ""
    alternative_tests: list[str] = []
    effect_size_metric = ""
    assumptions_to_check: list[str] = []
    python_call_hint = ""
    r_call_hint = ""
    rationale_zh = ""
    rationale_en = ""

    if outcome_type == "continuous":
        if group_count == 1:
            if normal_parametric:
                primary_test = "One-sample t-test"
                alternative_tests = ["Wilcoxon signed-rank test", "Sign test"]
                effect_size_metric = (
                    "Cohen's d (one-sample) with 95% CI; mean difference with 95% CI"
                )
                assumptions_to_check = [
                    "Observations are independent (or the single-sample design is otherwise justified)",
                    "Outcome is approximately normal or the sample is large enough for the CLT",
                    "No extreme outliers; inspect distribution and Q-Q plot",
                ]
                python_call_hint = (
                    "from scipy import stats; res = stats.ttest_1samp(x, popmean=0); "
                    "ci = res.confidence_interval(confidence_level=0.95)"
                )
                r_call_hint = "t.test(x, mu = 0, conf.level = 0.95); effectsize::cohens_d(x, mu = 0)"
                rationale_zh = (
                    "单组连续结局且满足正态性（或样本量足以依赖中心极限定理）时，"
                    "首选单样本 t 检验；若分布明显偏态或存在离群值，改用 Wilcoxon 符号秩检验，"
                    "并报告效应量及 95% CI。"
                )
                rationale_en = (
                    "For a single continuous group with approximate normality (or a sample "
                    "large enough for the CLT), use the one-sample t-test; if the distribution "
                    "is skewed or has outliers, use the Wilcoxon signed-rank test and report "
                    "the effect size with 95% CI."
                )
            else:
                primary_test = "Wilcoxon signed-rank test"
                alternative_tests = [
                    "One-sample t-test (only if normality is established)",
                    "Sign test",
                ]
                effect_size_metric = (
                    "Rank-biserial correlation / Hodges-Lehmann median difference with 95% CI"
                )
                assumptions_to_check = [
                    "Observations are independent and the distribution is symmetric about the median for the signed-rank test",
                    "Non-normal or unknown distribution; do not rely on Shapiro-Wilk alone",
                    "Report the median difference with 95% CI and check for zero differences/ties",
                ]
                python_call_hint = (
                    "from scipy import stats; res = stats.wilcoxon(x, alternative='two-sided'); "
                    "# report rank-biserial effect size and 95% CI"
                )
                r_call_hint = "wilcox.test(x, mu = 0, conf.int = TRUE, conf.level = 0.95)"
                rationale_zh = (
                    "单组连续结局不满足正态性（或小样本下无法确认正态性）时，"
                    "首选 Wilcoxon 符号秩检验而非 t 检验；必须报告秩二列相关或 Hodges-Lehmann "
                    "中位数差及 95% CI，不能只报告 p 值。"
                )
                rationale_en = (
                    "When a single continuous group is non-normal (or normality cannot be "
                    "established in a small sample), prefer the Wilcoxon signed-rank test over "
                    "the t-test; report rank-biserial correlation or the Hodges-Lehmann median "
                    "difference with 95% CI, never a bare p-value."
                )
        elif group_count == 2:
            if paired:
                if normal_parametric:
                    primary_test = "Paired t-test"
                    alternative_tests = [
                        "Wilcoxon signed-rank test",
                        "Linear mixed model for paired measurements",
                    ]
                    effect_size_metric = (
                        "Cohen's d_z (mean paired difference) with 95% CI; mean difference with 95% CI"
                    )
                    assumptions_to_check = [
                        "Pairing is meaningful and observations within pairs are dependent",
                        "Differences between paired measurements are approximately normal",
                        "No extreme outliers among paired differences; inspect distribution",
                    ]
                    python_call_hint = (
                        "from scipy import stats; stats.ttest_rel(a, b); "
                        "import pingouin as pg; pg.ttest(a, b, paired=True)"
                    )
                    r_call_hint = "t.test(a, b, paired = TRUE, conf.level = 0.95)"
                    rationale_zh = (
                        "两组配对连续结局且差值近似正态时，首选配对 t 检验；"
                        "若差值非正态或存在离群值，改用 Wilcoxon 符号秩检验，"
                        "并报告配对差值效应量及 95% CI。"
                    )
                    rationale_en = (
                        "For two paired continuous groups with approximately normal paired "
                        "differences, use the paired t-test; if differences are non-normal or "
                        "outlier-prone, use the Wilcoxon signed-rank test and report the paired "
                        "effect size with 95% CI."
                    )
                else:
                    primary_test = "Wilcoxon signed-rank test"
                    alternative_tests = [
                        "Paired t-test (only if normality of paired differences holds)",
                        "Sign test",
                    ]
                    effect_size_metric = (
                        "Matched-pairs rank-biserial correlation / Hodges-Lehmann median difference with 95% CI"
                    )
                    assumptions_to_check = [
                        "Paired measurements are on the same units and observations within pairs are dependent",
                        "Paired differences are non-normal or normality is unverified in a small sample",
                        "Distribution of paired differences is symmetric for the signed-rank test",
                    ]
                    python_call_hint = (
                        "from scipy import stats; stats.wilcoxon(a, b, alternative='two-sided'); "
                        "# report matched-pairs rank-biserial correlation and 95% CI"
                    )
                    r_call_hint = "wilcox.test(a, b, paired = TRUE, conf.int = TRUE, conf.level = 0.95)"
                    rationale_zh = (
                        "两组配对连续结局在差值非正态或小样本无法确认正态性时，"
                        "选择 Wilcoxon 符号秩检验而非配对 t 检验；报告配对秩二列相关或 "
                        "Hodges-Lehmann 中位数差及 95% CI。"
                    )
                    rationale_en = (
                        "For two paired continuous groups with non-normal differences or "
                        "unverified normality in a small sample, choose the Wilcoxon signed-rank "
                        "test instead of the paired t-test; report matched-pairs rank-biserial "
                        "correlation or the Hodges-Lehmann median difference with 95% CI."
                    )
            else:
                if equal_variance is True and normal_parametric:
                    primary_test = "Student's t-test"
                    alternative_tests = [
                        "Welch's t-test",
                        "Mann-Whitney U test",
                    ]
                    effect_size_metric = (
                        "Cohen's d / Hedges' g with 95% CI; mean difference with 95% CI"
                    )
                    assumptions_to_check = [
                        "Independent observations between groups",
                        "Approximate normality within each group",
                        "Equal variances explicitly established (otherwise use Welch's t-test)",
                    ]
                    python_call_hint = (
                        "from scipy import stats; stats.ttest_ind(a, b, equal_var=True); "
                        "import pingouin as pg; pg.ttest(a, b, correction=False)"
                    )
                    r_call_hint = "t.test(a, b, var.equal = TRUE, conf.level = 0.95)"
                    rationale_zh = (
                        "两组独立连续结局满足正态性，且已明确判定方差齐性（equal_variance=True）时，"
                        "才使用 Student t 检验；默认仍应优先考虑 Welch t 检验，并报告 "
                        "Cohen's d/Hedges' g 及 95% CI。"
                    )
                    rationale_en = (
                        "For two independent continuous groups with approximate normality and "
                        "explicitly established equal variances (equal_variance=True), use "
                        "Student's t-test; Welch's t-test remains the safer default, and report "
                        "Cohen's d/Hedges' g with 95% CI."
                    )
                elif normal_parametric:
                    primary_test = "Welch's t-test"
                    alternative_tests = [
                        "Student's t-test (only if equal variances are established)",
                        "Mann-Whitney U test",
                    ]
                    effect_size_metric = (
                        "Hedges' g with 95% CI; mean difference with 95% CI"
                    )
                    assumptions_to_check = [
                        "Independent observations between groups",
                        "Approximate normality within each group (or adequate sample size for the CLT)",
                        "Variances need not be equal; Welch's t-test is the default",
                        "Check for extreme outliers and unequal sample sizes",
                    ]
                    python_call_hint = (
                        "from scipy import stats; stats.ttest_ind(a, b, equal_var=False); "
                        "import pingouin as pg; pg.ttest(a, b, correction=True)"
                    )
                    r_call_hint = "t.test(a, b, var.equal = FALSE, conf.level = 0.95)"
                    rationale_zh = (
                        "两组独立连续结局在正态性成立（或样本量足够）时，默认选择 Welch t 检验，"
                        "不预设方差齐性；仅当明确方差齐性时才改用 Student t 检验。"
                        "必须报告 Hedges' g 或均值差及 95% CI。"
                    )
                    rationale_en = (
                        "For two independent continuous groups with approximate normality (or "
                        "adequate sample size), default to Welch's t-test without assuming equal "
                        "variances; use Student's t-test only when equal variances are explicitly "
                        "established. Report Hedges' g or the mean difference with 95% CI."
                    )
                else:
                    primary_test = "Mann-Whitney U test"
                    alternative_tests = [
                        "Welch's t-test (only if normality holds)",
                        "Brunner-Munzel test",
                    ]
                    effect_size_metric = (
                        "Rank-biserial correlation (probability of superiority) with 95% CI; "
                        "Hodges-Lehmann median difference with 95% CI"
                    )
                    assumptions_to_check = [
                        "Independent observations between groups",
                        "Outcome is non-normal, ordinal-like, or normality is unverified with a small sample",
                        "Distributions should be compared with care when shapes differ; consider Brunner-Munzel",
                    ]
                    python_call_hint = (
                        "from scipy import stats; stats.mannwhitneyu(a, b, alternative='two-sided'); "
                        "# report rank-biserial correlation / probability of superiority with 95% CI"
                    )
                    r_call_hint = (
                        "wilcox.test(a, b, conf.int = TRUE, conf.level = 0.95)  "
                        "# exact for small samples without ties"
                    )
                    rationale_zh = (
                        "两组独立连续结局若为非正态分布，或小样本下无法确认正态性，"
                        "首选 Mann-Whitney U 检验而非 t 检验；应报告秩二列相关或概率优越性以及 "
                        "Hodges-Lehmann 中位数差及 95% CI，并注意两组分布形态差异。"
                    )
                    rationale_en = (
                        "For two independent continuous groups with non-normal distributions, or "
                        "when normality is unverified in a small sample, prefer the Mann-Whitney U "
                        "test over the t-test; report rank-biserial correlation or probability of "
                        "superiority and the Hodges-Lehmann median difference with 95% CI, noting "
                        "any difference in distribution shape."
                    )
        else:
            if paired:
                if normal_parametric:
                    primary_test = "Repeated-measures ANOVA (RM-ANOVA)"
                    alternative_tests = [
                        "Friedman test + pairwise Wilcoxon tests (BH-FDR)",
                        "Linear mixed model for repeated measures",
                    ]
                    effect_size_metric = (
                        "Partial eta-squared (partial η²) with 95% CI; pairwise mean differences with 95% CI"
                    )
                    assumptions_to_check = [
                        "Repeated measurements are paired within subjects",
                        "Approximate normality of residuals/within-subject differences",
                        "Sphericity checked (Mauchly's test); apply Greenhouse-Geisser or Huynh-Feldt correction if violated",
                        "No influential outliers and adequate complete observations",
                    ]
                    python_call_hint = (
                        "import pingouin as pg; pg.rm_anova(data=df_long, dv='y', within='condition', "
                        "subject='subject', correction=True); pg.pairwise_tests(data=df_long, dv='y', "
                        "within='condition', subject='subject', padjust='fdr_bh')"
                    )
                    r_call_hint = (
                        "afex::aov_ez(id = 'subject', dv = 'y', within = 'condition', data = df_long); "
                        "rstatix::anova_test(data = df_long, dv = y, wid = subject, within = condition)"
                    )
                    rationale_zh = (
                        "三组及以上配对连续结局在正态性成立（且满足球形假设）时，"
                        "首选重复测量方差分析（RM-ANOVA）；必须检查 Mauchly 球形检验，"
                        "若违反则采用 Greenhouse-Geisser 校正，并报告偏 η² 及 95% CI。"
                        "若不满足正态性/球形假设，改用 Friedman 检验及 BH-FDR 校正的成对 Wilcoxon 检验。"
                    )
                    rationale_en = (
                        "For three or more paired continuous groups with approximate normality, "
                        "use repeated-measures ANOVA (RM-ANOVA); check sphericity with Mauchly's "
                        "test and apply Greenhouse-Geisser correction if violated, reporting partial "
                        "eta-squared with 95% CI. If normality/sphericity fails, use the Friedman "
                        "test with BH-FDR-adjusted pairwise Wilcoxon tests."
                    )
                else:
                    primary_test = "Friedman test + pairwise Wilcoxon tests (BH-FDR)"
                    alternative_tests = [
                        "Repeated-measures ANOVA (only if normality and sphericity hold)",
                        "Linear mixed model for repeated measures",
                    ]
                    effect_size_metric = (
                        "Kendall's W with 95% CI; pairwise rank-biserial correlation / "
                        "Hodges-Lehmann differences with 95% CI"
                    )
                    assumptions_to_check = [
                        "Repeated measurements are paired within subjects",
                        "Outcome is non-normal/ordinal or normality is unverified in a small sample",
                        "Pairwise Wilcoxon tests must be adjusted with Benjamini-Hochberg FDR",
                        "Check for missing visits and unbalanced repeated measures",
                    ]
                    python_call_hint = (
                        "from scipy import stats; stats.friedmanchisquare(*groups); "
                        "import scikit_posthocs as sp; sp.posthoc_wilcoxon(df_long, val_col='y', "
                        "group_col='condition', p_adjust='fdr_bh')"
                    )
                    r_call_hint = (
                        "friedman.test(y ~ condition | subject, data = df_long); "
                        "rstatix::wilcox_test(data = df_long, y ~ condition, paired = TRUE, "
                        "p.adjust.method = 'BH')"
                    )
                    rationale_zh = (
                        "三组及以上配对连续结局在不满足正态性（或小样本无法确认正态性）时，"
                        "首选 Friedman 检验，并使用 BH-FDR 校正的成对 Wilcoxon 符号秩检验进行事后比较；"
                        "报告 Kendall's W 及成对效应量/中位数差及 95% CI。"
                    )
                    rationale_en = (
                        "For three or more paired continuous groups with non-normal outcomes (or "
                        "unverified normality in a small sample), use the Friedman test with "
                        "BH-FDR-adjusted pairwise Wilcoxon signed-rank tests; report Kendall's W "
                        "and pairwise effect sizes/median differences with 95% CI."
                    )
            else:
                if normal_parametric:
                    if equal_variance is True:
                        primary_test = "One-way ANOVA + Tukey HSD"
                        alternative_tests = [
                            "Welch ANOVA + Games-Howell",
                            "Kruskal-Wallis test + Dunn post-hoc tests (BH-FDR)",
                        ]
                        effect_size_metric = (
                            "Eta-squared / omega-squared with 95% CI; pairwise mean differences "
                            "(Tukey HSD) with 95% CI"
                        )
                        assumptions_to_check = [
                            "Independent observations across groups",
                            "Approximate normality within each group",
                            "Equal variances explicitly established; otherwise use Welch ANOVA + Games-Howell",
                            "Homogeneity of variance check (Levene/Brown-Forsythe) and outlier review",
                        ]
                        python_call_hint = (
                            "from scipy import stats; stats.f_oneway(*groups); "
                            "from statsmodels.stats.multicomp import pairwise_tukeyhsd; "
                            "pairwise_tukeyhsd(df['y'], df['group'])"
                        )
                        r_call_hint = (
                            "fit <- aov(y ~ group, data = df); TukeyHSD(fit); "
                            "effectsize::eta_squared(fit, partial = FALSE)"
                        )
                        rationale_zh = (
                            "三组及以上独立连续结局在正态性和方差齐性均明确成立时，"
                            "采用单因素方差分析（one-way ANOVA）并以 Tukey HSD 做事后两两比较；"
                            "报告 η²/ω² 及两两均值差及 95% CI。若方差不齐，改用 Welch ANOVA + Games-Howell。"
                        )
                        rationale_en = (
                            "For three or more independent continuous groups with approximate "
                            "normality and explicitly established equal variances, use one-way "
                            "ANOVA with Tukey HSD post-hoc comparisons; report eta-squared/"
                            "omega-squared and pairwise mean differences with 95% CI. If variances "
                            "differ, use Welch ANOVA + Games-Howell."
                        )
                    else:
                        primary_test = "Welch ANOVA + Games-Howell"
                        alternative_tests = [
                            "One-way ANOVA + Tukey HSD (only if equal variances are established)",
                            "Kruskal-Wallis test + Dunn post-hoc tests (BH-FDR)",
                        ]
                        effect_size_metric = (
                            "Omega-squared / eta-squared with 95% CI; pairwise mean differences "
                            "(Games-Howell) with 95% CI"
                        )
                        assumptions_to_check = [
                            "Independent observations across groups",
                            "Approximate normality within each group (or adequate group sizes)",
                            "Variances need not be equal; Welch ANOVA is the default",
                            "Games-Howell pairwise comparisons control family-wise error under heterogeneity",
                        ]
                        python_call_hint = (
                            "import pingouin as pg; pg.welch_anova(data=df, dv='y', between='group'); "
                            "pg.pairwise_gameshowell(data=df, dv='y', between='group')"
                        )
                        r_call_hint = (
                            "oneway.test(y ~ group, data = df, var.equal = FALSE); "
                            "rstatix::games_howell_test(data = df, y ~ group)"
                        )
                        rationale_zh = (
                            "三组及以上独立连续结局在正态性成立（或样本量足够）但未确认方差齐性时，"
                            "默认采用 Welch ANOVA，并以 Games-Howell 进行事后两两比较；"
                            "报告 ω²/η² 及两两均值差及 95% CI。"
                        )
                        rationale_en = (
                            "For three or more independent continuous groups with approximate "
                            "normality (or adequate group sizes) and unconfirmed equal variances, "
                            "default to Welch ANOVA with Games-Howell post-hoc comparisons; report "
                            "omega-squared/eta-squared and pairwise mean differences with 95% CI."
                        )
                else:
                    primary_test = "Kruskal-Wallis test + Dunn post-hoc tests (BH-FDR)"
                    alternative_tests = [
                        "Welch ANOVA + Games-Howell (only if normality holds)",
                        "Brunner-Dette-Munk test",
                    ]
                    effect_size_metric = (
                        "Epsilon-squared (ε²) with 95% CI; pairwise rank-biserial correlation / "
                        "median differences with 95% CI"
                    )
                    assumptions_to_check = [
                        "Independent observations across groups",
                        "Outcome is non-normal, ordinal-like, or normality is unverified in a small sample",
                        "Dunn post-hoc tests must use Benjamini-Hochberg FDR adjustment",
                        "Check distribution shapes across groups and consider the Brunner-Dette-Munk test when shapes differ",
                    ]
                    python_call_hint = (
                        "from scipy import stats; stats.kruskal(*groups); "
                        "import scikit_posthocs as sp; sp.posthoc_dunn(df, val_col='y', "
                        "group_col='group', p_adjust='fdr_bh')"
                    )
                    r_call_hint = (
                        "kruskal.test(y ~ group, data = df); "
                        "rstatix::dunn_test(data = df, y ~ group, p.adjust.method = 'BH')"
                    )
                    rationale_zh = (
                        "三组及以上独立连续结局在不满足正态性（或小样本无法确认正态性）时，"
                        "首选 Kruskal-Wallis 检验，并以 Benjamini-Hochberg FDR 校正的 Dunn 检验"
                        "进行事后两两比较；报告 ε² 及成对效应量/中位数差及 95% CI。"
                    )
                    rationale_en = (
                        "For three or more independent continuous groups with non-normal outcomes "
                        "(or unverified normality in a small sample), use the Kruskal-Wallis test "
                        "with BH-FDR-adjusted Dunn post-hoc comparisons; report epsilon-squared and "
                        "pairwise effect sizes/median differences with 95% CI."
                    )

    elif outcome_type == "ordinal":
        if group_count == 1:
            primary_test = "One-sample Wilcoxon signed-rank test"
            alternative_tests = ["Sign test", "One-sample t-test (sensitivity analysis only)"]
            effect_size_metric = (
                "One-sample rank-biserial correlation / Hodges-Lehmann pseudomedian with 95% CI"
            )
            assumptions_to_check = [
                "Ordinal outcome is measured on a coherent ordered scale",
                "Observations are independent",
                "Distribution is symmetric about the pseudomedian for signed-rank inference",
            ]
            python_call_hint = (
                "from scipy import stats; stats.wilcoxon(x, alternative='two-sided'); "
                "# report pseudomedian/Hodges-Lehmann estimate with 95% CI"
            )
            r_call_hint = "wilcox.test(x, mu = 0, conf.int = TRUE, conf.level = 0.95)"
            rationale_zh = (
                "单组有序分类结局不应直接当作连续正态变量处理，"
                "首选单样本 Wilcoxon 符号秩检验或符号检验，并报告 pseudomedian 及 95% CI。"
            )
            rationale_en = (
                "A single ordinal group should not be treated as a normal continuous variable; "
                "prefer the one-sample Wilcoxon signed-rank test or sign test and report the "
                "pseudomedian with 95% CI."
            )
        elif group_count == 2:
            if paired:
                primary_test = "Wilcoxon signed-rank test"
                alternative_tests = [
                    "Sign test",
                    "Cumulative link mixed model (ordinal)",
                ]
                effect_size_metric = (
                    "Matched-pairs rank-biserial correlation / Hodges-Lehmann median difference with 95% CI"
                )
                assumptions_to_check = [
                    "Paired ordinal measurements are on the same units",
                    "Paired differences are symmetrically distributed for signed-rank inference",
                    "Check ties/zero differences and report them transparently",
                ]
                python_call_hint = (
                    "from scipy import stats; stats.wilcoxon(a, b, alternative='two-sided'); "
                    "# report matched-pairs rank-biserial correlation and 95% CI"
                )
                r_call_hint = "wilcox.test(a, b, paired = TRUE, conf.int = TRUE, conf.level = 0.95)"
                rationale_zh = (
                    "两组配对有序结局首选 Wilcoxon 符号秩检验（无需假设正态性），"
                    "并报告配对秩二列相关或 Hodges-Lehmann 中位数差及 95% CI；"
                    "如关注条件效应，可辅以累积链接混合模型。"
                )
                rationale_en = (
                    "For two paired ordinal groups, prefer the Wilcoxon signed-rank test without "
                    "assuming normality, and report matched-pairs rank-biserial correlation or "
                    "the Hodges-Lehmann median difference with 95% CI; a cumulative link mixed "
                    "model can supplement conditional-effect estimation."
                )
            else:
                primary_test = "Mann-Whitney U test"
                alternative_tests = [
                    "Brunner-Munzel test",
                    "Proportional odds ordinal regression",
                ]
                effect_size_metric = (
                    "Rank-biserial correlation (probability of superiority) with 95% CI; "
                    "Hodges-Lehmann median difference with 95% CI"
                )
                assumptions_to_check = [
                    "Independent observations between groups",
                    "Ordinal outcome categories are ordered consistently",
                    "Distribution shapes are similar; otherwise consider Brunner-Munzel or ordinal regression",
                ]
                python_call_hint = (
                    "from scipy import stats; stats.mannwhitneyu(a, b, alternative='two-sided'); "
                    "# report rank-biserial correlation and 95% CI"
                )
                r_call_hint = "wilcox.test(a, b, conf.int = TRUE, conf.level = 0.95, exact = FALSE)"
                rationale_zh = (
                    "两组独立有序结局首选 Mann-Whitney U 检验（等价于有序数据的秩和检验），"
                    "报告秩二列相关/概率优越性及 Hodges-Lehmann 中位数差及 95% CI；"
                    "若分布形态差异明显，可考虑 Brunner-Munzel 检验或比例优势回归。"
                )
                rationale_en = (
                    "For two independent ordinal groups, prefer the Mann-Whitney U test (rank-sum "
                    "inference for ordered data), reporting rank-biserial correlation/probability "
                    "of superiority and the Hodges-Lehmann median difference with 95% CI; consider "
                    "Brunner-Munzel or proportional odds regression when shapes differ."
                )
        else:
            if paired:
                primary_test = "Friedman test + pairwise Wilcoxon tests (BH-FDR)"
                alternative_tests = [
                    "Cumulative link mixed model (ordinal)",
                    "Repeated-measures ANOVA (not preferred for ordinal data)",
                ]
                effect_size_metric = (
                    "Kendall's W with 95% CI; pairwise rank-biserial correlation / "
                    "Hodges-Lehmann differences with 95% CI"
                )
                assumptions_to_check = [
                    "Three or more repeated ordinal measurements are paired within subjects",
                    "No normality assumption; ordered categories are coherent",
                    "Pairwise Wilcoxon comparisons must be BH-FDR adjusted",
                ]
                python_call_hint = (
                    "from scipy import stats; stats.friedmanchisquare(*groups); "
                    "import scikit_posthocs as sp; sp.posthoc_wilcoxon(df_long, val_col='y', "
                    "group_col='condition', p_adjust='fdr_bh')"
                )
                r_call_hint = (
                    "friedman.test(y ~ condition | subject, data = df_long); "
                    "rstatix::wilcox_test(data = df_long, y ~ condition, paired = TRUE, "
                    "p.adjust.method = 'BH')"
                )
                rationale_zh = (
                    "三组及以上配对有序结局首选 Friedman 检验，并以 BH-FDR 校正的成对 "
                    "Wilcoxon 检验进行事后比较；报告 Kendall's W 及成对效应量/中位数差及 95% CI。"
                )
                rationale_en = (
                    "For three or more paired ordinal groups, use the Friedman test with "
                    "BH-FDR-adjusted pairwise Wilcoxon tests; report Kendall's W and pairwise "
                    "effect sizes/median differences with 95% CI."
                )
            else:
                primary_test = "Kruskal-Wallis test + Dunn post-hoc tests (BH-FDR)"
                alternative_tests = [
                    "Brunner-Dette-Munk test",
                    "Proportional odds ordinal regression",
                ]
                effect_size_metric = (
                    "Epsilon-squared (ε²) with 95% CI; pairwise rank-biserial correlation / "
                    "median differences with 95% CI"
                )
                assumptions_to_check = [
                    "Independent observations across groups",
                    "Ordinal outcome categories are ordered consistently",
                    "Dunn post-hoc comparisons must be BH-FDR adjusted",
                    "Check distribution shapes; consider ordinal regression for covariate adjustment",
                ]
                python_call_hint = (
                    "from scipy import stats; stats.kruskal(*groups); "
                    "import scikit_posthocs as sp; sp.posthoc_dunn(df, val_col='y', "
                    "group_col='group', p_adjust='fdr_bh')"
                )
                r_call_hint = (
                    "kruskal.test(y ~ group, data = df); "
                    "rstatix::dunn_test(data = df, y ~ group, p.adjust.method = 'BH')"
                )
                rationale_zh = (
                    "三组及以上独立有序结局首选 Kruskal-Wallis 检验，并用 BH-FDR 校正的 "
                    "Dunn 检验做两两比较；报告 ε² 及成对效应量/中位数差及 95% CI。"
                )
                rationale_en = (
                    "For three or more independent ordinal groups, use the Kruskal-Wallis test "
                    "with BH-FDR-adjusted Dunn post-hoc comparisons; report epsilon-squared and "
                    "pairwise effect sizes/median differences with 95% CI."
                )

    elif outcome_type == "binary":
        if group_count == 1:
            primary_test = "Exact binomial test"
            alternative_tests = [
                "One-sample proportion z-test (normal approximation)",
                "Wilson score 95% CI",
            ]
            effect_size_metric = (
                "Proportion / risk difference with 95% CI (Clopper-Pearson or Wilson)"
            )
            assumptions_to_check = [
                "Independent binary observations",
                "Mutually exclusive outcome categories",
                "Use exact inference when the number of events or non-events is small",
            ]
            python_call_hint = (
                "from scipy import stats; stats.binomtest(k, n, p=0.5, alternative='two-sided'); "
                "# report proportion with Clopper-Pearson/Wilson 95% CI"
            )
            r_call_hint = "binom.test(k, n, p = 0.5, conf.level = 0.95)"
            rationale_zh = (
                "单组二分类结局首选精确二项检验（尤其小样本或极端比例时），"
                "并报告比例或风险差及 95% CI（Clopper-Pearson 或 Wilson）。"
            )
            rationale_en = (
                "For a single binary outcome, use the exact binomial test (especially with "
                "small samples or extreme proportions) and report the proportion/risk difference "
                "with 95% CI (Clopper-Pearson or Wilson)."
            )
        elif paired:
            if group_count == 2:
                primary_test = "McNemar's test"
                alternative_tests = [
                    "Exact McNemar test (if discordant pairs are small)",
                    "Difference in paired proportions with 95% CI",
                ]
                effect_size_metric = (
                    "McNemar odds ratio (b/c) with 95% CI; difference in paired proportions with 95% CI"
                )
                assumptions_to_check = [
                    "Paired binary outcomes measured on the same units",
                    "Discordant pairs (b and c) sufficient for the chi-square approximation; otherwise use exact McNemar",
                    "No ambiguous paired classifications and check marginal counts",
                ]
                python_call_hint = (
                    "from statsmodels.stats.contingency_tables import mcnemar; "
                    "mcnemar(table, exact=True)  # table = [[a, b], [c, d]]"
                )
                r_call_hint = (
                    "mcnemar.test(table, correct = FALSE); exact2x2::mcnemar.exact(table)"
                )
                rationale_zh = (
                    "两组配对二分类结局首选 McNemar 检验（关注不一致配对 b、c）；"
                    "不一致对数很少时使用精确 McNemar 检验，并报告 McNemar 比值比或配对比例差及 95% CI。"
                )
                rationale_en = (
                    "For two paired binary groups, use McNemar's test on discordant pairs (b, c); "
                    "use exact McNemar when discordant pairs are few, and report the McNemar odds "
                    "ratio or difference in paired proportions with 95% CI."
                )
            else:
                primary_test = "Cochran's Q test"
                alternative_tests = [
                    "Pairwise McNemar tests with Benjamini-Hochberg FDR",
                    "Generalized estimating equations (GEE) for repeated binary outcomes",
                ]
                effect_size_metric = (
                    "Kendall's W / pairwise differences in paired proportions with 95% CI"
                )
                assumptions_to_check = [
                    "Three or more paired binary measurements on the same units",
                    "Sufficient discordant transitions between conditions",
                    "Independence across subjects; pairwise McNemar follow-ups require multiplicity control",
                ]
                python_call_hint = (
                    "from statsmodels.stats.contingency_tables import cochrans_q; "
                    "cochrans_q(data)  # data: subjects x k binary columns"
                )
                r_call_hint = (
                    "DescTools::CochranQTest(as.matrix(data)); "
                    "pairwise McNemar tests with p.adjust(method = 'BH')"
                )
                rationale_zh = (
                    "三组及以上配对二分类结局首选 Cochran's Q 检验；"
                    "若总体检验阳性，使用 BH-FDR 校正的成对 McNemar 检验做进一步比较，"
                    "并报告 Kendall's W 或配对比例差及 95% CI。"
                )
                rationale_en = (
                    "For three or more paired binary groups, use Cochran's Q test; if the global "
                    "test is significant, follow with BH-FDR-adjusted pairwise McNemar tests and "
                    "report Kendall's W or differences in paired proportions with 95% CI."
                )
        else:
            if sparse_table:
                primary_test = "Fisher's exact test"
                alternative_tests = [
                    "Fisher-Freeman-Halton exact test / Monte Carlo chi-square for R×C tables",
                    "Pearson chi-square test (only if expected counts are adequate)",
                ]
                effect_size_metric = (
                    "Odds ratio with 95% CI (exact or conditional); risk difference with 95% CI"
                )
                assumptions_to_check = [
                    "Minimum expected cell count is < 5, triggering exact inference",
                    "Independent observations and mutually exclusive binary categories",
                    "2×2 tables use Fisher's exact test; larger sparse tables use Fisher-Freeman-Halton or Monte Carlo chi-square",
                ]
                python_call_hint = (
                    "from scipy import stats; stats.fisher_exact(table)  # 2x2; "
                    "for R×C use stats.chi2_contingency(table, correction=False, "
                    "method=stats.MonteCarloMethod()) or a "
                    "Fisher-Freeman-Halton implementation"
                )
                r_call_hint = (
                    "fisher.test(table, conf.int = TRUE)  # exact for 2x2 and R×C; "
                    "use simulate.p.value = TRUE for very large sparse tables"
                )
                rationale_zh = (
                    "二分类结局、独立分组且最小期望频数 < 5，Fisher 精确检验优于卡方近似；"
                    "2×2 表使用 Fisher 精确检验，较大稀疏表应采用 Fisher-Freeman-Halton 精确检验"
                    "或 Monte Carlo 卡方，并报告比值比/风险差及 95% CI。"
                )
                rationale_en = (
                    "For independent binary groups with a minimum expected cell count < 5, "
                    "Fisher's exact test is preferred over the chi-square approximation; use "
                    "Fisher's exact test for 2×2 tables and Fisher-Freeman-Halton exact inference "
                    "or Monte Carlo chi-square for larger sparse tables, reporting odds ratios/"
                    "risk differences with 95% CI."
                )
            else:
                primary_test = "Pearson chi-square test"
                alternative_tests = [
                    "Fisher's exact test (if any expected cell count < 5)",
                    "Fisher-Freeman-Halton exact test / Monte Carlo chi-square for larger sparse tables",
                ]
                effect_size_metric = (
                    "Odds ratio / risk difference with 95% CI; Cramér's V with 95% CI"
                )
                assumptions_to_check = [
                    "Expected cell count ≥ 5 in at least 80% of cells and none < 1; otherwise use Fisher's exact test",
                    "Independent observations and mutually exclusive binary categories",
                    "Report observed and expected cell counts to justify chi-square adequacy",
                ]
                python_call_hint = (
                    "from scipy import stats; chi2, p, dof, expected = "
                    "stats.chi2_contingency(table, correction=False)"
                )
                r_call_hint = (
                    "chisq.test(table, correct = FALSE); "
                    "fisher.test(table)  # switch to Fisher if any expected count < 5"
                )
                rationale_zh = (
                    "二分类结局、独立分组且期望频数满足卡方近似条件时，采用 Pearson 卡方检验；"
                    "若最小期望频数 < 5 则改用 Fisher 精确检验（较大表用 Freeman-Halton/Monte Carlo），"
                    "并报告比值比/风险差及 95% CI。"
                )
                rationale_en = (
                    "For independent binary groups with adequate expected cell counts, use the "
                    "Pearson chi-square test; if the minimum expected cell count is < 5, switch to "
                    "Fisher's exact test (Fisher-Freeman-Halton/Monte Carlo for larger tables), "
                    "and report odds ratios/risk differences with 95% CI."
                )

    elif outcome_type == "categorical":
        if group_count == 1:
            primary_test = "Chi-square goodness-of-fit test"
            alternative_tests = [
                "Exact multinomial test",
                "Per-category proportion tests with multiplicity correction",
            ]
            effect_size_metric = (
                "Category proportions with 95% CI (Wilson); standardized residuals"
            )
            assumptions_to_check = [
                "Independent observations across categories",
                "Mutually exclusive and exhaustive categories",
                "Expected category counts ≥ 5; otherwise use the exact multinomial test",
            ]
            python_call_hint = (
                "from scipy import stats; stats.chisquare(observed, f_exp=expected); "
                "# report category proportions with Wilson 95% CI"
            )
            r_call_hint = "chisq.test(observed, p = expected_proportions)"
            rationale_zh = (
                "单组多分类结局采用卡方拟合优度检验，期望频数不足时改用精确多项检验；"
                "并报告各分类比例及 95% CI（Wilson）与标准化残差。"
            )
            rationale_en = (
                "For a single categorical outcome, use the chi-square goodness-of-fit test, "
                "switching to the exact multinomial test when expected counts are small; report "
                "category proportions with 95% CI (Wilson) and standardized residuals."
            )
        elif paired:
            if group_count == 2:
                primary_test = "Stuart-Maxwell test (marginal homogeneity)"
                alternative_tests = [
                    "Bhapkar test",
                    "Exact marginal homogeneity test",
                    "Bowker test of symmetry (for square tables)",
                ]
                effect_size_metric = (
                    "Difference in marginal proportions with 95% CI; common odds ratio / "
                    "Cramér's V with 95% CI"
                )
                assumptions_to_check = [
                    "Paired categorical responses on the same units form a square contingency table",
                    "Marginal homogeneity is the target of both Stuart-Maxwell and Bhapkar; Bowker's test addresses the stricter hypothesis of full symmetry",
                    "Sparse tables require exact marginal homogeneity or Monte Carlo p-values",
                ]
                python_call_hint = (
                    "from statsmodels.stats.contingency_tables import SquareTable; "
                    "SquareTable(table).homogeneity(method='stuart_maxwell')  # or method='bhapkar'; "
                    "report differences in marginal proportions with 95% CI"
                )
                r_call_hint = (
                    "coin::mh_test(~ response | condition, data = df_long); "
                    "DescTools::StuartMaxwellTest(table); DescTools::BhapkarTest(table)"
                )
                rationale_zh = (
                    "两组配对多分类结局需检验边际齐性：首选 Stuart-Maxwell 检验，"
                    "若需同时检验对称性约束可参考 Bhapkar 检验；稀疏表应使用精确或 Monte Carlo "
                    "方法，并报告边际比例差及 95% CI。"
                )
                rationale_en = (
                    "For two paired categorical groups, test marginal homogeneity with the "
                    "Stuart-Maxwell test; the Bhapkar test addresses the same hypothesis with a "
                    "more powerful Wald statistic. Use exact or Monte Carlo inference for sparse tables "
                    "and report differences in marginal proportions with 95% CI."
                )
            else:
                primary_test = "Marginal homogeneity test (GEE for repeated categorical outcomes)"
                alternative_tests = [
                    "Stuart-Maxwell test (for two paired groups)",
                    "Bhapkar test",
                    "Generalized estimating equations (GEE) with exchangeable working correlation",
                ]
                effect_size_metric = (
                    "Differences in marginal proportions with 95% CI; common odds ratio with 95% CI"
                )
                assumptions_to_check = [
                    "Paired/repeated categorical responses on the same units",
                    "Marginal homogeneity / repeated-measures structure",
                    "Sparse tables require exact or Monte Carlo inference",
                    "GEE requires correct working correlation and missingness assumptions",
                ]
                python_call_hint = (
                    "import statsmodels.api as sm; # GEE with an appropriate family for repeated "
                    "categorical outcomes; use coin::mh_test in R for marginal homogeneity"
                )
                r_call_hint = (
                    "coin::mh_test(~ response | condition, data = df_long); "
                    "geepack::geeglm(...); DescTools::StuartMaxwellTest(table)"
                )
                rationale_zh = (
                    "三组及以上配对多分类结局采用边际齐性检验框架（如 GEE）；"
                    "两组情形首选 Stuart-Maxwell 检验，必要时参考 Bhapkar 检验，"
                    "并报告边际比例差及 95% CI。"
                )
                rationale_en = (
                    "For three or more paired categorical groups, use a marginal homogeneity "
                    "framework such as GEE; for two groups prefer the Stuart-Maxwell test and "
                    "consider the Bhapkar test, reporting differences in marginal proportions "
                    "with 95% CI."
                )
        else:
            if sparse_table:
                primary_test = "Fisher's exact test"
                alternative_tests = [
                    "Fisher-Freeman-Halton exact test for R×C tables",
                    "Monte Carlo Pearson chi-square test",
                    "Pearson chi-square test (only if expected counts are adequate)",
                ]
                effect_size_metric = (
                    "Cramér's V with 95% CI (bootstrap); odds ratio with 95% CI"
                )
                assumptions_to_check = [
                    "Minimum expected cell count is < 5, triggering exact or Monte Carlo inference",
                    "Independent observations across subjects and mutually exclusive categories",
                    "For R×C tables use Fisher-Freeman-Halton exact test or Monte Carlo chi-square rather than the 2×2-only Fisher routine",
                ]
                python_call_hint = (
                    "from scipy import stats; stats.chi2_contingency(table, correction=False, "
                    "method=stats.MonteCarloMethod())  "
                    "# or a Fisher-Freeman-Halton implementation for exact R×C p-values"
                )
                r_call_hint = (
                    "fisher.test(table, simulate.p.value = TRUE)  # Fisher-Freeman-Halton / "
                    "Monte Carlo for R×C; fisher.test(table) for exact"
                )
                rationale_zh = (
                    "多分类结局、独立分组且最小期望频数 < 5，首选 Fisher 精确检验/精确推断；"
                    "2×2 表用 Fisher 精确检验，较大 R×C 稀疏表用 Fisher-Freeman-Halton 精确检验"
                    "或 Monte Carlo 卡方，并报告 Cramér's V 及 95% CI。"
                )
                rationale_en = (
                    "For independent categorical groups with a minimum expected cell count < 5, "
                    "prefer Fisher's exact test/exact inference; use Fisher's exact test for 2×2 "
                    "tables and Fisher-Freeman-Halton exact inference or Monte Carlo chi-square "
                    "for larger sparse R×C tables, reporting Cramér's V with 95% CI."
                )
            else:
                primary_test = "Pearson chi-square test"
                alternative_tests = [
                    "Fisher's exact test (if any expected cell count < 5)",
                    "Fisher-Freeman-Halton exact test / Monte Carlo chi-square for larger sparse tables",
                ]
                effect_size_metric = "Cramér's V with 95% CI; odds ratio with 95% CI"
                assumptions_to_check = [
                    "Expected cell count ≥ 5 in at least 80% of cells and none < 1; otherwise use Fisher-Freeman-Halton or Monte Carlo",
                    "Independent observations across subjects and mutually exclusive categories",
                    "Inspect standardized residuals for cells driving the association",
                ]
                python_call_hint = (
                    "from scipy import stats; chi2, p, dof, expected = "
                    "stats.chi2_contingency(table, correction=False)"
                )
                r_call_hint = (
                    "chisq.test(table); fisher.test(table)  "
                    "# switch to exact/Monte Carlo if expected counts < 5"
                )
                rationale_zh = (
                    "多分类结局、独立分组且期望频数满足卡方近似条件时，采用 Pearson 卡方检验；"
                    "若最小期望频数 < 5，改用 Fisher 精确检验、Freeman-Halton 或 Monte Carlo 卡方，"
                    "并报告 Cramér's V 及 95% CI。"
                )
                rationale_en = (
                    "For independent categorical groups with adequate expected cell counts, use "
                    "the Pearson chi-square test; if the minimum expected cell count is < 5, use "
                    "Fisher's exact test, Fisher-Freeman-Halton, or Monte Carlo chi-square, and "
                    "report Cramér's V with 95% CI."
                )

    elif outcome_type == "survival":
        if group_count >= 2:
            primary_test = (
                "Kaplan-Meier survival curves + log-rank test with Cox proportional hazards regression"
            )
        else:
            primary_test = (
                "Kaplan-Meier survival estimate + Cox proportional hazards regression "
                "(log-rank test requires ≥2 groups)"
            )
        alternative_tests = [
            "Cox proportional hazards regression (unadjusted and adjusted models) with Schoenfeld residual PH check",
            "Restricted mean survival time (RMST) difference",
            "Parametric accelerated failure time (AFT) models as sensitivity analysis",
        ]
        effect_size_metric = (
            "Hazard ratio (HR) with 95% CI; restricted mean survival time (RMST) difference "
            "with 95% CI; median survival with 95% CI"
        )
        assumptions_to_check = [
            "Censoring is non-informative and independent of event time",
            "Proportional hazards assumption checked with Schoenfeld residuals (cox.zph / lifelines check_assumptions)",
            "Log-linearity of continuous covariates and correct functional form",
            "Sufficient events per covariate to avoid overfitting",
            "Clearly defined time origin, event definition, and follow-up",
        ]
        python_call_hint = (
            "from lifelines import KaplanMeierFitter, CoxPHFitter; "
            "from lifelines.statistics import logrank_test; "
            "kmf = KaplanMeierFitter().fit(T, event_observed=E); "
            "logrank_test(T1, T2, E1, E2); "
            "cph = CoxPHFitter().fit(df, duration_col='T', event_col='E'); "
            "cph.check_assumptions(df, p_value_threshold=0.05)  # Schoenfeld residuals"
        )
        r_call_hint = (
            "library(survival); fit <- survfit(Surv(time, event) ~ group, data = df); "
            "survdiff(Surv(time, event) ~ group, data = df); "
            "cox <- coxph(Surv(time, event) ~ group, data = df); cox.zph(cox)"
        )
        rationale_zh = (
            "生存结局应同时描述 Kaplan-Meier 曲线、用 log-rank 检验比较组间生存分布，"
            "并以 Cox 比例风险模型估计风险比（HR）及 95% CI；必须用 Schoenfeld 残差检查"
            "比例风险（PH）假设，若不满足可考虑分层 Cox、时变协变量或 RMST 分析。"
        )
        rationale_en = (
            "For survival outcomes, present Kaplan-Meier curves, compare survival distributions "
            "with the log-rank test, and estimate hazard ratios (HR) with 95% CI using Cox "
            "proportional hazards regression; always check the proportional hazards (PH) "
            "assumption with Schoenfeld residuals, considering stratified Cox, time-varying "
            "covariates, or RMST if PH fails."
        )

    elif outcome_type == "count":
        if paired:
            primary_test = (
                "Poisson regression / Poisson GEE for paired count outcomes "
                "(switch to Negative Binomial if overdispersion is detected)"
            )
        elif group_count >= 2:
            primary_test = (
                "Poisson regression with log exposure offset "
                "(switch to Negative Binomial if overdispersion is detected)"
            )
        else:
            primary_test = (
                "Poisson regression / Poisson rate test "
                "(switch to Negative Binomial if overdispersion is detected)"
            )
        alternative_tests = [
            "Negative Binomial regression (NB2)",
            "Quasi-Poisson regression with robust sandwich standard errors",
            "Zero-inflated Poisson / Negative Binomial if excess zeros are present",
        ]
        effect_size_metric = "Incidence rate ratio (IRR) / rate ratio with 95% CI"
        assumptions_to_check = [
            "Explicit overdispersion check: Pearson dispersion statistic (chi-square/df) > 1, Cameron-Trivedi test, or likelihood-ratio test comparing Poisson vs Negative Binomial",
            "Correct log exposure/follow-up offset",
            "Independence of observations (or appropriate GEE/cluster-robust SE for paired/repeated counts)",
            "Check for excess zeros (zero-inflation) and high-leverage outliers",
            "Poisson assumes variance = mean; Negative Binomial allows variance > mean",
        ]
        python_call_hint = (
            "import statsmodels.api as sm; import numpy as np; "
            "pois = sm.GLM(y, X, family=sm.families.Poisson(), offset=np.log(exposure)).fit(); "
            "# check Pearson chi2/df; if overdispersed use "
            "sm.NegativeBinomial(y, X, offset=np.log(exposure)).fit() and compare with LRT"
        )
        r_call_hint = (
            "pois <- glm(y ~ group + offset(log(exposure)), family = poisson, data = df); "
            "performance::check_overdispersion(pois); "
            "nb <- MASS::glm.nb(y ~ group + offset(log(exposure)), data = df)"
        )
        rationale_zh = (
            "计数结局默认使用 Poisson 回归并以 log(暴露量/随访时间) 为 offset；"
            "必须显式检查过度离散（Pearson 离散度 > 1 或 Poisson 与 Negative Binomial 的似然比检验）；"
            "若存在过度离散，改用 Negative Binomial 回归（NB2）或稳健方差 Poisson，并报告 IRR 及 95% CI。"
        )
        rationale_en = (
            "For count outcomes, default to Poisson regression with log exposure/follow-up as "
            "an offset; explicitly check for overdispersion (Pearson dispersion > 1 or a "
            "likelihood-ratio test comparing Poisson vs Negative Binomial). If overdispersion "
            "is present, use Negative Binomial regression (NB2) or quasi-Poisson with robust "
            "standard errors, and report incidence rate ratios with 95% CI."
        )

    else:  # outcome_type == "correlation"
        if normal is True:
            primary_test = "Pearson correlation"
            alternative_tests = [
                "Spearman rank correlation (robust to monotonic non-linearity/outliers)",
                "Kendall's tau-b",
                "Partial correlation / regression (if adjusting for covariates)",
            ]
            effect_size_metric = "Pearson r with 95% CI (Fisher z transformation)"
            assumptions_to_check = [
                "Bivariate normality of both variables",
                "Linear relationship and homoscedasticity",
                "No influential outliers; inspect the scatterplot",
                "Independent paired observations",
            ]
            python_call_hint = (
                "from scipy import stats; res = stats.pearsonr(x, y); "
                "res.statistic, res.confidence_interval(confidence_level=0.95)"
            )
            r_call_hint = "cor.test(x, y, method = 'pearson', conf.level = 0.95)"
            rationale_zh = (
                "相关分析在双变量近似正态、线性关系且无明显离群值时使用 Pearson 相关；"
                "若关系为单调非线性或存在离群值/异常分布，改用 Spearman 秩相关，"
                "并报告相关系数及 95% CI。"
            )
            rationale_en = (
                "Use Pearson correlation when both variables are approximately bivariate "
                "normal with a linear relationship and no influential outliers; if the "
                "relationship is monotonic non-linear or outliers/abnormal distributions are "
                "present, use Spearman rank correlation and report the coefficient with 95% CI."
            )
        else:
            primary_test = "Spearman rank correlation"
            alternative_tests = [
                "Pearson correlation (only if linearity and bivariate normality are established)",
                "Kendall's tau-b",
                "Robust regression or transformation sensitivity analysis",
            ]
            effect_size_metric = (
                "Spearman rho with 95% CI (bootstrap or Fisher z approximation)"
            )
            assumptions_to_check = [
                "Monotonic relationship between variables (not necessarily linear)",
                "Ordinal or non-normal/outlier-prone measurements are acceptable",
                "Handle ties appropriately and inspect the scatterplot",
                "Independent paired observations",
            ]
            python_call_hint = (
                "from scipy import stats; res = stats.spearmanr(x, y); "
                "# bootstrap 95% CI for Spearman rho"
            )
            r_call_hint = (
                "cor.test(x, y, method = 'spearman', conf.level = 0.95, exact = FALSE)"
            )
            rationale_zh = (
                "当分布非正态、存在离群值或关系为单调而非线性时，Spearman 秩相关比 Pearson 相关更稳健；"
                "必须报告 Spearman rho 及 95% CI，并说明单调性假设与离群值处理。"
            )
            rationale_en = (
                "When distributions are non-normal, outliers are present, or the relationship "
                "is monotonic rather than linear, Spearman rank correlation is more robust than "
                "Pearson correlation; report Spearman rho with 95% CI and state the monotonicity "
                "assumption and outlier handling."
            )

    if paired and outcome_type == "survival" and group_count >= 2:
        primary_test = (
            "Stratified log-rank test + Cox proportional hazards regression accounting for matching "
            "(stratified by matched set, or shared frailty)"
        )
        assumptions_to_check.insert(
            0, "Matched or repeated units are correlated; an unstratified log-rank test ignores this"
        )
        python_call_hint = (
            "from lifelines import CoxPHFitter; "
            "cph = CoxPHFitter().fit(df, duration_col='T', event_col='E', strata=['pair_id']); "
            "cph.check_assumptions(df, p_value_threshold=0.05)  # Schoenfeld residuals"
        )
        r_call_hint = (
            "library(survival); survdiff(Surv(time, event) ~ group + strata(pair_id), data = df); "
            "cox <- coxph(Surv(time, event) ~ group + strata(pair_id), data = df); cox.zph(cox); "
            "coxph(Surv(time, event) ~ group + frailty(pair_id), data = df)"
        )
        rationale_zh = (
            "配对/匹配的生存数据须在分析中保留匹配结构：采用按匹配组分层的 log-rank 检验与 Cox 回归，"
            "或共享脆弱（frailty）模型。" + rationale_zh
        )
        rationale_en = (
            "For matched survival data, keep the matching in the analysis: use a log-rank test "
            "and Cox model stratified by matched set, or a shared-frailty Cox model, and report "
            "hazard ratios (HR) with 95% CI. " + rationale_en
        )
    elif paired and outcome_type == "count" and group_count >= 2:
        python_call_hint = (
            "import statsmodels.api as sm; import numpy as np; "
            "gee = sm.GEE(y, X, groups=subject, family=sm.families.Poisson(), "
            "cov_struct=sm.cov_struct.Exchangeable(), offset=np.log(exposure)).fit()  "
            "# robust SE; check the Pearson dispersion"
        )
        r_call_hint = (
            "geepack::geeglm(y ~ group + offset(log(exposure)), id = subject, family = poisson, "
            "corstr = 'exchangeable', data = df)  # rows sorted by subject; "
            "lme4::glmer.nb(y ~ group + offset(log(exposure)) + (1 | subject), data = df)"
        )
    if study_design == "case_control" and outcome_type == "binary" and group_count >= 2:
        effect_size_metric = (
            "Matched-pairs odds ratio (b/c) with 95% CI"
            if paired
            else "Odds ratio with 95% CI (exact or conditional when sparse)"
        )
        alternative_tests = [
            item for item in alternative_tests if "Difference in paired proportions" not in item
        ]
        rationale_en = (
            rationale_en.replace(" or difference in paired proportions with 95% CI", " with 95% CI")
            .replace("Kendall's W or differences in paired proportions", "conditional odds ratios")
            .replace("odds ratios/risk differences", "odds ratios")
        )

    guards: list[dict[str, str]] = []
    if study_design == "case_control" and outcome_type in {"binary", "count"}:
        guards.append(
            _make_guard(
                "odds_ratio_only",
                "high",
                "病例对照研究按结局抽样，无法估计风险、风险差、相对危险度或发病率；"
                "请报告比值比（OR）及 95% CI。",
                "A case-control study samples on the outcome, so risks, risk differences, risk "
                "ratios and incidence rates cannot be estimated from it; report odds ratios "
                "with 95% CI.",
            )
        )
    if study_design == "cross_sectional":
        guards.append(
            _make_guard(
                "no_causal_claim",
                "high",
                "横断面研究只能报告关联，严禁使用因果性或“驱动/导致”表述；"
                "请使用“相关/关联”并说明残余混杂与研究设计局限。",
                "Cross-sectional data support association only; never use causal or driver "
                "wording such as 'causes', 'drives', or 'leads to'. Use association language "
                "and state residual confounding and study-design limitations.",
            )
        )
    if min_group_n is not None and min_group_n < _SMALL_SAMPLE_THRESHOLD:
        guards.append(
            _make_guard(
                "small_sample",
                "medium",
                "小样本（每组 n < 15）时不要仅凭 Shapiro-Wilk 检验判断正态性；"
                "优先采用精确检验或非参数方法，并报告效应量及 95% 置信区间（95% CI）。",
                "With a small sample (min group n < 15), do not rely on Shapiro-Wilk alone "
                "to judge normality; prefer exact or non-parametric tests and report effect "
                "sizes with 95% confidence intervals (95% CI).",
            )
        )
    floor = _exact_test_floor(primary_test, min_group_n)
    if floor is not None:
        detail_zh, detail_en = (
            ("n ≤ 5 对时精确符号秩检验的最小双侧 P 值为 0.0625",
             "with 5 or fewer pairs the smallest two-sided exact signed-rank p-value is 0.0625")
            if floor == "signed_rank"
            else ("每组 3 例（3 对 3）时精确秩和检验的最小双侧 P 值为 0.10",
                  "with 3 versus 3 the smallest two-sided exact rank-sum p-value is 0.10")
        )
        guards.append(
            _make_guard(
                "exact_test_cannot_reach_alpha",
                "high",
                f"{detail_zh}，因此无论差异多大都不可能达到 P < 0.05；"
                "请增加样本量，或仅作描述性报告。",
                f"This sample is too small for significance: {detail_en}, so P < 0.05 may be "
                "impossible however large the effect. Increase the sample or report descriptively.",
            )
        )
    if multiple_comparisons > 1:
        guards.append(
            _make_guard(
                "multiple_testing",
                "medium",
                "存在多重比较（>1 次检验），请采用 Benjamini-Hochberg FDR 或 "
                "Holm-Bonferroni 方法校正，并同时报告未校正与校正后 p 值。",
                "With multiple comparisons (>1 test), control the false discovery rate or "
                "family-wise error using Benjamini-Hochberg FDR or Holm-Bonferroni, and "
                "report both unadjusted and adjusted p-values.",
            )
        )
    guards.append(
        _make_guard(
            "effect_size_and_ci",
            "high",
            "必须同时报告效应量及其 95% 置信区间（95% CI），不得只报告裸 p 值；"
            "并说明效应方向与临床/生物学意义。",
            "Always report the effect size with its 95% confidence interval (95% CI); "
            "never report bare p-values alone, and interpret direction and clinical or "
            "biological relevance.",
        )
    )

    return {
        "outcome_type": outcome_type,
        "group_count": group_count,
        "paired": paired,
        "study_design": study_design,
        "multiple_comparisons": multiple_comparisons,
        "primary_test": primary_test,
        "alternative_tests": alternative_tests,
        "effect_size_metric": effect_size_metric,
        "assumptions_to_check": assumptions_to_check,
        "python_call_hint": python_call_hint,
        "r_call_hint": r_call_hint,
        "rationale_zh": rationale_zh,
        "rationale_en": rationale_en,
        "guards": guards,
    }


def _format_alpha(alpha: float) -> str:
    return format(float(alpha), ".15g")


def _normalize_fdr_method(fdr_method: str | None) -> tuple[str | None, str | None]:
    if fdr_method is None:
        return None, None
    if not isinstance(fdr_method, str) or not fdr_method.strip():
        raise ValueError("fdr_method must be None or a non-empty string")
    raw = fdr_method.strip()
    key = raw.lower().replace("–", "-").replace("—", "-").replace("_", "-")
    key = "-".join(key.split())
    if key in {
        "bh",
        "fdr",
        "fdr-bh",
        "benjamini-hochberg",
        "benjamini-hochberg-fdr",
        "benjamini-hochberg-procedure",
    }:
        return raw, "Benjamini-Hochberg (BH)"
    if key in {"holm", "holm-bonferroni", "holm-bonferroni-method"}:
        return raw, "Holm-Bonferroni (Holm)"
    if key == "bonferroni":
        return raw, "Bonferroni"
    if key in {"by", "benjamini-yekutieli", "benjamini-yekutieli-fdr"}:
        return raw, "Benjamini-Yekutieli (BY)"
    return raw, raw


def _normalize_tests_used(tests_used: Iterable[str] | str) -> list[str]:
    if isinstance(tests_used, str):
        raw_items: list[Any] = [tests_used]
    else:
        if tests_used is None:
            raise ValueError("tests_used must be an iterable of test-name strings")
        try:
            raw_items = list(tests_used)
        except TypeError as exc:
            raise ValueError("tests_used must be an iterable of test-name strings") from exc
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str):
            raise ValueError("tests_used items must be strings")
        label = " ".join(item.split())
        if not label:
            continue
        key = label.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(label)
    return cleaned


def format_table1_footnote(
    tests_used: Iterable[str] | str,
    *,
    alpha: float = 0.05,
    two_sided: bool = True,
    fdr_method: str | None = None,
    lang: str = "zh",
    multiple_comparisons: int = 1,
) -> str:
    """Format a publication-grade Table 1 / Methods statistical footnote.

    ``tests_used`` may be any iterable of test-name strings (or a single
    string).  Duplicate names are removed case-insensitively while preserving
    the first-seen spelling and order.  With more than one comparison the
    footnote says how many there were, corrected or not.
    """

    if (
        isinstance(alpha, bool)
        or not isinstance(alpha, (int, float))
        or not math.isfinite(alpha)
        or not (0 < alpha < 1)
    ):
        raise ValueError("alpha must be a finite number strictly between 0 and 1")
    if not isinstance(lang, str) or lang not in {"zh", "en"}:
        raise ValueError("lang must be 'zh' or 'en'")
    if not isinstance(two_sided, bool):
        raise ValueError("two_sided must be a bool")
    if (
        isinstance(multiple_comparisons, bool)
        or not isinstance(multiple_comparisons, int)
        or multiple_comparisons < 1
    ):
        raise ValueError("multiple_comparisons must be an integer >= 1")
    _, fdr_display = _normalize_fdr_method(fdr_method)
    tests = _normalize_tests_used(tests_used)
    alpha_text = _format_alpha(alpha)

    if lang == "zh":
        if tests:
            intro = f"表 1 脚注：组间比较采用 {'、'.join(tests)}。"
        else:
            intro = "表 1 脚注：未指定具体统计检验方法。"
        design = (
            "连续变量按分布以均数±标准差或中位数（四分位距）表示，"
            "分类变量以频数（百分比）表示。"
        )
        sided = "双侧" if two_sided else "单侧"
        inference = (
            f"所有检验均为{sided}检验，检验水准 α = {alpha_text}，"
            f"P < {alpha_text} 视为差异有统计学意义。"
        )
        if fdr_display:
            multiplicity = f"多重比较采用 {fdr_display} 法校正。"
        else:
            multiplicity = "未进行多重比较校正。"
        if multiple_comparisons > 1:
            multiplicity = f"m = {multiple_comparisons}，{multiplicity}"
        effects = "所有效应量均报告 95% 置信区间（95% CI）。"
        return "".join([intro, design, inference, multiplicity, effects])

    if tests:
        intro = f"Table 1 footnote: Between-group comparisons used {', '.join(tests)}."
    else:
        intro = "Table 1 footnote: No specific statistical tests were specified."
    design = (
        "Continuous variables are summarized as mean ± SD or median (IQR) according to "
        "distribution, and categorical variables as n (%)."
    )
    sided = "two-sided" if two_sided else "one-sided"
    inference = (
        f"All tests were {sided} with a significance level of α = {alpha_text}; "
        f"P < {alpha_text} was considered statistically significant."
    )
    if fdr_display:
        scope = f" across {multiple_comparisons} comparisons" if multiple_comparisons > 1 else ""
        multiplicity = f"Multiplicity{scope} was controlled using the {fdr_display} procedure."
    elif multiple_comparisons > 1:
        multiplicity = (
            f"No multiplicity correction was applied for the {multiple_comparisons} comparisons."
        )
    else:
        multiplicity = "No multiplicity correction was applied."
    effects = "Effect sizes are reported with 95% confidence intervals (95% CI)."
    return " ".join([intro, design, inference, multiplicity, effects])
