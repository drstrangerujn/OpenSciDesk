# OpenSciDesk Offline Research Toolkit Handbook

[简体中文](research-toolkit_zh.md) · [Lab Quickstart](lab-quickstart.md) · [Back to project overview](../README.md)

OpenSciDesk bundles a set of biomedical research helpers that run locally and offline. They cover clinical data health checks and de-identification, sample size and power, statistical test selection, journal figure preflight checks, EQUATOR reporting checklists, bibliography and citation checks, and submission bundling. The core calculations use only the Python standard library and do not contact the network, call a cloud model, or upload files. The same input produces consistent results within the same version.

About tokens: these tools consume no tokens when executed locally. If you ask the assistant in a conversation to run them or explain the output, that conversation turn is billed as normal model usage. For installation and model setup, see the [Lab Quickstart](lab-quickstart.md); the Chinese version of this handbook is [OpenSciDesk 离线科研工具箱使用手册](research-toolkit_zh.md).

## Quick Reference

| What you need to do | When to use it | Module | Token cost for local execution |
| --- | --- | --- | --- |
| Clinical data health check, PII scan, reversible de-identification | Before sending a table to a model or colleague, or uploading it | `openscidesk/preview/data_health.py` | None |
| Sample size, power, and dropout inflation | Before writing a grant, ethics application, or methods section | `openscidesk/sample_size.py` | None |
| Choosing a statistical test and writing Table 1 footnotes | Before analysis or before finalizing a table | `openscidesk/stat_advisor.py` | None |
| Journal figure preflight and plotting parameters | After making figures and before submission | `openscidesk/documents/journal_specs.py` | None |
| EQUATOR reporting checklist self-check | Before submission, to catch missing methods or results reporting | `openscidesk/review/reporting_checklists.py` | None |
| Bibliography parsing, deduplication, and citation cross-check | While revising or preparing `.bib` / `.ris` files before submission | `openscidesk/documents/bib_audit.py` | None |
| One-click bundle of figures, tables, methods draft, and ZIP | For submission, archiving, or sharing with collaborators | `openscidesk/documents/deliverable_bundle.py` | None |

“None” means the local execution itself consumes no tokens. Asking a model in a chat turn to interpret or rewrite the result still counts toward that conversation's usage.

## Before You Start: Three Ways to Use the Toolkit

1. **In a conversation**: describe where the file is and what you want done, and the assistant calls these functions locally. This suits lab members who do not write code. Chat turns consume model tokens, so keep only the parts that truly need model judgment in the conversation.
2. **A local Python script (recommended for batch work, 0 tokens)**: save an example below as a `.py` file and, from the project directory, run `PYTHONPATH=. python3 your_script.py` in a terminal. The desktop app includes a Python runtime, so no extra installation is normally needed. Paths and numbers in the examples are illustrative; replace them with your own files and parameters.
3. **Local HTTP routes (for UI or integration work, 0 tokens)**: the toolkit routes live under `/api/v1/osd/toolkit/`, for example `GET /api/v1/osd/toolkit/journals`, `POST /api/v1/osd/toolkit/sample-size`, and `POST /api/v1/osd/toolkit/bib-audit`. Data health checks also expose `GET /api/v1/osd/preview/data-health`. See `openscidesk/research_toolkit_routes.py` for the full route list.

---

## 1. Clinical Data Health Checks and Reversible De-identification

**When to use it**: when you receive a clinical table, bibliography, PDF, or single-cell matrix and are about to analyze it or share it. Check encoding, missingness, duplicate rows, and column types first, then confirm whether any values could directly identify a patient.

**Module**: `openscidesk/preview/data_health.py`

| Function | Purpose | Key details |
| --- | --- | --- |
| `inspect_data_health(path, *, max_rows=2000, filename=None)` | Produce a data health card | Counts all rows; column statistics use the first `max_rows` rows, and a `warnings` entry notes when sampling occurred |
| `scan_file_pii(path, *, max_rows=500)` | Scan a table for personal identifying information only | Reads the first 500 rows by default; returns masked samples only, never raw values |
| `is_valid_prc_id_18(value)` | Validate an 18-character PRC Resident ID number | Checks the format, birth date, and ISO 7064 Mod 11-2 check character |
| `anonymize_tabular_file(src_path, out_path, mapping_dir, *, columns=None)` | Write an anonymized copy and a reversible mapping file | `mapping_dir` must be outside the output workspace; optionally restrict which columns are processed |
| `deanonymize_table(src_path, mapping_path, out_path)` | Restore an anonymized table locally | `out_path` must not overwrite the source file |

### Supported Files and Checks

