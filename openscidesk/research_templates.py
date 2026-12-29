"""Curated, ready-to-run biomedical research workflow templates.

The catalog targets non-CS lab researchers who need reproducible starting points
for common clinical, omics, modeling, and manuscript-revision tasks.  It is
declarative and dependency-free so it imports cleanly under ``python -I -S``.
Starter code strings contain ``TODO`` placeholders and never include invented
clinical data; only an explicit matplotlib export configuration is shared.
"""

from __future__ import annotations

import ast
import copy
import json
import unicodedata
from typing import Any, TypeGuard

__all__ = [
    "RESEARCH_TEMPLATE_CATEGORIES",
    "RESEARCH_TEMPLATE_LANGUAGES",
    "RESEARCH_TEMPLATES",
    "get_research_template",
    "handle",
    "list_research_templates",
    "render_starter_prompt",
    "validate_research_templates",
]

RESEARCH_TEMPLATE_CATEGORIES: tuple[str, ...] = (
    "clinical_stats",
    "omics",
    "modeling",
    "writing",
)

RESEARCH_TEMPLATE_LANGUAGES: tuple[str, ...] = ("python", "r", "checklist")

_REQUIRED_FIELDS: tuple[str, ...] = (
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
)

_MAX_DATA_PATH_LENGTH = 512
_UNSAFE_PATH_CHARS = frozenset("`$;|&<>\"'")

# Shared scientific-rigor guards.  Each template receives its own deep copy.
_CORE_METHODOLOGY_GUARDS: tuple[dict[str, str], ...] = (
    {
        "id": "effect_size_ci",
        "zh": (
            "报告效应量及 95% 置信区间（95% CI），不要只报告 p 值；"
            "同时说明效应量的方向、单位与临床/生物学意义。"
        ),
        "en": (
            "Report effect sizes with 95% confidence intervals (95% CI), "
            "not p-values alone, and state direction, units, and practical "
            "or biological meaning."
        ),
    },
    {
        "id": "association_not_causality",
        "zh": (
            "横断面或观察性数据只能表述为关联，绝不能宣称因果；"
            "明确写出研究设计局限及残余混杂可能。"
        ),
        "en": (
            "Never claim causality from cross-sectional or observational data; "
            "use association language and state study-design limitations and "
            "possible residual confounding."
        ),
    },
    {
        "id": "qc_batch_missingness",
        "zh": (
            "建模前先检查质控（QC）指标、批次效应与缺失情况；"
            "报告缺失比例与处理规则，不要静默插补或静默剔除样本。"
        ),
        "en": (
            "Inspect quality control (QC) metrics, batch effects, and "
            "missingness before modeling; report missingness proportions and "
            "handling rules instead of silently imputing or dropping samples."
        ),
    },
    {
        "id": "preserve_null_results",
        "zh": (
            "保留阴性、无效或非显著结果，如实报告局限性、敏感性与阴性发现，"
            "不得选择性展示或隐藏不利结果。"
        ),
        "en": (
            "Preserve negative, null, and non-significant results; report "
            "limitations, sensitivity analyses, and null findings "
            "transparently rather than hiding unfavorable results."
        ),
    },
    {
        "id": "publication_figure_export",
        "zh": (
            "发表图同时导出矢量 PDF 与 SVG，设置 matplotlib "
            "pdf.fonttype=42、svg.fonttype=\"none\"，并附 300-DPI PNG 预览；"
            "优先使用 Arial 字体，若系统缺失则在图表说明中注明 DejaVu Sans 回退。"
        ),
        "en": (
            "Export publication figures as vector PDF and SVG with "
            "matplotlib pdf.fonttype=42 and svg.fonttype=\"none\", plus a "
            "300-DPI PNG preview; prefer Arial and document the DejaVu Sans "
            "fallback note when Arial is unavailable."
        ),
    },
    {
        "id": "no_fabricated_values",
        "zh": (
            "不得编造任何临床数值、样本量、基因名或参考文献；"
            "缺失信息用 TODO 占位并标记待用户确认。"
        ),
        "en": (
            "Never fabricate clinical numbers, sample sizes, gene names, or "
            "citations; mark unknown inputs with TODO placeholders for the "
            "researcher to confirm."
        ),
    },
    {
        "id": "multiple_testing",
        "zh": (
            "涉及多重假设检验时预先说明校正策略（例如 Benjamini-Hochberg "
            "FDR），并报告未校正与校正后的阈值定义。"
        ),
        "en": (
            "When testing many hypotheses, pre-specify the multiplicity "
            "correction (for example Benjamini-Hochberg FDR) and report both "
            "raw and adjusted threshold definitions."
        ),
    },
)


def _core_guards() -> list[dict[str, str]]:
    return [dict(guard) for guard in _CORE_METHODOLOGY_GUARDS]