| File type | What is checked |
| --- | --- |
| `.csv`, `.tsv`, `.xlsx` | Detects encoding in this order: `UTF-8-SIG` (UTF-8 with BOM), then `UTF-8`, then `GB18030`; warns when a legacy Chinese encoding is decoded. Detects delimiters (TSV always uses tabs; CSV chooses among `,`, `\t`, `;`, `|`). Reports row and column counts, missing-cell percentage, duplicate rows in the sampled rows, inferred type per column, missing rate, unique value count, minimum, median, and maximum. Warns about columns with more than 30% missing values, constant columns, and mixed numeric/text values. Numeric extremes are withheld for columns that contain PII. |
| `.bib`, `.ris` | Bibliography entry count; BibTeX also reports counts by entry type. Warns when no entries are found. |
| `.pdf` | Estimates page count roughly by scanning uncompressed page objects and looks for embedded text hints; image-only PDFs trigger an OCR reminder. The page count is a heuristic only. |
| `.h5ad`, `.rds` | Checks whether the file header matches the HDF5 or RDS serialization signature; reminds you to use remote compute or sampled reads when the file exceeds 100 MB. |

### Personal Identifying Information (PII) Detection

The scanner matches column names and cell values for the following categories. Header matching supports common Chinese and English names (for example `patient_name`, `phone`, `mrn`, `email`, `dob`, and `address`).

| Category code | Meaning | Risk level |
| --- | --- | --- |
| `prc_national_id` | 18-character PRC Resident ID number (strict birth-date and checksum validation) | High |
| `phone` | Mobile or contact phone number (mainland and international formats) | High |
| `mrn` | Medical record, inpatient, or outpatient number, or patient ID | High |
| `patient_name` | Patient name | High |
| `email` | Email address | Low |
| `address` | Street or mailing address | Low |
| `dob` | Date of birth | Low |

Any high-risk category makes the overall risk level `high`. If no high-risk category is found but other categories are present, the level is `low`. No findings gives `none`. The returned `findings` contain only masked samples (for example, first and last characters retained with the rest replaced by `*`) and match counts; **raw PII values are never returned**.

### Anonymization and Restoration

When high-risk PII is found, create an anonymized copy locally first:

1. Call `anonymize_tabular_file` to write an anonymized copy inside the same workspace; the source file is left unchanged.
2. By default, every detected sensitive column is replaced with readable IDs: patient names become `PAT_0001`, ID numbers `ID_0001`, phones `TEL_0001`, MRNs `MRN_0001`, emails `EML_0001`, addresses `ADR_0001`, and dates of birth `DOB_0001`. Identical raw values map to the same ID so later column-wise analysis stays consistent.
3. The reversible mapping file is stored outside the workspace. The app's default location is `~/.openscidesk/pii-mappings/<session_id>/<filename>.mapping.json`, with directory mode `0700` and file mode `0600`. The API returns only the mapping path and SHA-256, never the mapping content.
4. To restore the table, call `deanonymize_table` locally with a new output path. Treat the mapping file like a key: do not upload it, do not include it in the workspace or sharing bundles, and do not commit it to version control.

**Example**:

```python
from pathlib import Path
from openscidesk.preview.data_health import (
    anonymize_tabular_file,
    deanonymize_table,
    inspect_data_health,
)

card = inspect_data_health("data/cohort.csv")
print(card["encoding"], card["pii"]["risk_level"])
for warning in card["warnings"]:
    print(warning)

mapping_dir = Path.home() / ".openscidesk" / "pii-mappings" / "demo-session"
anon = anonymize_tabular_file(
    "data/cohort.csv",
    "data/cohort_anon.csv",
    mapping_dir,  # must be outside the output workspace
)
print(anon["anonymized_columns"], anon["mapping_sha256"])

restored = deanonymize_table(
    "data/cohort_anon.csv",
    anon["mapping_path"],
    "data/cohort_restored.csv",
)
print(restored["restored_values"])
```

**Practical notes**:

- Encoding detection cannot repair garbled content. If the table still looks wrong, save the source as UTF-8 in a spreadsheet program and import it again.
- PII detection relies on column-name rules and regular expressions; it is a first screen, not an exhaustive audit. Even with `low` or `none`, have a person check for unusual formats before sharing.
- Anonymization works on tabular files (CSV, TSV, XLSX). Writing `.xlsx` needs the optional `openpyxl` package; if it is unavailable, save the table as CSV first and then anonymize it.
- These tools do not replace ethics review, informed consent, or data-use agreements. Manage the data and mapping files according to your organization's rules even after de-identification.

---

## 2. Sample Size and Power Calculators

**When to use it**: when writing a grant application, ethics submission, or methods section and you need to state how many participants are required per group, why that number is justified, and how many to recruit after accounting for dropout.