_CLINICAL_TABLE1_CODE = r'''# Clinical baseline "Table 1" starter code (non-CS friendly).
# TODO: confirm the study is observational/cross-sectional and report
# associations only; never claim causality.
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

DATA_PATH = Path("TODO_replace_with_local_deidentified_cohort.csv")
OUT_DIR = Path("results")
OUT_DIR.mkdir(parents=True, exist_ok=True)

# TODO: replace with de-identified column names from your data dictionary.
GROUP_COL = "TODO_group_column"
CONTINUOUS_COLS = ["TODO_continuous_1", "TODO_continuous_2"]
CATEGORICAL_COLS = ["TODO_categorical_1"]
MISSING_CODES = ["", "NA", "NaN", "Unknown"]  # TODO: align with data dictionary


def load_cohort(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, na_values=MISSING_CODES, keep_default_na=True)
    required = {GROUP_COL, *CONTINUOUS_COLS, *CATEGORICAL_COLS}
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Missing required columns: {missing}")
    return df


def median_iqr(series: pd.Series) -> str:
    clean = series.dropna()
    if clean.empty:
        return "NA"
    q1, median, q3 = clean.quantile([0.25, 0.5, 0.75])
    return f"{median:.2f} [{q1:.2f}, {q3:.2f}]"


def n_pct(series: pd.Series, level: object) -> str:
    # Drop missing values before astype(str), which would turn them into "nan".
    clean = series.dropna().astype(str)
    if clean.empty:
        return "NA"
    count = int((clean == level).sum())
    return f"{count} ({100.0 * count / len(clean):.1f}%)"


def smd(a: pd.Series, b: pd.Series) -> float:
    """Standardized mean difference: report effect size, not p alone."""
    a, b = a.dropna(), b.dropna()
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return float("nan")
    pooled_var = (
        (na - 1) * a.var(ddof=1) + (nb - 1) * b.var(ddof=1)
    ) / (na + nb - 2)
    if not np.isfinite(pooled_var) or pooled_var <= 0:
        return float("nan")
    return float((a.mean() - b.mean()) / np.sqrt(pooled_var))


def continuous_p(a: pd.Series, b: pd.Series) -> float:
    a, b = a.dropna(), b.dropna()
    if len(a) < 2 or len(b) < 2:
        return float("nan")
    return float(stats.mannwhitneyu(a, b, alternative="two-sided").pvalue)


def categorical_smd(a: pd.Series, b: pd.Series, levels: list[str]) -> float:
    """Yang & Dalton (2012) standardized difference across all levels, >= 0."""
    a, b = a.dropna().astype(str), b.dropna().astype(str)
    if a.empty or b.empty or len(levels) < 2:
        return float("nan")
    # The last level follows from the others.
    p1 = np.array([(a == level).mean() for level in levels[:-1]])
    p2 = np.array([(b == level).mean() for level in levels[:-1]])
    cov = (np.diag(p1) - np.outer(p1, p1) + np.diag(p2) - np.outer(p2, p2)) / 2
    diff = p1 - p2
    if not np.any(diff):
        return 0.0
    if np.linalg.matrix_rank(cov) < len(diff):
        return float("nan")  # e.g. a level that fills one group completely
    return float(np.sqrt(diff @ np.linalg.solve(cov, diff)))


def categorical_test(values: pd.Series, group: pd.Series) -> tuple[str, float]:
    """One test per variable: Fisher for sparse 2x2 tables, else chi-square."""
    counts = pd.crosstab(values, group)
    if counts.shape[0] < 2 or counts.shape[1] < 2:
        return "not tested (one level)", float("nan")
    result = stats.chi2_contingency(counts, correction=False)
    if (result.expected_freq >= 5).all():
        return "Pearson chi-square", float(result.pvalue)
    if counts.shape == (2, 2):
        return "Fisher exact", float(stats.fisher_exact(counts).pvalue)
    # TODO: merge rare levels or use an exact r x c test before reporting this.
    return "Pearson chi-square (expected count < 5)", float(result.pvalue)


def main() -> None:
    df = load_cohort(DATA_PATH)
    # QC first: inspect group counts and missingness before summarizing.
    qc = pd.DataFrame(
        {
            "n_rows": [len(df)],
            "missing_total": [int(df.isna().sum().sum())],
            "missing_group": [int(df[GROUP_COL].isna().sum())],
        }
    )
    qc.to_csv(OUT_DIR / "table1_qc_overview.csv", index=False)
    missingness = df.isna().mean().rename("missing_fraction").to_frame()
    missingness.to_csv(OUT_DIR / "table1_missingness.csv")

    groups = list(pd.unique(df[GROUP_COL].dropna()))
    if len(groups) != 2:
        raise ValueError(
            "TODO: pre-specify the two comparison groups; "
            f"found {len(groups)} groups"
        )
    # "overall" is the two groups together, so rows without a group stay out;
    # table1_qc_overview.csv counts them.
    df = df[df[GROUP_COL].notna()]
    g1, g2 = df[df[GROUP_COL] == groups[0]], df[df[GROUP_COL] == groups[1]]
    rows: list[dict[str, object]] = [
        {
            "variable": GROUP_COL,
            "summary_format": "group (n)",
            "overall": f"all (n={len(df)})",
            "group_1": f"{groups[0]} (n={len(g1)})",
            "group_2": f"{groups[1]} (n={len(g2)})",
            "missing_n": 0,
        }
    ]
    for col in CONTINUOUS_COLS:
        overall = pd.to_numeric(df[col], errors="coerce")
        x1 = pd.to_numeric(g1[col], errors="coerce")
        x2 = pd.to_numeric(g2[col], errors="coerce")
        rows.append(
            {
                "variable": col,
                "summary_format": "median [IQR]",
                "overall": median_iqr(overall),
                "group_1": median_iqr(x1),
                "group_2": median_iqr(x2),
                "effect_size_smd": smd(x1, x2),
                "test": "Mann-Whitney U",
                "p_value": continuous_p(x1, x2),
                # Counts blanks and entries that are not numbers, e.g. "<5".
                "missing_n": int(overall.isna().sum()),
            }
        )
    for col in CATEGORICAL_COLS:
        levels = sorted(df[col].dropna().astype(str).unique())
        test, p_value = categorical_test(df[col], df[GROUP_COL])
        rows.append(
            {
                "variable": col,
                "summary_format": "all levels",
                "effect_size_smd": categorical_smd(g1[col], g2[col], levels),
                "test": test,
                "p_value": p_value,
                "missing_n": int(df[col].isna().sum()),
            }
        )
        for level in levels:
            rows.append(
                {
                    "variable": f"{col} = {level}",
                    "summary_format": "n (%)",
                    "overall": n_pct(df[col], level),
                    "group_1": n_pct(g1[col], level),
                    "group_2": n_pct(g2[col], level),
                    "missing_n": int(df[col].isna().sum()),
                }
            )
    table1 = pd.DataFrame(
        rows,
        columns=[
            "variable", "summary_format", "overall", "group_1", "group_2",
            "effect_size_smd", "test", "p_value", "missing_n",
        ],
    )
    table1.to_csv(OUT_DIR / "table1_baseline.csv", index=False)
    (OUT_DIR / "table1_methods_skeleton.md").write_text(
        "TODO: describe cohort setting, eligibility, missing-data handling, "
        "two-group comparison tests, and SMD/95% CI reporting.\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
'''


_SURVIVAL_KM_COX_CODE = r'''# Kaplan-Meier and Cox proportional hazards starter code.
# TODO: confirm time zero, event definition, censoring rule, and study design.
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402
from lifelines import CoxPHFitter, KaplanMeierFitter  # noqa: E402
from lifelines.statistics import logrank_test  # noqa: E402

DATA_PATH = Path("TODO_replace_with_local_deidentified_cohort.csv")
OUT_DIR = Path("results")
OUT_DIR.mkdir(parents=True, exist_ok=True)

# TODO: replace with de-identified column names from your data dictionary.
TIME_COL = "TODO_followup_time"
EVENT_COL = "TODO_event_indicator"  # TODO: 1 = event, 0 = censored
GROUP_COL = "TODO_group_column"
COVARIATES = ["TODO_covariate_1", "TODO_covariate_2"]

plt.rcParams.update(
    {
        "pdf.fonttype": 42,
        "svg.fonttype": "none",
        "font.family": "sans-serif",
        # Prefer Arial; DejaVu Sans is the documented fallback note if absent.
        "font.sans-serif": ["Arial", "DejaVu Sans"],
        "font.size": 10,
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)


def save_figure(fig: plt.Figure, stem: str) -> None:
    fig.savefig(OUT_DIR / f"{stem}.pdf", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.svg", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.png", dpi=300, bbox_inches="tight")


def load_survival_data(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    required = {TIME_COL, EVENT_COL, GROUP_COL, *COVARIATES}
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Missing required columns: {missing}")
    df = df.copy()
    df[TIME_COL] = pd.to_numeric(df[TIME_COL], errors="coerce")
    df[EVENT_COL] = pd.to_numeric(df[EVENT_COL], errors="coerce")
    if df[[TIME_COL, EVENT_COL]].isna().any().any():
        raise ValueError("TODO: document missing time/event handling before fit")
    if (df[TIME_COL] <= 0).any():
        raise ValueError("TODO: resolve non-positive follow-up times")
    if not set(df[EVENT_COL].dropna().unique()).issubset({0, 1}):
        raise ValueError("EVENT_COL must be coded 1 = event, 0 = censored")
    return df


def main() -> None:
    df = load_survival_data(DATA_PATH)
    # QC: check group counts, event counts, and missingness before modeling.
    qc = df.groupby(GROUP_COL, dropna=False)[EVENT_COL].agg(["count", "sum"])
    qc.to_csv(OUT_DIR / "survival_qc_by_group.csv")
    missingness = df.isna().mean().rename("missing_fraction").to_frame()
    missingness.to_csv(OUT_DIR / "survival_missingness.csv")

    groups = [g for g in pd.unique(df[GROUP_COL].dropna())]
    if len(groups) != 2:
        raise ValueError("TODO: pre-specify the two groups for log-rank test")
    if not df.loc[df[GROUP_COL].notna(), EVENT_COL].any():
        raise ValueError("No events recorded: check EVENT_COL (1 = event)")
    g1, g2 = df[df[GROUP_COL] == groups[0]], df[df[GROUP_COL] == groups[1]]
    logrank = logrank_test(
        g1[TIME_COL],
        g2[TIME_COL],
        event_observed_A=g1[EVENT_COL],
        event_observed_B=g2[EVENT_COL],
    )
    pd.DataFrame(
        {
            "group_1": [str(groups[0])],
            "group_2": [str(groups[1])],
            "logrank_statistic": [float(logrank.test_statistic)],
            "logrank_p_value": [float(logrank.p_value)],
        }
    ).to_csv(OUT_DIR / "survival_logrank.csv", index=False)

    fig, ax = plt.subplots(figsize=(6.0, 4.5))
    kmf = KaplanMeierFitter()
    for label, subset in df.groupby(GROUP_COL):  # same patients as the log-rank test
        kmf.fit(
            subset[TIME_COL],
            subset[EVENT_COL],
            label=str(label),
        )
        kmf.plot_survival_function(ax=ax, ci_show=True)
    ax.set_xlabel("Time (TODO specify unit)")
    ax.set_ylabel("Survival probability")
    ax.set_title("Kaplan-Meier survival curves (TODO: cohort label)")
    ax.legend(title=GROUP_COL, frameon=False)
    save_figure(fig, "km_survival")
    plt.close(fig)

    # TODO: confirm covariates/confounders are pre-specified, not data-picked.
    # Keep the group in the model: its hazard ratio is the adjusted comparison.
    covariates = [col for col in COVARIATES if col != GROUP_COL]
    model_cols = [TIME_COL, EVENT_COL, GROUP_COL, *covariates]
    analysis = df[model_cols].dropna().copy()
    if analysis[GROUP_COL].nunique() < 2 or not analysis[EVENT_COL].any():
        raise ValueError(
            "Complete cases lack a group or any event; review covariate missingness"
        )
    group_term = f"{GROUP_COL}: {groups[1]} vs {groups[0]}"
    analysis[GROUP_COL] = (analysis[GROUP_COL] == groups[1]).astype(int)
    analysis = analysis.rename(columns={GROUP_COL: group_term})
    # Text covariates become 0/1 columns against their first level, e.g. sex_M.
    # TODO: categories stored as numbers (stage 1, 2, 3) are treated as a trend.
    text_cols = [
        col for col in covariates if not pd.api.types.is_numeric_dtype(analysis[col])
    ]
    analysis = pd.get_dummies(
        analysis, columns=text_cols, drop_first=True, dtype=float
    )
    cph = CoxPHFitter()
    cph.fit(analysis, duration_col=TIME_COL, event_col=EVENT_COL)
    summary = cph.summary[
        [
            "exp(coef)",
            "exp(coef) lower 95%",
            "exp(coef) upper 95%",
            "p",
        ]
    ].copy()
    summary.to_csv(OUT_DIR / "cox_hazard_ratios.csv")
    # TODO: inspect proportional hazards assumption, e.g. cph.check_assumptions
    # and report any violation plus sensitivity analysis in the methods.
    (OUT_DIR / "survival_methods_skeleton.md").write_text(
        "TODO: state follow-up origin, event/censoring definitions, KM/log-rank "
        "use, Cox covariates, PH diagnostics, and association-only wording.\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
'''


_DIFFERENTIAL_EXPRESSION_CODE = r'''# Differential expression volcano plot starter code.
# TODO: confirm design formula, contrast direction, and pre-specified thresholds.
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

DATA_PATH = Path("TODO_replace_with_deidentified_de_results.csv")
OUT_DIR = Path("results")
OUT_DIR.mkdir(parents=True, exist_ok=True)

GENE_COL = "TODO_gene_symbol"
LOG2FC_COL = "TODO_log2_fold_change"
PVALUE_COL = "TODO_pvalue"
# TODO: fill from the pre-registered analysis plan before plotting.
ABS_LOG2FC_CUTOFF: float | None = None
FDR_CUTOFF: float | None = None
LABEL_TOP_N = None  # TODO: set how many top genes to label (or 0 for none)

plt.rcParams.update(
    {
        "pdf.fonttype": 42,
        "svg.fonttype": "none",
        "font.family": "sans-serif",
        # Prefer Arial; DejaVu Sans is the documented fallback note if absent.
        "font.sans-serif": ["Arial", "DejaVu Sans"],
        "font.size": 10,
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)


def benjamini_hochberg(pvalues: np.ndarray) -> np.ndarray:
    p = np.asarray(pvalues, dtype=float)
    if np.any(~np.isfinite(p)) or np.any((p < 0) | (p > 1)):
        raise ValueError("p-values must be finite and within [0, 1]")
    n = p.size
    if n == 0:
        return p.copy()
    order = np.argsort(p)
    ranked = p[order]
    adjusted = ranked * n / np.arange(1, n + 1)
    adjusted = np.minimum.accumulate(adjusted[::-1])[::-1]
    out = np.empty_like(adjusted)
    out[order] = np.clip(adjusted, 0.0, 1.0)
    return out


def save_figure(fig: plt.Figure, stem: str) -> None:
    fig.savefig(OUT_DIR / f"{stem}.pdf", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.svg", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.png", dpi=300, bbox_inches="tight")


def main() -> None:
    if ABS_LOG2FC_CUTOFF is None or FDR_CUTOFF is None:
        raise ValueError("TODO: pre-specify effect-size and FDR thresholds")
    df = pd.read_csv(DATA_PATH)
    required = {GENE_COL, LOG2FC_COL, PVALUE_COL}
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Missing required columns: {missing}")

    # QC: report missingness and duplicate genes before any filtering.
    qc = pd.DataFrame(
        {
            "n_rows": [len(df)],
            "duplicate_genes": [int(df[GENE_COL].duplicated().sum())],
            "missing_gene": [int(df[GENE_COL].isna().sum())],
            "missing_log2fc": [int(df[LOG2FC_COL].isna().sum())],
            "missing_pvalue": [int(df[PVALUE_COL].isna().sum())],
        }
    )
    qc.to_csv(OUT_DIR / "de_qc_overview.csv", index=False)
    df = df.dropna(subset=[GENE_COL, LOG2FC_COL, PVALUE_COL]).copy()
    df[LOG2FC_COL] = pd.to_numeric(df[LOG2FC_COL], errors="coerce")
    df[PVALUE_COL] = pd.to_numeric(df[PVALUE_COL], errors="coerce")
    df = df.dropna(subset=[LOG2FC_COL, PVALUE_COL]).copy()
    df["fdr_bh"] = benjamini_hochberg(df[PVALUE_COL].to_numpy())
    df["neg_log10_fdr"] = -np.log10(df["fdr_bh"].clip(lower=np.finfo(float).tiny))

    is_up = (df[LOG2FC_COL] >= ABS_LOG2FC_CUTOFF) & (df["fdr_bh"] <= FDR_CUTOFF)
    is_down = (df[LOG2FC_COL] <= -ABS_LOG2FC_CUTOFF) & (df["fdr_bh"] <= FDR_CUTOFF)
    df["direction"] = np.select(
        [is_up, is_down],
        ["up", "down"],
        default="not_significant",
    )
    df.to_csv(OUT_DIR / "de_results_with_fdr.csv", index=False)
    counts = df["direction"].value_counts().rename_axis("direction")
    counts.to_frame("n_genes").to_csv(OUT_DIR / "de_direction_counts.csv")

    fig, ax = plt.subplots(figsize=(6.0, 5.0))
    colors = {
        "up": "#B2182B",
        "down": "#2166AC",
        "not_significant": "#BDBDBD",
    }
    for direction, subset in df.groupby("direction"):
        ax.scatter(
            subset[LOG2FC_COL],
            subset["neg_log10_fdr"],
            s=10,
            alpha=0.7,
            c=colors[direction],
            label=direction,
            edgecolors="none",
        )
    if LABEL_TOP_N:
        top = df.nsmallest(int(LABEL_TOP_N), "fdr_bh")
        for gene, x, y in zip(
            top[GENE_COL], top[LOG2FC_COL], top["neg_log10_fdr"]
        ):
            ax.annotate(str(gene), (x, y), fontsize=7)
    ax.axvline(ABS_LOG2FC_CUTOFF, color="#636363", ls="--", lw=0.8)
    ax.axvline(-ABS_LOG2FC_CUTOFF, color="#636363", ls="--", lw=0.8)
    ax.axhline(
        -np.log10(FDR_CUTOFF), color="#636363", ls="--", lw=0.8
    )
    ax.set_xlabel("log2 fold change (TODO contrast)")
    ax.set_ylabel("-log10 Benjamini-Hochberg FDR")
    ax.set_title("Differential expression volcano (TODO cohort)")
    ax.legend(frameon=False)
    save_figure(fig, "de_volcano")
    plt.close(fig)
    (OUT_DIR / "de_methods_skeleton.md").write_text(
        "TODO: state contrast, normalization, filtering, multiple-testing "
        "correction, pre-specified thresholds, and null/negative findings.\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
'''