**Module**: `openscidesk/sample_size.py`

| Function | When it applies | Required arguments | Optional arguments (defaults) |
| --- | --- | --- | --- |
| `sample_size_two_means(mean_diff, sd, ...)` | Comparing means between two independent groups (continuous outcome) | Mean difference `mean_diff`, standard deviation `sd` | `alpha=0.05`, `power=0.80`, `ratio=1.0`, `two_sided=True`, `dropout_rate=0.0` |
| `sample_size_two_proportions(p1, p2, ...)` | Comparing two proportions or rates | Proportions `p1` and `p2` (must differ) | `alpha=0.05`, `power=0.80`, `ratio=1.0`, `two_sided=True`, `continuity_correction=False`, `dropout_rate=0.0` |
| `sample_size_paired_means(mean_diff, sd_diff, ...)` | Paired designs (before/after or matched pairs) with a mean difference | Mean difference `mean_diff`, SD of paired differences `sd_diff` | `alpha=0.05`, `power=0.80`, `two_sided=True`, `dropout_rate=0.0` |
| `sample_size_survival_logrank(hr, event_prob, ...)` | Time-to-event outcomes using the Schoenfeld log-rank formula | Hazard ratio `hr` (must not equal 1), overall event probability `event_prob` | `alpha=0.05`, `power=0.80`, `ratio=1.0`, `two_sided=True`, `dropout_rate=0.0` |
| `sample_size_single_proportion_ci(expected_prop, half_width, ...)` | Precision of a single proportion (confidence-interval half-width), not a two-group power calculation | Expected proportion `expected_prop`, target half-width `half_width` | `confidence=0.95`, `dropout_rate=0.0` |
| `format_grant_justification(result, *, lang="zh")` | Turn a calculation result into a ready-to-paste sample-size justification paragraph | A result dictionary from any calculator above | `lang="zh"` for Chinese; `lang="en"` for English |
| `norm_cdf(z)`, `norm_ppf(p)` | Standard normal cumulative distribution and quantile functions | `z` or probability `p` | Available for custom derivations; rarely called directly |

Notes:

- `ratio` is the allocation ratio `n2 / n1`, default `1.0` for equal groups. Enter the planned ratio for unequal allocation.
- `dropout_rate` is the anticipated proportion of dropout or invalid cases and must lie in `[0, 1)`. The tool inflates **each group** with ceiling rounding: `ceil(n / (1 - dropout_rate))`, rather than adding one flat percentage to the total.
- The result contains `method`, `formula_name`, `params`, `n_group1`, `n_group2`, `n_total`, `n_group1_with_dropout`, `n_group2_with_dropout`, and `n_total_with_dropout`; survival calculations also return `required_events`.
- Inputs are validated strictly. For example, `p1 == p2`, `hr == 1.0`, `ratio <= 0`, `alpha` outside `(0, 1)`, `dropout_rate` outside `[0, 1)`, or a non-finite number raises `ValueError` instead of returning a plausible-looking number.
- `format_grant_justification` fits Chinese grant paragraphs, ethics applications, and English methods sections. It formats existing results without changing parameters or inventing a rationale. Add the source of each parameter (previous literature, pilot data, or a minimal clinically important difference) around the paragraph.

**Example (parameters are illustrative only)**:

```python
from openscidesk.sample_size import format_grant_justification, sample_size_two_means

result = sample_size_two_means(
    mean_diff=5.0,
    sd=10.0,
    alpha=0.05,
    power=0.80,
    ratio=1.0,
    two_sided=True,
    dropout_rate=0.15,
)
print(result["n_group1"], result["n_group2"], result["n_total_with_dropout"])
print(format_grant_justification(result, lang="zh"))
print(format_grant_justification(result, lang="en"))
```

This example yields 63 participants per group (126 total). With 15% dropout and ceiling rounding, enrolment becomes 75 per group (150 total). When substituting your own parameters, check the result against clinical feasibility and ethics requirements.

---

## 3. Statistical Test Advisor and Table 1 Footnotes

**When to use it**: when you are unsure which test to use; when writing a Table 1 or methods section and need a complete, standard footnote; or when you want to confirm wording boundaries for cross-sectional studies, small samples, or multiple comparisons.

**Module**: `openscidesk/stat_advisor.py`

`recommend_stat_test` accepts:

```python
recommend_stat_test(
    outcome_type,
    group_count,
    *,
    paired=False,
    normal=None,
    equal_variance=None,
    min_group_n=None,
    min_expected_cell=None,
    study_design="observational",
    multiple_comparisons=1,
)
```

It returns a primary test, alternative tests, the effect-size metric to report, assumptions to check, Python and R call hints, Chinese and English rationales, and a list of mandatory `guards`. It advises only; it does not read or run your data.