_SINGLE_CELL_CODE = r'''# Single-cell QC, clustering, and marker starter code.
# TODO: confirm species gene naming, sample/batch metadata, and QC thresholds.
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import scanpy as sc  # noqa: E402

DATA_PATH = Path("TODO_replace_with_deidentified.h5ad")
OUT_DIR = Path("results")
OUT_DIR.mkdir(parents=True, exist_ok=True)

MITO_PREFIX = "MT-"  # TODO: confirm human "MT-" vs mouse "mt-" gene names
SAMPLE_COL = "TODO_sample_or_batch_column"
MIN_GENES = None  # TODO: pre-specify after QC review (or use MAD-based rule)
MAX_MITO_PCT = None  # TODO: pre-specify
MIN_COUNTS = None  # TODO: pre-specify
N_PCS = 30  # TODO: justify or select from elbow/variance plot
N_NEIGHBORS = 15  # TODO: justify or report sensitivity analysis
RESOLUTION = 1.0  # TODO: justify clustering resolution
RANDOM_SEED = 42  # TODO: record in methods

plt.rcParams.update(
    {
        "pdf.fonttype": 42,
        "svg.fonttype": "none",
        "font.family": "sans-serif",
        # Prefer Arial; DejaVu Sans is the documented fallback note if absent.
        "font.sans-serif": ["Arial", "DejaVu Sans"],
        "font.size": 10,
    }
)
sc.settings.figdir = str(OUT_DIR)


def save_figure(fig: plt.Figure, stem: str) -> None:
    fig.savefig(OUT_DIR / f"{stem}.pdf", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.svg", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.png", dpi=300, bbox_inches="tight")


def main() -> None:
    if DATA_PATH.suffix != ".h5ad":
        raise ValueError("TODO: use sc.read_10x_mtx for 10x directories")
    adata = sc.read_h5ad(DATA_PATH)
    if SAMPLE_COL in adata.obs.columns:
        batch_counts = adata.obs[SAMPLE_COL].value_counts(dropna=False)
        batch_counts.to_csv(OUT_DIR / "sc_cells_per_batch.csv")
    else:
        (OUT_DIR / "sc_batch_note.txt").write_text(
            "TODO: confirm whether multiple batches/samples exist and how "
            "batch effects will be inspected before biological interpretation.\n",
            encoding="utf-8",
        )

    adata.var["mt"] = adata.var_names.str.upper().str.startswith(
        MITO_PREFIX.upper()
    )
    sc.pp.calculate_qc_metrics(
        adata,
        qc_vars=["mt"],
        percent_top=None,
        log1p=False,
        inplace=True,
    )
    qc_cols = ["n_genes_by_counts", "total_counts", "pct_counts_mt"]
    qc_summary = adata.obs[qc_cols].describe().T
    qc_summary.to_csv(OUT_DIR / "sc_qc_summary.csv")
    # TODO: inspect QC distributions by sample/batch before filtering and report
    # how many cells/genes are excluded at each step.
    if MIN_GENES is None or MAX_MITO_PCT is None or MIN_COUNTS is None:
        raise ValueError("TODO: review QC summary and pre-specify thresholds")
    keep = (
        (adata.obs["n_genes_by_counts"] >= MIN_GENES)
        & (adata.obs["total_counts"] >= MIN_COUNTS)
        & (adata.obs["pct_counts_mt"] <= MAX_MITO_PCT)
    )
    adata = adata[keep].copy()
    sc.pp.filter_genes(adata, min_cells=3)  # TODO: justify min_cells

    sc.pp.normalize_total(adata)
    sc.pp.log1p(adata)
    # Marker tests read adata.raw: all genes, log-normalized and not scaled.
    adata.raw = adata
    sc.pp.highly_variable_genes(adata, n_top_genes=2000)  # TODO: justify
    adata = adata[:, adata.var["highly_variable"]].copy()
    sc.pp.scale(adata, max_value=10)  # TODO: confirm scaling choice
    sc.tl.pca(adata, n_comps=N_PCS, random_state=RANDOM_SEED)
    sc.pp.neighbors(adata, n_neighbors=N_NEIGHBORS, random_state=RANDOM_SEED)
    sc.tl.umap(adata, random_state=RANDOM_SEED)
    sc.tl.leiden(adata, resolution=RESOLUTION, random_state=RANDOM_SEED)
    sc.tl.rank_genes_groups(adata, "leiden", method="wilcoxon", use_raw=True)

    markers = sc.get.rank_genes_groups_df(adata, group=None)
    markers.to_csv(OUT_DIR / "sc_leiden_markers.csv", index=False)

    fig = sc.pl.umap(
        adata,
        color=["leiden"] + ([SAMPLE_COL] if SAMPLE_COL in adata.obs else []),
        wspace=0.35,
        show=False,
        return_fig=True,
    )
    save_figure(fig, "sc_umap_qc_clusters")
    plt.close(fig)
    (OUT_DIR / "sc_methods_skeleton.md").write_text(
        "TODO: state tissue/species, batch handling, QC thresholds, "
        "normalization, HVGs, PCA/neighbors/UMAP/Leiden parameters, marker "
        "test, and caution that clusters are associations not cell-type proof.\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
'''


_DIAGNOSTIC_ROC_CODE = r'''# Diagnostic ROC, calibration, and discrimination starter code.
# TODO: confirm prediction time horizon, validation design, and score definition.
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from sklearn.calibration import calibration_curve  # noqa: E402
from sklearn.metrics import (  # noqa: E402
    brier_score_loss,
    roc_auc_score,
    roc_curve,
)

DATA_PATH = Path("TODO_replace_with_deidentified_predictions.csv")
OUT_DIR = Path("results")
OUT_DIR.mkdir(parents=True, exist_ok=True)

OUTCOME_COL = "TODO_binary_outcome"  # TODO: 1 = case, 0 = control
SCORE_COL = "TODO_predicted_probability"
N_BOOTSTRAP = 2000  # TODO: pre-specify
N_CALIBRATION_BINS = 5  # TODO: pre-specify
RANDOM_SEED = 42  # TODO: record in methods

plt.rcParams.update(
    {
        "pdf.fonttype": 42,
        "svg.fonttype": "none",
        "font.family": "sans-serif",
        # Prefer Arial; DejaVu Sans is the documented fallback note if absent.
        "font.sans-serif": ["Arial", "DejaVu Sans"],
        "font.size": 10,
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)


def bootstrap_auc_ci(
    y_true: np.ndarray, y_score: np.ndarray, n_boot: int, seed: int
) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    values: list[float] = []
    n = len(y_true)
    for _ in range(n_boot):
        idx = rng.integers(0, n, size=n)
        if np.unique(y_true[idx]).size < 2:
            continue
        values.append(float(roc_auc_score(y_true[idx], y_score[idx])))
    if not values:
        return float("nan"), float("nan")
    low, high = np.percentile(values, [2.5, 97.5])
    return float(low), float(high)


def save_figure(fig: plt.Figure, stem: str) -> None:
    fig.savefig(OUT_DIR / f"{stem}.pdf", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.svg", bbox_inches="tight")
    fig.savefig(OUT_DIR / f"{stem}.png", dpi=300, bbox_inches="tight")


def main() -> None:
    df = pd.read_csv(DATA_PATH)
    required = {OUTCOME_COL, SCORE_COL}
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Missing required columns: {missing}")
    missingness = df[sorted(required)].isna().mean()
    missingness.to_csv(OUT_DIR / "roc_missingness.csv")
    df = df.dropna(subset=[OUTCOME_COL, SCORE_COL]).copy()
    y_true = pd.to_numeric(df[OUTCOME_COL], errors="raise").to_numpy()
    y_score = pd.to_numeric(df[SCORE_COL], errors="raise").to_numpy()
    if not set(np.unique(y_true)).issubset({0, 1}):
        raise ValueError("OUTCOME_COL must be binary 0/1")
    if np.unique(y_true).size < 2:
        raise ValueError("Discrimination needs both cases (1) and controls (0)")
    if np.any((y_score < 0) | (y_score > 1)):
        raise ValueError("SCORE_COL must be a probability within [0, 1]")

    auc = float(roc_auc_score(y_true, y_score))
    auc_low, auc_high = bootstrap_auc_ci(
        y_true, y_score, N_BOOTSTRAP, RANDOM_SEED
    )
    brier = float(brier_score_loss(y_true, y_score))
    metrics = pd.DataFrame(
        {
            "metric": ["auc", "auc_ci_low", "auc_ci_high", "brier_score"],
            "value": [auc, auc_low, auc_high, brier],
            "n_analyzed": [len(df)] * 4,
        }
    )
    metrics.to_csv(OUT_DIR / "roc_metrics.csv", index=False)

    fpr, tpr, _ = roc_curve(y_true, y_score)
    prob_true, prob_pred = calibration_curve(
        y_true,
        y_score,
        n_bins=N_CALIBRATION_BINS,
        strategy="quantile",
    )
    fig, (ax_roc, ax_cal) = plt.subplots(1, 2, figsize=(10.0, 4.5))
    ax_roc.plot(fpr, tpr, color="#2166AC", label=f"AUC = {auc:.3f}")
    ax_roc.plot([0, 1], [0, 1], color="#BDBDBD", ls="--", lw=0.8)
    ax_roc.set_xlabel("1 - specificity")
    ax_roc.set_ylabel("Sensitivity")
    ax_roc.set_title("ROC curve (TODO validation cohort)")
    ax_roc.legend(frameon=False)
    ax_cal.plot(prob_pred, prob_true, marker="o", color="#B2182B")
    ax_cal.plot([0, 1], [0, 1], color="#BDBDBD", ls="--", lw=0.8)
    ax_cal.set_xlabel("Predicted probability")
    ax_cal.set_ylabel("Observed proportion")
    ax_cal.set_title("Calibration curve (TODO binning)")
    save_figure(fig, "roc_calibration")
    plt.close(fig)
    # TODO: report calibration intercept/slope if appropriate and note whether
    # validation was internal only; avoid causal claims and optimism bias.
    (OUT_DIR / "roc_methods_skeleton.md").write_text(
        "TODO: state case definition, score construction, validation split or "
        "external validation, AUC with 95% CI, calibration method, Brier "
        "score, and clinical utility caveats.\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
'''


_MANUSCRIPT_REVISION_CHECKLIST = r'''# Manuscript Revision & Rigor Audit Checklist

Use this checklist to audit a manuscript revision or response letter before
resubmission. Replace every `TODO` with manuscript-specific details; do not
invent numbers, citations, or reviewer requests.

## 1. Reviewer comment traceability
- [ ] TODO: Number each reviewer comment (R1.1, R1.2, ...) and map it to a response paragraph and tracked change.
- [ ] TODO: Confirm every requested analysis is completed or explicitly declined with a scientific rationale.
- [ ] TODO: Verify line/page references in the response letter match the revised manuscript.

## 2. Statistics and study design
- [ ] Report effect sizes with 95% confidence intervals (95% CI), not p-values alone.
- [ ] Never claim causality from cross-sectional or observational data; use association language and state residual confounding.
- [ ] Inspect batch effects, QC metrics, and missingness before modeling; document exclusion and imputation rules.
- [ ] Pre-specify and report multiple-testing correction (e.g., Benjamini-Hochberg FDR).
- [ ] Preserve negative, null, and non-significant results; report limitations and sensitivity analyses transparently.

## 3. Figures and tables
- [ ] Export publication figures as vector PDF and SVG with matplotlib `pdf.fonttype=42` and `svg.fonttype="none"`.
- [ ] Provide a 300-DPI PNG preview for review and confirm fonts render correctly.
- [ ] Prefer Arial; if unavailable, add the Arial/DejaVu Sans fallback note to the figure legend or methods.
- [ ] Verify every table/figure callout matches the source analysis output and sample counts.

## 4. Narrative and reporting discipline
- [ ] TODO: Check acronym definitions, units, time horizons, and cohort description against the protocol.
- [ ] TODO: Keep abstract, results, and conclusion wording consistent with the strength of evidence.
- [ ] TODO: Add data/code availability, ethics statement, and reporting-guideline items (STROBE/CONSORT/PRISMA/TRIPOD as applicable).
- [ ] TODO: Confirm every reference exists and matches the cited claim; no fabricated citations.

## 5. Final delivery
- [ ] TODO: Produce a clean revised manuscript, tracked-changes copy, point-by-point response letter, and change summary.
- [ ] TODO: Record software versions, analysis dates, and any new analysis scripts in a reproducible folder.
'''