### Seven Outcome Types

`OUTCOME_TYPES` contains seven values:

| Value | Meaning | Typical examples |
| --- | --- | --- |
| `continuous` | Continuous variable | Blood pressure, BMI, scale score |
| `binary` | Binary outcome | Responder/non-responder, positive/negative |
| `categorical` | Unordered categorical outcome | Blood group, pathological subtype |
| `ordinal` | Ordered categorical outcome | Disease stage, graded score |
| `survival` | Time to event with censoring | Progression-free or overall survival |
| `count` | Counts or rates | Outpatient visits, adverse events |
| `correlation` | Association between two continuous variables | Relationship between two biomarkers |

### Six Study Designs

`STUDY_DESIGNS` contains six values: `observational` (default), `cross_sectional`, `cohort`, `case_control`, `rct`, and `experimental`.

### Fixed Rules

- **Welch's t-test is the default for two independent groups with a continuous outcome**; equal variances are not assumed. Student's t-test is suggested only when you explicitly pass `equal_variance=True` (equal variances already established by checks).
- **For a binary outcome with independent groups and a minimum expected cell count below 5** (`min_expected_cell < 5`), Fisher's exact test is preferred. Larger sparse contingency tables receive Fisher-Freeman-Halton exact test or Monte Carlo chi-square suggestions.
- `normal=None` means normality has not been established: non-small samples take the approximately normal route, while a minimum group size below 15 switches to non-parametric or exact methods. `normal=True` explicitly requests a parametric method, but the small-sample guard still appears.
- `min_group_n`, `min_expected_cell`, and `multiple_comparisons` affect reminders and some default choices only; they never change your data or compute results.

### Mandatory Guards

| Code | Trigger | Severity | What to do |
| --- | --- | --- | --- |
| `no_causal_claim` | `study_design="cross_sectional"` | high | Cross-sectional studies support association only. Avoid causal or driver wording such as “causes”, “drives”, or “leads to”, and state residual confounding and design limitations. |
| `small_sample` | `min_group_n < 15` | medium | Do not rely on Shapiro-Wilk alone to judge normality. Prefer exact or non-parametric tests and report effect sizes with 95% confidence intervals. |
| `multiple_testing` | `multiple_comparisons > 1` | medium | Control false discovery or family-wise error with Benjamini-Hochberg FDR or Holm-Bonferroni, and report both unadjusted and adjusted p-values. |
| `effect_size_and_ci` | Always | high | Report the effect size with its 95% confidence interval (95% CI), never a p-value alone, and explain direction and clinical or biological meaning. |

### Table 1 Footnote

`format_table1_footnote(tests_used, *, alpha=0.05, two_sided=True, fdr_method=None, lang="zh")` accepts a test name or list of names (duplicates are removed case-insensitively) and returns a complete paragraph for a Table 1 footnote or methods section. It covers how continuous and categorical variables are summarized, one- or two-sided testing, the significance level, multiplicity correction, and the statement that all effect sizes are reported with 95% CI. `fdr_method` accepts common spellings such as `BH`, `FDR`, `Benjamini-Hochberg`, `Holm`, `Holm-Bonferroni`, `Bonferroni`, `BY`, or `Benjamini-Yekutieli`. When omitted, the footnote explicitly states that no multiplicity correction was applied. `lang` accepts `zh` or `en`.

**Example**:

```python
from openscidesk.stat_advisor import format_table1_footnote, recommend_stat_test

plan = recommend_stat_test(
    "continuous",
    2,
    paired=False,
    normal=None,
    equal_variance=None,
    min_group_n=40,
    study_design="cross_sectional",
    multiple_comparisons=3,
)
print(plan["primary_test"])              # Welch's t-test
print([g["code"] for g in plan["guards"]])

footnote = format_table1_footnote(
    ["Welch's t-test", "Chi-square test", "Welch's t-test"],
    alpha=0.05,
    two_sided=True,
    fdr_method="Benjamini-Hochberg",
    lang="zh",
)
print(footnote)
```

**Practical notes**: the advisor offers conservative general medical-statistics defaults. It does not replace a statistician's judgment based on the research question, data distribution, and sample size. Before running an analysis, plot the data, check outliers and assumptions, and state the tests actually used in the methods section.

---

## 4. Journal Figure Preflight Checks and Publication Plotting

**When to use it**: when a figure is ready for submission, or at the start of plotting when you want the target journal's column widths, font sizes, resolution, font, and palette settings.

**Module**: `openscidesk/documents/journal_specs.py`

### Six Journal Presets

| Preset ID | Journal | Single column (mm) | Double column (mm) | Max height (mm) | Min DPI (line art / combo / photo) | Preferred formats | Min font (pt) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `nature` | Nature | 89.0 | 183.0 | 247.0 | 1000 / 600 / 300 | PDF, SVG, EPS | 5 |
| `science` | Science | 55.0 | 175.0 | 240.0 | 1000 / 600 / 300 | PDF, EPS, SVG | 6 |
| `cell` | Cell | 85.0 | 178.0 | 230.0 | 1000 / 600 / 300 | PDF, EPS, SVG | 6 |
| `nejm` | New England Journal of Medicine | 86.0 | 178.0 | 220.0 | 1200 / 600 / 300 | PDF, EPS, TIFF | 6 |
| `lancet` | The Lancet | 90.0 | 190.0 | 240.0 | 1000 / 600 / 300 | PDF, EPS, TIFF | 6 |
| `general_sci` | General scientific journal (default) | 85.0 | 170.0 | 240.0 | 600 / 300 / 300 | PDF, SVG, EPS | 6 |

`list_journal_specs()` returns deep copies of every preset, and `get_journal_spec(journal_id)` returns one preset. An unknown preset ID raises `KeyError`. These figures are curated in the module; check the target journal's current author instructions before submission.

### Colorblind-Safe Palette

`OKABE_ITO_PALETTE` provides the eight Okabe-Ito colorblind-safe colors: `#000000` (black), `#E69F00` (orange), `#56B4E9` (sky blue), `#009E73` (bluish green), `#F0E442` (yellow), `#0072B2` (blue), `#D55E00` (vermillion), and `#CC79A7` (reddish purple). Each preset's `palette` field points to this sequence; use the colors in order for grouped plots.

### Figure Preflight Check

`audit_figure_for_journal(path, journal_id="general_sci", *, layout="single_column", kind="combo")` checks one figure:

- `layout`: `single_column` or `double_column`.
- `kind`: `lineart`, `combo`, or `photo`.
- Supports PNG, PDF, and SVG up to 64 MB per file. An unknown journal ID raises `KeyError`; an invalid `layout` or `kind` raises `ValueError`. Missing, corrupt, or unsupported files do not raise exceptions and are reported in `issues`.
- Returns `status` (`pass`, `warn`, or `fail`), `ok`, `measured`, and `issues`. Each issue carries `code`, `severity`, and Chinese/English messages.

| Format | What is actually checked |
| --- | --- |
| PNG | Reads pixel width and height from `IHDR` and real DPI and physical size from `pHYs`. Missing valid `pHYs` gives a warning. DPI below the preset requirement, physical width above the column width, or height above the maximum gives an error. A missing same-stem `.pdf` or `.svg` vector file in the same directory gives a warning. |
| PDF | Reads `/MediaBox` for physical page size and checks width and height limits; missing `/MediaBox` gives a warning. Detects `/Subtype /Type3` fonts and warns, recommending TrueType (`pdf.fonttype = 42`). |
| SVG | A `<!DOCTYPE` or `<!ENTITY` declaration (XXE risk) is an error, and parsing is refused. Checks whether `width`, `height`, or `viewBox` can establish physical size. Warns when `textLength` is used and when a full-canvas opaque white background rectangle is present. |

### Publication-Ready matplotlib Settings

`generate_matplotlib_rc_snippet(journal_id="general_sci", *, layout="single_column", include_cjk=False)` returns executable matplotlib `rcParams` code containing:

- Embedded fonts: `pdf.fonttype = 42` and `ps.fonttype = 42`, avoiding Type3 fonts in PDF files.
- Editable SVG text: `svg.fonttype = "none"`.
- Font preference: `Arial`, then `Helvetica`, then `DejaVu Sans`. With `include_cjk=True`, CJK families such as Noto Sans CJK SC, Source Han Sans SC, PingFang SC, and Microsoft YaHei are appended, and minus-sign glyph handling is adjusted.
- Font sizes and canvas width derived from the journal preset and single/double-column layout.
- Draft preview `figure.dpi = 300`, final export `savefig.dpi = 600`, `savefig.transparent = True`, `savefig.bbox = "tight"`, and transparent figure and axes backgrounds.

**Example**:

```python
from openscidesk.documents.journal_specs import (
    audit_figure_for_journal,
    generate_matplotlib_rc_snippet,
)

snippet = generate_matplotlib_rc_snippet("nature", layout="double_column")
print(snippet)

report = audit_figure_for_journal(
    "figures/fig1.png",
    "nature",
    layout="double_column",
    kind="lineart",
)
print(report["status"], report["measured"].get("dpi"))
for issue in report["issues"]:
    print(issue["code"], issue["severity"], issue["message_en"])
```

**Practical notes**:

- Prefer vector PDF/SVG/EPS for line art, scatter plots, and forest plots. PNG suits photos, heatmap previews, or journals that explicitly require bitmaps, and its DPI must meet the preset requirement.
- Keep the same-stem `.pdf` or `.svg` beside the `.png` so preflight checks can find the vector sibling.
- A `pass` means the current tool found no size, DPI, font, or SVG structure problems. It does not guarantee acceptance by the journal's submission system; check the author instructions item by item.

---

## 5. EQUATOR Reporting Checklist Self-Checks

**When to use it**: after finishing a first draft or revision, run a quick gap check against common EQUATOR reporting checklists to see whether methods, results, limitations, or funding information are obviously missing.

**Module**: `openscidesk/review/reporting_checklists.py`

### Five Checklists

| Checklist ID | Name | Scope | Core items | Required items |
| --- | --- | --- | --- | --- |
| `strobe` | STROBE Checklist for Observational Studies | Cohort, case-control, and cross-sectional studies | 14 | 13 |
| `consort` | CONSORT Checklist for Randomized Controlled Trials | Two-arm parallel randomized trials | 14 | 13 |
| `prisma` | PRISMA Checklist for Systematic Reviews and Meta-Analyses | Systematic reviews and meta-analyses | 14 | 13 |
| `arrive` | ARRIVE Checklist for Animal Research | Animal experiments | 14 | 14 |
| `tripod_ai` | TRIPOD+AI Checklist for Clinical Prediction Models | Clinical prediction models, including AI models | 14 | 12 |

`list_reporting_checklists()` returns the name, scope, item count, and required count for each checklist. `get_reporting_checklist(checklist_id)` returns the full definition.

### Audit and Markdown Report

`audit_manuscript_checklist(text, checklist_id, *, lang="zh")` matches manuscript text against each checklist item and returns:

- `total_items`, `present_count`, `missing_count`, `required_missing_count`, and `coverage_pct`;
- `items`: per-item status (`present` or `missing`), matched line number and excerpt, item title, and guidance;
- `red_flags`: additional risk reminders.

`render_checklist_markdown(audit_result, *, lang="zh")` renders the audit result as a GitHub-Flavored Markdown report with a summary table and per-item status. `lang` accepts `zh` or `en`.

### Cross-Sectional Causality Reminder

When the text contains both a cross-sectional marker (`cross-sectional`, `cross sectional`, `横断面`, or `横截面`) and causal wording (for example `proves causality`, `proved causality`, `causal driver`, `causes `, `因果驱动`, `证明因果`, or `证明了因果`), `red_flags` includes `cross_sectional_causality` with severity `warning` and the line number of the causal wording. Rewrite the sentence in associational language and add design limitations and residual confounding.

**Example**:

```python
from pathlib import Path
from openscidesk.review.reporting_checklists import (
    audit_manuscript_checklist,
    render_checklist_markdown,
)

text = Path("manuscript.md").read_text(encoding="utf-8")
result = audit_manuscript_checklist(text, "strobe", lang="zh")
print(result["coverage_pct"], result["required_missing_count"])
print(render_checklist_markdown(result, lang="zh"))
```

**Practical notes**: the self-check matches keywords to see whether an item is mentioned; it does not understand meaning and cannot judge whether numbers, statistics, or logic are correct. `present` only means related wording appeared, and `missing` only means no keyword matched. Read the manuscript yourself and verify each item; treat the report as a gap-finding aid, not proof of compliance.

---

## 6. Offline Bibliography and Citation Audit

**When to use it**: before submission or during revision, to check `.bib` or `.ris` files for duplicate entries, missing fields, malformed years or DOIs, and placeholder text, and to cross-check manuscript citations against the library. Everything runs locally; the bibliography is not uploaded.

**Module**: `openscidesk/documents/bib_audit.py`

| Function | Purpose |
| --- | --- |
| `parse_bibtex(text)` | Parse BibTeX text into entries with `format`, `entry_type`, `citekey`, `fields`, and `line`. Supports `@string` macros and skips `@comment` and `@preamble`. |
| `parse_ris(text)` | Parse RIS records into normalized entries, including author lists, start/end pages, and common fields. |
| `extract_manuscript_citations(text)` | Extract LaTeX citations (`\cite`, `\citep`, `\citet`, `\parencite`, `\textcite`, `\autocite`, and starred forms) and Pandoc/Markdown bracket citations (such as `[@key1; @key2]`), deduplicated in first-seen order. Fenced code blocks and inline code are ignored; ordinary email addresses are not treated as citations. |
| `audit_bibliography(entries, *, manuscript_text=None)` | Audit bibliography entries; when manuscript text is supplied, also perform a two-way citation cross-check. |
| `deduplicate_entries(entries)` | Merge duplicate entries by normalized citekey or DOI, keeping the entry with the most populated fields; ties keep the earliest entry. Returns `kept`, `removed`, and `duplicate_groups`. |