def _template(
    *,
    template_id: str,
    title_zh: str,
    title_en: str,
    summary_zh: str,
    summary_en: str,
    category: str,
    language: str,
    required_packages: list[str],
    starter_code: str,
    expected_deliverables: list[str],
) -> dict[str, Any]:
    return {
        "id": template_id,
        "title_zh": title_zh,
        "title_en": title_en,
        "summary_zh": summary_zh,
        "summary_en": summary_en,
        "category": category,
        "language": language,
        "required_packages": list(required_packages),
        "methodology_guards": _core_guards(),
        "starter_code": starter_code,
        "expected_deliverables": list(expected_deliverables),
    }


RESEARCH_TEMPLATES: dict[str, dict[str, Any]] = {
    "clinical_baseline_table1": _template(
        template_id="clinical_baseline_table1",
        title_zh="临床基线特征表（Table 1）",
        title_en="Clinical Baseline Characteristics Table (Table 1)",
        summary_zh=(
            "基于脱敏临床队列生成可复现的基线特征表：按分组汇总连续变量"
            "（中位数与四分位距）和分类变量（n 与百分比），输出缺失情况、"
            "标准化均值差与统计检验结果，供论文基线表与方法学描述使用。"
        ),
        summary_en=(
            "Generate a reproducible baseline characteristics table from a "
            "de-identified clinical cohort: summarize continuous variables "
            "(median and IQR) and categorical variables (n and %) by group, "
            "with missingness, standardized mean differences, and statistical "
            "tests for manuscript Table 1 and methods drafting."
        ),
        category="clinical_stats",
        language="python",
        required_packages=["pandas", "scipy", "statsmodels"],
        starter_code=_CLINICAL_TABLE1_CODE,
        expected_deliverables=[
            "Three-line baseline Table 1 exported as CSV (DOCX-ready when python-docx is available)",
            "Missingness and QC overview tables (CSV)",
            "Methods paragraph skeleton describing cohort, comparisons, and missing-data handling",
        ],
    ),
    "survival_km_cox": _template(
        template_id="survival_km_cox",
        title_zh="生存分析：Kaplan-Meier 与 Cox 回归",
        title_en="Survival Analysis: Kaplan-Meier and Cox Regression",
        summary_zh=(
            "对脱敏随访数据绘制带置信区间的 Kaplan-Meier 生存曲线，完成"
            "log-rank 检验与多变量 Cox 比例风险回归，输出 HR 及 95% 置信区间，"
            "并提示比例风险假设检验与删失规则核对。"
        ),
        summary_en=(
            "Plot Kaplan-Meier survival curves with confidence bands, run a "
            "log-rank test, and fit a multivariable Cox proportional hazards "
            "model on de-identified follow-up data, exporting hazard ratios "
            "with 95% CI and reminders for proportional hazards diagnostics."
        ),
        category="clinical_stats",
        language="python",
        required_packages=["pandas", "lifelines", "matplotlib"],
        starter_code=_SURVIVAL_KM_COX_CODE,
        expected_deliverables=[
            "Kaplan-Meier figure as vector PDF, SVG, and 300-DPI PNG preview",
            "Cox hazard ratio table with 95% CI and log-rank summary (CSV)",
            "Methods skeleton covering time origin, event/censoring, covariates, and PH diagnostics",
        ],
    ),
    "differential_expression_volcano": _template(
        template_id="differential_expression_volcano",
        title_zh="差异表达火山图与多重检验校正",
        title_en="Differential Expression Volcano Plot with FDR Control",
        summary_zh=(
            "读取差异表达结果表，检查缺失与重复基因，按 Benjamini-Hochberg "
            "方法校正 FDR，依据预先设定的效应量与 FDR 阈值分类上下调基因，"
            "导出火山图、带 FDR 的结果表与方向计数。"
        ),
        summary_en=(
            "Load a differential expression results table, check missingness "
            "and duplicate genes, apply Benjamini-Hochberg FDR correction, "
            "classify up/down genes using pre-specified effect-size and FDR "
            "thresholds, and export a volcano plot, annotated results, and "
            "direction counts."
        ),
        category="omics",
        language="python",
        required_packages=["pandas", "numpy", "scipy", "matplotlib"],
        starter_code=_DIFFERENTIAL_EXPRESSION_CODE,
        expected_deliverables=[
            "Volcano plot as vector PDF, SVG, and 300-DPI PNG preview",
            "Differential expression table with raw p-values and BH FDR (CSV)",
            "Direction count summary and methods skeleton including thresholds and null findings",
        ],
    ),
    "single_cell_qc_cluster": _template(
        template_id="single_cell_qc_cluster",
        title_zh="单细胞转录组质控与聚类",
        title_en="Single-Cell RNA-seq QC and Clustering",
        summary_zh=(
            "面向单细胞 h5ad 数据的质控与聚类流程模板：计算线粒体比例等 "
            "QC 指标，按样本/批次检查细胞分布，在预先设定阈值后过滤、归一化、"
            "筛选高变基因并完成 PCA、邻居图、UMAP、Leiden 聚类与标志基因分析。"
        ),
        summary_en=(
            "Single-cell h5ad QC and clustering workflow template: compute "
            "mitochondrial and library QC metrics, inspect per-sample/batch "
            "cell distributions, filter with pre-specified thresholds, "
            "normalize, select HVGs, and run PCA, neighbor graph, UMAP, Leiden "
            "clustering, and marker gene analysis."
        ),
        category="omics",
        language="python",
        required_packages=["scanpy", "anndata", "matplotlib"],
        starter_code=_SINGLE_CELL_CODE,
        expected_deliverables=[
            "QC summary and per-batch cell counts (CSV)",
            "UMAP cluster figure as vector PDF, SVG, and 300-DPI PNG preview",
            "Leiden marker gene table (CSV) and methods skeleton documenting QC/batch handling",
        ],
    ),
    "diagnostic_roc_calibration": _template(
        template_id="diagnostic_roc_calibration",
        title_zh="诊断模型 ROC 与校准评估",
        title_en="Diagnostic Model ROC and Calibration Assessment",
        summary_zh=(
            "评估二分类诊断或预测模型的区分度与校准度：计算 AUC 及 bootstrap "
            "95% 置信区间、Brier 评分和分位数校准曲线，输出 ROC/校准组合图"
            "与指标表，并提醒区分内部验证与外部验证。"
        ),
        summary_en=(
            "Evaluate discrimination and calibration of a binary diagnostic or "
            "prediction model: compute AUC with bootstrap 95% CI, Brier score, "
            "and a quantile calibration curve, export a combined ROC/calibration "
            "figure and metrics table, and flag internal vs external validation."
        ),
        category="modeling",
        language="python",
        required_packages=["numpy", "pandas", "scikit-learn", "matplotlib"],
        starter_code=_DIAGNOSTIC_ROC_CODE,
        expected_deliverables=[
            "Combined ROC and calibration figure as vector PDF, SVG, and 300-DPI PNG preview",
            "Model performance metrics table with AUC, 95% CI, and Brier score (CSV)",
            "Methods skeleton covering validation design, case definition, and clinical utility caveats",
        ],
    ),
    "manuscript_revision_audit": _template(
        template_id="manuscript_revision_audit",
        title_zh="论文修回与统计报告核查清单",
        title_en="Manuscript Revision and Statistical Reporting Audit Checklist",
        summary_zh=(
            "面向论文修回与审稿回复的结构化核查清单，逐项核对审稿意见映射、"
            "效应量与 95% 置信区间、因果措辞、QC/批次与缺失处理、阴性结果保留、"
            "矢量图与 300-DPI 导出以及报告规范条目。"
        ),
        summary_en=(
            "A structured checklist for manuscript revisions and response "
            "letters covering reviewer-comment traceability, effect sizes with "
            "95% CI, causal wording, QC/batch and missingness handling, "
            "preservation of null results, vector and 300-DPI figure export, "
            "and reporting-guideline items."
        ),
        category="writing",
        language="checklist",
        required_packages=[],
        starter_code=_MANUSCRIPT_REVISION_CHECKLIST,
        expected_deliverables=[
            "Completed item-by-item revision and rigor audit checklist (Markdown)",
            "Point-by-point response letter skeleton mapped to manuscript changes",
            "Final statistical reporting, figure-export, and limitations verification notes",
        ],
    ),
}


def _has_control_chars(value: str) -> bool:
    for char in value:
        if ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F:
            return True
        if unicodedata.category(char) == "Cc":
            return True
        if char in "\u2028\u2029":
            return True
    return False


def _is_non_empty_text(value: Any) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not _has_control_chars(value)
    )


def _sanitize_data_path(data_path: Any) -> str:
    if not isinstance(data_path, str):
        raise ValueError("data_path must be a string")
    cleaned = data_path.strip()
    if not cleaned:
        raise ValueError("data_path must not be empty")
    if len(cleaned) > _MAX_DATA_PATH_LENGTH:
        raise ValueError(
            f"data_path exceeds {_MAX_DATA_PATH_LENGTH} characters"
        )
    if _has_control_chars(cleaned):
        raise ValueError("data_path must not contain control characters")
    if any(char in _UNSAFE_PATH_CHARS for char in cleaned):
        raise ValueError(
            "data_path must not contain shell or markup injection characters"
        )
    parts = cleaned.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        raise ValueError(
            "data_path must not contain parent-directory traversal ('..')"
        )
    return cleaned


def list_research_templates(
    category: str | None = None, language: str | None = None
) -> list[dict[str, Any]]:
    """Return deep copies of templates, optionally filtered by category/language.

    Raises:
        ValueError: If ``category`` or ``language`` is not a known value.
    """
    if category is not None:
        if (
            not isinstance(category, str)
            or category not in RESEARCH_TEMPLATE_CATEGORIES
        ):
            raise ValueError(
                f"unknown research template category: {category!r}; "
                f"expected one of {', '.join(RESEARCH_TEMPLATE_CATEGORIES)}"
            )
    if language is not None:
        if (
            not isinstance(language, str)
            or language not in RESEARCH_TEMPLATE_LANGUAGES
        ):
            raise ValueError(
                f"unknown research template language: {language!r}; "
                f"expected one of {', '.join(RESEARCH_TEMPLATE_LANGUAGES)}"
            )
    results: list[dict[str, Any]] = []
    for template in RESEARCH_TEMPLATES.values():
        if category is not None and template["category"] != category:
            continue
        if language is not None and template["language"] != language:
            continue
        results.append(copy.deepcopy(template))
    return results


def get_research_template(template_id: str) -> dict[str, Any]:
    """Return a deep copy of a single research template by ID.

    Raises:
        KeyError: If ``template_id`` is unknown.
    """
    if not isinstance(template_id, str) or template_id not in RESEARCH_TEMPLATES:
        raise KeyError(f"unknown research template: {template_id!r}")
    return copy.deepcopy(RESEARCH_TEMPLATES[template_id])


def render_starter_prompt(
    template_id: str, *, lang: str = "zh", data_path: str | None = None
) -> str:
    """Render a bilingual starter prompt for a research template.

    The prompt combines the template goal, an optional sanitized local
    ``data_path``, required deliverables, methodology guards, and starter code.

    Raises:
        KeyError: If ``template_id`` is unknown.
        ValueError: If ``lang`` is not ``"zh"`` or ``"en"``, or ``data_path``
            fails sanitization (control characters, traversal, injection).
    """
    template = get_research_template(template_id)
    if lang not in ("zh", "en"):
        raise ValueError(f"unsupported prompt language: {lang!r}; use 'zh' or 'en'")
    sanitized_path = (
        _sanitize_data_path(data_path) if data_path is not None else None
    )
    language = template["language"]
    if lang == "zh":
        lines = [
            f"# 研究分析起步提示：{template['title_zh']}",
            "",
            "## 目标",
            template["summary_zh"],
            "",
            "## 数据路径",
        ]
        if sanitized_path is None:
            lines.append(
                "尚未提供数据路径；请先向研究者确认本地脱敏数据文件路径，"
                "并核对列名、缺失编码与样本量。"
            )
        else:
            lines.append(
                f"请仅使用以下本地脱敏数据路径：`{sanitized_path}`；"
                "处理前先核对文件是否存在、列名、缺失编码与样本量。"
            )
        guards = "\n".join(
            f"{index}. {guard['zh']}"
            for index, guard in enumerate(
                template["methodology_guards"], start=1
            )
        )
        deliverables = "\n".join(
            f"- {item}" for item in template["expected_deliverables"]
        )
        packages = (
            "、".join(template["required_packages"])
            if template["required_packages"]
            else "无（纯文本核查清单）"
        )
        lines.extend(
            [
                "",
                "## 方法学护栏（必须遵守）",
                guards,
                "",
                "## 交付物",
                deliverables,
                "",
                "## 环境与模板信息",
                f"- 类别：{template['category']}",
                f"- 语言：{language}",
                f"- 依赖包：{packages}",
                "",
                f"## 起始代码（{language}）",
                f"```{language}",
                template["starter_code"].rstrip(),
                "```",
            ]
        )
        return "\n".join(lines) + "\n"

    lines = [
        f"# Research Starter Prompt: {template['title_en']}",
        "",
        "## Goal",
        template["summary_en"],
        "",
        "## Data path",
    ]
    if sanitized_path is None:
        lines.append(
            "No data path provided yet; ask the researcher to confirm a local "
            "de-identified data file path before inspecting columns, missing "
            "codes, and sample size."
        )
    else:
        lines.append(
            f"Use only this local de-identified data path: `{sanitized_path}`. "
            "Before analysis, verify the file exists and confirm column names, "
            "missing codes, and sample size."
        )
    guards = "\n".join(
        f"{index}. {guard['en']}"
        for index, guard in enumerate(template["methodology_guards"], start=1)
    )
    deliverables = "\n".join(
        f"- {item}" for item in template["expected_deliverables"]
    )
    packages = (
        ", ".join(template["required_packages"])
        if template["required_packages"]
        else "none (plain-text audit checklist)"
    )
    lines.extend(
        [
            "",
            "## Methodology guards (mandatory)",
            guards,
            "",
            "## Required deliverables",
            deliverables,
            "",
            "## Template metadata",
            f"- Category: {template['category']}",
            f"- Language: {language}",
            f"- Required packages: {packages}",
            "",
            f"## Starter code ({language})",
            f"```{language}",
            template["starter_code"].rstrip(),
            "```",
        ]
    )
    return "\n".join(lines) + "\n"