### What the Audit Reports

| Result field | Meaning |
| --- | --- |
| `total_entries` | Total entry count |
| `duplicate_keys`, `duplicate_dois`, `duplicate_titles` | Duplicate citekeys, DOIs that normalize to the same value, and duplicate title-plus-year pairs |
| `missing_fields` | Entries missing required fields: all entries need `title`, `author`, and `year`; `article` / `jour` also need `journal`; `inproceedings` / `conf` need `booktitle`; `book` needs `publisher` |
| `malformed_years` | Year is not four digits or falls outside 1800–2100 |
| `malformed_dois` | After stripping `https://doi.org/`, `http://dx.doi.org/`, or `doi:`, the DOI does not match `10.xxxx/...` |
| `placeholder_entries` | Any field contains placeholder text such as `TODO`, `TBD`, `XXXX`, standalone `0000`, or `???` |
| `missing_in_bib` | Citekey cited in the manuscript but absent from the bibliography |
| `uncited_in_manuscript` | Citekey present in the bibliography but never cited in the manuscript |
| `ok` | `true` when every issue list above is empty |

`ok=true` means the format and consistency checks found no problems. It does not mean the references exist, are cited for the right claims, or are placed appropriately. The offline tool does not query external databases; verify key references against the publisher page or full text.

**Example**:

```python
from pathlib import Path
from openscidesk.documents.bib_audit import (
    audit_bibliography,
    deduplicate_entries,
    extract_manuscript_citations,
    parse_bibtex,
    parse_ris,
)

bib_text = Path("refs/library.bib").read_text(encoding="utf-8")
entries = parse_bibtex(bib_text)
# For RIS, use instead:
# entries = parse_ris(Path("refs/library.ris").read_text(encoding="utf-8"))

draft = Path("manuscript.md").read_text(encoding="utf-8")
print(extract_manuscript_citations(draft))

report = audit_bibliography(entries, manuscript_text=draft)
print(report["ok"])
print(report["missing_in_bib"], report["uncited_in_manuscript"])

cleaned = deduplicate_entries(entries)
print(len(cleaned["kept"]), len(cleaned["removed"]))
```

**Practical notes**:

- Fix duplicate entries and missing fields first, then malformed years, DOIs, and placeholders, and finally citations missing from the library and uncited library entries.
- Deduplication keeps one record; it does not merge different fields across records. If two duplicates each lack different fields, complete them before deleting one.
- Citations must use LaTeX citation commands or Markdown/Pandoc bracket syntax. Plain-text author-year mentions are not recognized; use proper citation markup or check them manually.

---

## 7. One-Click Submission Bundle and Word Three-Line Tables

**When to use it**: when preparing a manuscript for submission, archiving, or sharing with collaborators, to collect figures, tables, a methods draft, and a manifest into a folder or ZIP; or when you only need to convert a `.csv` / `.tsv` table into a submission-style Word three-line table.

**Module**: `openscidesk/documents/deliverable_bundle.py`

| Function | Purpose |
| --- | --- |
| `export_deliverable_bundle(workspace_dir, out_dir, *, title="Research Deliverables", files=None, cells=None, table_csv_paths=None, make_zip=True)` | Assemble figures, tables, methods draft, and manifest. `out_dir` must differ from the workspace. Returns `out_dir`, `zip_path`, `manifest_path`, `file_count`, `warnings`, and `methods_detected`. |
| `write_three_line_table_docx(headers, rows, out_docx, *, title=None, footnote=None)` | Write a minimal `.docx` three-line table using only the standard library: top, bottom, and header-bottom rules only, with no left/right borders or interior horizontal rules. |
| `extract_statistical_methods_draft(cells, *, title="Research Deliverables")` | Detect languages, packages, and statistical tests or models from code cells that actually ran, and draft a bilingual methods skeleton. |
| `inspect_png_dpi(path)` | Read a PNG's pixel dimensions and `pHYs` DPI for figure resolution checks during bundling. |

### Output Layout

```text
<bundle>/
├── 01_figures/          # Copies of PDF / SVG / PNG figures
├── 02_tables/           # Copies of XLSX / CSV / TSV / DOCX tables and generated three-line tables
├── 03_methods/
│   └── STATISTICAL_METHODS_DRAFT.md   # Bilingual statistical methods draft
└── MANIFEST.json        # File manifest, SHA-256 hashes, warnings, and detections
```

### Bundling Rules