def _validate_guards(
    template_id: str, guards: Any, errors: list[str]
) -> None:
    if not isinstance(guards, list) or not guards:
        errors.append(
            f"{template_id}: methodology_guards must be a non-empty list"
        )
        return
    seen_ids: set[str] = set()
    for index, guard in enumerate(guards):
        if isinstance(guard, str):
            if not _is_non_empty_text(guard):
                errors.append(
                    f"{template_id}: methodology_guards[{index}] must be "
                    "non-empty text"
                )
            continue
        if not isinstance(guard, dict):
            errors.append(
                f"{template_id}: methodology_guards[{index}] must be a dict "
                "or string"
            )
            continue
        guard_id = guard.get("id")
        if not _is_non_empty_text(guard_id):
            errors.append(
                f"{template_id}: methodology_guards[{index}] missing valid id"
            )
        else:
            seen_ids.add(guard_id)
        for field in ("zh", "en"):
            if not _is_non_empty_text(guard.get(field)):
                errors.append(
                    f"{template_id}: methodology_guards[{index}].{field} "
                    "must be non-empty text"
                )
    required_ids = {guard["id"] for guard in _CORE_METHODOLOGY_GUARDS}
    missing_ids = sorted(required_ids - seen_ids)
    if missing_ids:
        errors.append(
            f"{template_id}: missing core methodology guards: "
            f"{', '.join(missing_ids)}"
        )


def validate_research_templates() -> list[str]:
    """Return validation errors for the catalog; empty list means valid.

    Checks required fields, IDs, categories, languages, package declarations,
    methodology-guard coverage, starter-code placeholders, and ``ast.parse``
    syntax for every ``"python"`` template.
    """
    errors: list[str] = []
    if not isinstance(RESEARCH_TEMPLATES, dict) or not RESEARCH_TEMPLATES:
        return ["RESEARCH_TEMPLATES must be a non-empty dict"]

    for template_id, template in RESEARCH_TEMPLATES.items():
        if not _is_non_empty_text(template_id):
            errors.append(f"invalid template key: {template_id!r}")
            continue
        if not isinstance(template, dict):
            errors.append(f"{template_id}: template must be a dict")
            continue
        for field in _REQUIRED_FIELDS:
            if field not in template:
                errors.append(f"{template_id}: missing required field {field!r}")
        if template.get("id") != template_id:
            errors.append(
                f"{template_id}: id field {template.get('id')!r} does not "
                "match key"
            )
        for field in (
            "title_zh",
            "title_en",
            "summary_zh",
            "summary_en",
        ):
            if field in template and not _is_non_empty_text(template[field]):
                errors.append(
                    f"{template_id}: {field} must be a non-empty string "
                    "without control characters"
                )
        if "starter_code" in template and (
            not isinstance(template["starter_code"], str)
            or not template["starter_code"].strip()
        ):
            errors.append(
                f"{template_id}: starter_code must be a non-empty string"
            )
        category = template.get("category")
        if category not in RESEARCH_TEMPLATE_CATEGORIES:
            errors.append(
                f"{template_id}: unknown category {category!r}; expected one "
                f"of {', '.join(RESEARCH_TEMPLATE_CATEGORIES)}"
            )
        language = template.get("language")
        if language not in RESEARCH_TEMPLATE_LANGUAGES:
            errors.append(
                f"{template_id}: unknown language {language!r}; expected one "
                f"of {', '.join(RESEARCH_TEMPLATE_LANGUAGES)}"
            )
        required_packages = template.get("required_packages")
        if not isinstance(required_packages, list):
            errors.append(
                f"{template_id}: required_packages must be a list"
            )
        else:
            if language == "checklist" and required_packages:
                errors.append(
                    f"{template_id}: checklist templates must declare no "
                    "required_packages"
                )
            if language == "python" and not required_packages:
                errors.append(
                    f"{template_id}: python templates must declare "
                    "required_packages"
                )
            seen_packages: set[str] = set()
            for package in required_packages:
                if not _is_non_empty_text(package):
                    errors.append(
                        f"{template_id}: invalid package entry {package!r}"
                    )
                    continue
                if package in seen_packages:
                    errors.append(
                        f"{template_id}: duplicate package {package!r}"
                    )
                seen_packages.add(package)
        _validate_guards(
            template_id, template.get("methodology_guards"), errors
        )
        starter_code = template.get("starter_code")
        if isinstance(starter_code, str) and starter_code.strip():
            if "TODO" not in starter_code:
                errors.append(
                    f"{template_id}: starter_code must include TODO "
                    "placeholders"
                )
            if language == "python":
                try:
                    ast.parse(starter_code)
                except SyntaxError as exc:
                    errors.append(
                        f"{template_id}: python starter_code failed "
                        f"ast.parse: {exc.msg} (line {exc.lineno})"
                    )
        deliverables = template.get("expected_deliverables")
        if not isinstance(deliverables, list) or not deliverables:
            errors.append(
                f"{template_id}: expected_deliverables must be a non-empty list"
            )
        elif not all(_is_non_empty_text(item) for item in deliverables):
            errors.append(
                f"{template_id}: expected_deliverables entries must be "
                "non-empty strings"
            )
    return errors


def _json(handler: Any, payload: Any, status: int = 200) -> None:
    handler._json(payload, status)


def _error(
    handler: Any,
    message: str,
    status: int = 400,
    code: str = "invalid_request",
) -> None:
    _json(
        handler,
        {"ok": False, "error": str(message), "code": code},
        status,
    )


def _read_json_body(handler: Any) -> Any:
    reader = getattr(handler, "_body", None)
    if not callable(reader):
        return {}
    try:
        value = reader()
    except Exception:  # noqa: BLE001 — malformed request bodies are a 400
        return None
    if isinstance(value, (bytes, bytearray)):
        try:
            return json.loads(bytes(value).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _query_param(query: Any, key: str) -> Any:
    if not isinstance(query, dict):
        return None
    value = query.get(key)
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    return value


def handle(
    handler: Any,
    method: str,
    sub: str,
    query: dict,
    cfg: Any,
    store: Any,
    runner: Any,
) -> bool:
    """Dispatch ``GET /`` / ``GET /list`` and ``POST /render`` template routes."""
    method = str(method or "").upper()
    if not isinstance(sub, str):
        return False

    if method == "GET" and sub in ("/", "/list"):
        raw_category = _query_param(query, "category")
        raw_language = _query_param(query, "language")
        try:
            templates = list_research_templates(
                category=raw_category, language=raw_language
            )
        except ValueError as exc:
            _error(handler, str(exc), 400, "invalid_filter")
            return True
        _json(handler, {"ok": True, "templates": templates}, 200)
        return True

    if method == "POST" and sub == "/render":
        body = _read_json_body(handler)
        if not isinstance(body, dict):
            _error(
                handler,
                "request body must be a JSON object",
                400,
                "invalid_body",
            )
            return True
        template_id = body.get("template_id")
        if not _is_non_empty_text(template_id):
            _error(
                handler,
                "template_id must be a non-empty string without control "
                "characters",
                400,
                "invalid_template_id",
            )
            return True
        lang = body.get("lang", "zh")
        if lang is None:
            lang = "zh"
        if not isinstance(lang, str) or lang not in ("zh", "en"):
            _error(handler, "lang must be 'zh' or 'en'", 400, "invalid_lang")
            return True
        data_path = body.get("data_path")
        try:
            prompt = render_starter_prompt(
                template_id, lang=lang, data_path=data_path
            )
        except KeyError:
            _error(
                handler,
                f"unknown research template: {template_id!r}",
                404,
                "template_not_found",
            )
            return True
        except ValueError as exc:
            _error(handler, str(exc), 400, "invalid_request")
            return True
        _json(
            handler,
            {"ok": True, "template_id": template_id, "prompt": prompt},
            200,
        )
        return True

    return False