- **`01_figures/`**: copies `.pdf`, `.svg`, and `.png` figures. For PNG files it reads the real DPI; unknown DPI or DPI below 300 is recorded in `warnings`. A PNG without a same-stem `.pdf` / `.svg` vector file in the same directory also triggers a warning.
- **`02_tables/`**: copies `.xlsx`, `.csv`, `.tsv`, and `.docx` tables. Each `.csv` / `.tsv` listed in `table_csv_paths` also gets a `<name>_three_line.docx` with only top, bottom, and header-bottom rules. At most the first 200 data rows are written; when truncated, the footnote states “First 200 data rows shown; see the source table for the full dataset.” Tables included via `files` or auto-discovery but not listed in `table_csv_paths` are copied only, without a generated three-line table.
- **`03_methods/`**: lists languages, packages, and statistical tests that literally appear in the supplied `cells` (each with `code` or `source`, and optionally `language`) and builds a bilingual methods skeleton. It does not infer numerical results, sample sizes, p-values, effect sizes, or citations. Places needing author input are marked with explicit `[TODO: ...]` placeholders, such as sample size, inclusion criteria, significance threshold, model specification and covariates, multiple-testing correction, software versions, random seeds, and data/code availability.
- **`MANIFEST.json`**: records the title, each file's relative path, byte size, category, and SHA-256, plus all warnings and method detections.
- **ZIP**: when `make_zip=True`, a `<bundle name>.zip` is written beside `out_dir`. The archive uses a fixed timestamp (1980-01-01), sorted entries, and a fixed compression method, so the same input yields a byte-identical ZIP.

**Example**:

```python
from openscidesk.documents.deliverable_bundle import export_deliverable_bundle

result = export_deliverable_bundle(
    workspace_dir="workspace",
    out_dir="deliverables/submission_bundle",
    title="Submission Bundle",
    files=["figures/fig1.pdf", "figures/fig1.png", "tables/table1.xlsx"],
    cells=[
        {
            "language": "python",
            "code": "import pandas as pd\nfrom scipy import stats\nstats.ttest_ind(a, b)",
        }
    ],
    table_csv_paths=["tables/baseline.csv"],
    make_zip=True,
)
print(result["out_dir"], result["zip_path"])
print(result["file_count"], result["warnings"])
```

**Practical notes**:

- `files` and `table_csv_paths` take workspace-relative paths that cannot escape the workspace. Omitting `files` auto-discovers supported files in the workspace while skipping the output directory and the ZIP itself.
- Bundling only organizes existing files; it does not fill in figure legends, statistical results, or references. After export, open `03_methods/STATISTICAL_METHODS_DRAFT.md` and replace each `[TODO: ...]` with real content.
- Before sharing, review `warnings` in `MANIFEST.json` and resolve low-resolution PNGs, missing vector files, truncated tables, and similar issues. Never place anonymization mapping files in the bundle or ZIP.

---

## Frequently Asked Questions

**Do these tools need internet access or a model account?** No. All seven modules run locally, and the core uses only the Python standard library. Local execution consumes no tokens; asking a model to explain the result in a chat turn is billed at normal rates.

**Will the tools upload my data anywhere?** No. Health checks, anonymization, calculations, figure preflight checks, bibliography parsing, and bundling all stay on the local machine. The anonymization mapping file lives outside the workspace in a local directory and is not carried along by workspace sync or sharing bundles.

**The scan found no PII. Can I share the file directly?** Do not rely on one automated scan alone. PII detection is a first screen, and unusual column names or value formats can be missed. Have a person review clinical data against your ethics and institutional requirements before sharing.

**Does passing these checks mean the manuscript is ready for publication?** No. Figure preflight, reporting checklists, bibliography audits, and the statistical advisor are deterministic structural or keyword checks. They do not replace a statistician, peer review, ethics review, or the journal's submission checks.

**Why does my PNG report missing or low DPI?** Screenshots and default PNG exports often omit `pHYs` resolution metadata. When exporting from matplotlib, set `savefig.dpi=600` and `savefig.transparent=True`, and keep a same-stem PDF or SVG vector file alongside it.

**A CSV looks garbled. What should I do?** The tools recognize `UTF-8-SIG`, `UTF-8`, and `GB18030`. If text is still garbled, save the source file as UTF-8 in a spreadsheet program before running the health check or analysis again. Do not analyze columns whose names are unreadable.

**Can I restore the original table after anonymization?** Yes. Use `deanonymize_table` locally with the mapping file and a new output path. The mapping file is the only key for restoration; if it is lost, the original values cannot be recovered. Store it according to your sensitive-data rules.

**Where do I find installation, model setup, and the bundle export UI?** See the [Lab Quickstart](lab-quickstart.md). Data privacy pre-check, deliverable export, and the environment doctor are covered in Sections 5, 7, and 8 of the quickstart.
