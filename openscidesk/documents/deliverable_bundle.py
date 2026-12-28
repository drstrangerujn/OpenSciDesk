"""One-click, deterministic deliverable bundle exporter for OpenSciDesk.

This module is intentionally pure standard library so it can be imported under
``python3 -I -S``.  It inspects figures (PNG DPI and vector siblings), copies
tables, converts CSV/TSV tables into publication-style three-line Word tables,
drafts a statistical-methods skeleton strictly from detected code, and packages
everything into a deterministic ZIP archive with a SHA-256 manifest.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Iterable
from xml.sax.saxutils import escape

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_FIGURE_EXTS = frozenset({".pdf", ".svg", ".png"})
_TABLE_EXTS = frozenset({".xlsx", ".csv", ".tsv", ".docx"})
_RECOGNIZED_EXTS = _FIGURE_EXTS | _TABLE_EXTS
_MAX_TABLE_ROWS = 200
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_TOO_MANY_ROWS_NOTE = "First 200 data rows shown; see the source table for the full dataset."
_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SAFE_PY_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_SAFE_R_PACKAGE = re.compile(r"[A-Za-z][A-Za-z0-9._]{0,63}\Z")
_EXPLICIT_PLACEHOLDER = (
    "[TODO: confirm sample size, inclusion criteria, and significance threshold]"
)


# ---------------------------------------------------------------------------
# PNG DPI inspection (pure stdlib binary parser)
# ---------------------------------------------------------------------------


def inspect_png_dpi(path: Path | str) -> dict:
    """Read a PNG's IHDR dimensions and optional ``pHYs`` DPI.

    Invalid, truncated, or non-PNG files return a conservative result with
    ``None`` values instead of raising.
    """
    result: dict[str, Any] = {
        "width_px": None,
        "height_px": None,
        "dpi_x": None,
        "dpi_y": None,
        "dpi": None,
        "is_print_ready": False,
    }
    try:
        with open(path, "rb") as handle:
            if handle.read(8) != _PNG_SIGNATURE:
                return result
            try:
                file_size = os.fstat(handle.fileno()).st_size
            except OSError:
                return result
            width = None
            height = None
            dpi_x = None
            dpi_y = None
            saw_ihdr = False
            while True:
                header = handle.read(8)
                if len(header) < 8:
                    break
                length, chunk_type = struct.unpack(">I4s", header)
                data_start = handle.tell()
                if data_start + length + 4 > file_size:
                    break
                next_offset = data_start + length + 4
                if chunk_type == b"IHDR":
                    if length != 13:
                        return result
                    data = handle.read(13)
                    if len(data) != 13:
                        return result
                    width, height = struct.unpack(">II", data[:8])
                    saw_ihdr = True
                elif chunk_type == b"pHYs":
                    if length >= 9:
                        data = handle.read(9)
                        if len(data) == 9:
                            ppu_x, ppu_y, unit = struct.unpack(">IIB", data)
                            # unit 1 means pixels per metre; unit 0 is unknown.
                            if unit == 1 and ppu_x > 0 and ppu_y > 0:
                                dpi_x = round(ppu_x * 0.0254, 2)
                                dpi_y = round(ppu_y * 0.0254, 2)
                elif chunk_type == b"IEND":
                    break
                handle.seek(next_offset)
            if not saw_ihdr or width is None or height is None or width <= 0 or height <= 0:
                return result
            result["width_px"] = int(width)
            result["height_px"] = int(height)
            if dpi_x is not None and dpi_y is not None:
                result["dpi_x"] = dpi_x
                result["dpi_y"] = dpi_y
                result["dpi"] = min(dpi_x, dpi_y)
                result["is_print_ready"] = bool(result["dpi"] is not None and result["dpi"] >= 295)
            else:
                result["is_print_ready"] = False
            return result
    except (OSError, ValueError, struct.error):
        return {
            "width_px": None,
            "height_px": None,
            "dpi_x": None,
            "dpi_y": None,
            "dpi": None,
            "is_print_ready": False,
        }


# ---------------------------------------------------------------------------
# Three-line academic DOCX writer (pure stdlib OOXML)
# ---------------------------------------------------------------------------


def _xml_text(value: Any) -> str:
    if value is None:
        text = ""
    else:
        text = str(value)
    text = _XML_ILLEGAL.sub("", text)
    return escape(text)


def _deterministic_zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, _ZIP_EPOCH)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    return info


def _write_zip_atomic(
    target: Path, entries: Iterable[tuple[str, bytes | str]], *, sort_entries: bool = True
) -> Path:
    items: list[tuple[str, bytes]] = []
    for name, data in entries:
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        items.append((str(name), payload))
    if sort_entries:
        items.sort(key=lambda item: item[0])
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, payload in items:
                archive.writestr(_deterministic_zip_info(name), payload)
        os.replace(tmp_path, target)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def _content_types_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        "</Types>"
    )


def _root_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/>'
        "</Relationships>"
    )


def _document_rels_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        "</Relationships>"
    )


def _styles_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:docDefaults>"
        "<w:rPrDefault><w:rPr>"
        '<w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:eastAsia="SimSun" w:cs="Arial"/>'
        '<w:sz w:val="20"/><w:szCs w:val="20"/>'
        "</w:rPr></w:rPrDefault>"
        "<w:pPrDefault><w:pPr>"
        '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/>'
        "</w:pPr></w:pPrDefault>"
        "</w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/><w:qFormat/>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="Title">'
        '<w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
        "<w:qFormat/>"
        '<w:pPr><w:jc w:val="center"/><w:spacing w:after="160"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="24"/><w:szCs w:val="24"/></w:rPr>'
        "</w:style>"
        "</w:styles>"
    )


def _run_xml(text: str, *, bold: bool = False, italic: bool = False, size: int = 20) -> str:
    props = [
        '<w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:eastAsia="SimSun" w:cs="Arial"/>'
    ]
    if bold:
        props.append("<w:b/>")
    if italic:
        props.append("<w:i/>")
    props.append(f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>')
    return (
        f"<w:r><w:rPr>{''.join(props)}</w:rPr>"
        f'<w:t xml:space="preserve">{text}</w:t></w:r>'
    )


def _document_xml(
    headers: list[str],
    rows: list[list[str]],
    title: str | None,
    footnote: str | None,
) -> str:
    parts: list[str] = []
    if title:
        parts.append(
            "<w:p><w:pPr><w:pStyle w:val=\"Title\"/></w:pPr>"
            f"{_run_xml(_xml_text(title), bold=True, size=24)}</w:p>"
        )

    columns = len(headers)
    total_width = 9000
    base_width = total_width // columns
    widths = [base_width] * columns
    widths[-1] = total_width - base_width * (columns - 1)
    grid = "".join(f'<w:gridCol w:w="{width}"/>' for width in widths)

    def cell(
        value: str,
        width: int,
        *,
        header: bool,
        borders: str = "",
    ) -> str:
        tc_props = (
            f'<w:tcW w:w="{width}" w:type="dxa"/>'
            f"{borders}"
            '<w:vAlign w:val="center"/>'
        )
        paragraph_props = (
            '<w:pPr><w:jc w:val="center"/>'
            '<w:spacing w:before="40" w:after="40"/></w:pPr>'
            if header
            else '<w:pPr><w:jc w:val="left"/>'
            '<w:spacing w:before="30" w:after="30"/></w:pPr>'
        )
        run = _run_xml(_xml_text(value), bold=header, size=20)
        return (
            f"<w:tc><w:tcPr>{tc_props}</w:tcPr>"
            f"<w:p>{paragraph_props}{run}</w:p></w:tc>"
        )

    header_border = (
        "<w:tcBorders>"
        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
        "</w:tcBorders>"
    )
    header_cells = "".join(
        cell(value, width, header=True, borders=header_border)
        for value, width in zip(headers, widths)
    )
    row_xml = [f"<w:tr><w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>{header_cells}</w:tr>"]
    for row in rows:
        cells = "".join(cell(value, width, header=False) for value, width in zip(row, widths))
        row_xml.append(f"<w:tr><w:trPr><w:cantSplit/></w:trPr>{cells}</w:tr>")

    table = (
        "<w:tbl>"
        "<w:tblPr>"
        '<w:tblW w:w="0" w:type="auto"/>'
        '<w:jc w:val="center"/>'
        "<w:tblBorders>"
        '<w:top w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        '<w:bottom w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
        "</w:tblBorders>"
        '<w:tblLayout w:type="fixed"/>'
        "</w:tblPr>"
        f"<w:tblGrid>{grid}</w:tblGrid>"
        f"{''.join(row_xml)}"
        "</w:tbl>"
    )
    parts.append(table)

    if footnote:
        parts.append(
            "<w:p><w:pPr><w:spacing w:before=\"120\"/></w:pPr>"
            f"{_run_xml(_xml_text(footnote), italic=True, size=18)}</w:p>"
        )

    sect = (
        "<w:sectPr>"
        '<w:pgSz w:w="11906" w:h="16838"/>'
        "</w:sectPr>"
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<w:body>{''.join(parts)}{sect}</w:body>"
        "</w:document>"
    )


def write_three_line_table_docx(
    headers: list[str],
    rows: list[list[Any]],
    out_docx: Path | str,
    *,
    title: str | None = None,
    footnote: str | None = None,
) -> Path:
    """Write a publication-style three-line table as a minimal valid ``.docx``.

    Only the table top/bottom rules and the header-row bottom rule are drawn;
    there are no left, right, inside-vertical, or inside-horizontal borders.
    """
    if not isinstance(headers, (list, tuple)) or not headers:
        raise ValueError("headers must be a non-empty list")
    header_values = ["" if item is None else str(item) for item in headers]
    if rows is None:
        rows = []
    if not isinstance(rows, (list, tuple)):
        raise ValueError("rows must be a list of rows")
    normalized_rows: list[list[str]] = []
    for row in rows:
        if isinstance(row, (list, tuple)):
            normalized_rows.append(["" if item is None else str(item) for item in row])
        else:
            normalized_rows.append(["" if row is None else str(row)])
    columns = max([len(header_values)] + [len(row) for row in normalized_rows])
    header_values.extend([""] * (columns - len(header_values)))
    normalized_rows = [
        row + [""] * (columns - len(row)) for row in normalized_rows
    ]

    target = Path(out_docx)
    entries = [
        ("[Content_Types].xml", _content_types_xml()),
        ("_rels/.rels", _root_rels_xml()),
        ("word/_rels/document.xml.rels", _document_rels_xml()),
        ("word/styles.xml", _styles_xml()),
        (
            "word/document.xml",
            _document_xml(header_values, normalized_rows, title, footnote),
        ),
    ]
    _write_zip_atomic(target, entries, sort_entries=False)
    return target


# ---------------------------------------------------------------------------
# Deterministic methods-draft extraction (never invents numbers)
# ---------------------------------------------------------------------------

_PACKAGE_SPECS: tuple[tuple[str, str], ...] = (
    (
        "scipy.stats",
        r"(?:\bscipy\.stats\b|\bfrom\s+scipy\s+import\s+[^\n#]*\bstats\b|\bimport\s+scipy\b|\bfrom\s+scipy\b)",
    ),
    ("statsmodels", r"\bstatsmodels\b"),
    ("lifelines", r"\blifelines\b"),
    ("scikit-learn", r"\b(?:scikit-learn|sklearn)\b"),
    ("scanpy", r"\bscanpy\b"),
    ("anndata", r"\banndata\b"),
    ("DESeq2", r"\bDESeq2\b"),
    ("edgeR", r"\bedgeR\b"),
    ("limma", r"\blimma\b"),
    ("Seurat", r"\bSeurat\b"),
    ("lme4", r"\blme4\b"),
    (
        "survival",
        r"(?:\blibrary\s*\(\s*survival\s*\)|\brequire\s*\(\s*survival\s*\)|"
        r"\bsurvival::|\bcoxph\s*\(|\bSurv\s*\()",
    ),
)

_TEST_SPECS: tuple[tuple[str, str], ...] = (
    ("mannwhitneyu", r"\bmannwhitneyu\b"),
    ("wilcox.test", r"\bwilcox\.test\b"),
    ("ttest_ind", r"\bttest_ind(?:_from_stats)?\b"),
    ("t.test", r"\bt\.test\b"),
    ("kruskal.test", r"\bkruskal\.test\b"),
    ("kruskal", r"\bkruskal(?!\.)\b"),
    ("chi2_contingency", r"\bchi2_contingency\b"),
    ("fisher_exact", r"\bfisher_exact\b"),
    ("f_oneway", r"\bf_oneway\b"),
    ("anova", r"\banova(?:_lm)?\b"),
    ("spearmanr", r"\bspearmanr\b"),
    ("pearsonr", r"\bpearsonr\b"),
    ("fdr_bh", r"\bfdr_bh\b"),
    ("multipletests", r"\bmultipletests\b"),
    ("p.adjust", r"\bp\.adjust\b"),
    ("glm", r"\bglm\b"),
    ("Logit", r"\bLogit\b"),
    ("coxph", r"\bcoxph\b"),
    ("kaplan_meier", r"\bkaplan_meier\b"),
    ("KaplanMeierFitter", r"\bKaplanMeierFitter\b"),
)

_PACKAGE_LABELS = {
    "scipy.stats": "SciPy statistical functions (`scipy.stats`)",
    "statsmodels": "Statsmodels (`statsmodels`)",
    "lifelines": "lifelines (`lifelines`)",
    "scikit-learn": "scikit-learn (`sklearn`)",
    "scanpy": "Scanpy (`scanpy`)",
    "anndata": "AnnData (`anndata`)",
    "DESeq2": "DESeq2 (`DESeq2`)",
    "edgeR": "edgeR (`edgeR`)",
    "limma": "limma (`limma`)",
    "Seurat": "Seurat (`Seurat`)",
    "lme4": "lme4 (`lme4`)",
    "survival": "R survival (`survival`)",
}

_TEST_LABELS = {
    "mannwhitneyu": "Mann-Whitney U test (`mannwhitneyu`)",
    "wilcox.test": "Wilcoxon rank-sum / signed-rank test (`wilcox.test`)",
    "ttest_ind": "Independent-samples t-test (`ttest_ind`)",
    "t.test": "t-test (`t.test`)",
    "kruskal.test": "Kruskal-Wallis test (`kruskal.test`)",
    "kruskal": "Kruskal-Wallis test (`kruskal`)",
    "chi2_contingency": "Chi-square contingency test (`chi2_contingency`)",
    "fisher_exact": "Fisher's exact test (`fisher_exact`)",
    "f_oneway": "One-way ANOVA (`f_oneway`)",
    "anova": "ANOVA (`anova`)",
    "spearmanr": "Spearman correlation (`spearmanr`)",
    "pearsonr": "Pearson correlation (`pearsonr`)",
    "fdr_bh": "Benjamini-Hochberg FDR correction (`fdr_bh`)",
    "multipletests": "Multiple-testing correction (`multipletests`)",
    "p.adjust": "P-value adjustment (`p.adjust`)",
    "glm": "Generalized linear model (`glm`)",
    "Logit": "Logistic regression (`Logit`)",
    "coxph": "Cox proportional hazards model (`coxph`)",
    "kaplan_meier": "Kaplan-Meier estimator (`kaplan_meier`)",
    "KaplanMeierFitter": "Kaplan-Meier fitter (`KaplanMeierFitter`)",
}


def _detect_language(code: str, declared: Any) -> str | None:
    if isinstance(declared, str) and declared.strip():
        token = declared.strip().lower()
        if token in {"python", "py", "python3", "ipy", "ipython", "jupyter"}:
            return "Python"
        if token in {"r", "rscript", "ir"}:
            return "R"
        if token in {"julia", "jl"}:
            return "Julia"
        if token in {"matlab", "octave"}:
            return "MATLAB"
        return declared.strip().title()
    if re.search(r"(?:\blibrary\s*\(|\brequire\s*\(|\<-|\bwilcox\.test\b|\bt\.test\b|\bcoxph\s*\(|\bp\.adjust\b)", code):
        return "R"
    if re.search(
        r"(?:\bimport\s+[A-Za-z_]|\bfrom\s+[A-Za-z_][\w.]*\s+import\b|\bdef\s+\w+\s*\(|\bprint\s*\()",
        code,
    ):
        return "Python"
    if re.search(r"\b(?:scipy|statsmodels|lifelines|sklearn|scanpy|anndata)\b", code):
        return "Python"
    if re.search(r"\b(?:DESeq2|edgeR|limma|Seurat|lme4)\b", code):
        return "R"
    return None


def extract_statistical_methods_draft(
    cells: list[dict] | None, *, title: str = "Research Deliverables"
) -> dict:
    """Scan Python/R code cells and draft a methods skeleton from detections.

    Only packages/tests that literally appear in the supplied code are listed.
    No sample sizes, p-values, effect sizes, or citations are fabricated.
    """
    packages: list[str] = []
    tests: list[str] = []
    languages: list[str] = []
    code_blocks: list[tuple[str | None, str]] = []

    for cell in cells or []:
        if not isinstance(cell, dict):
            continue
        raw_code = cell.get("code")
        if raw_code is None:
            raw_code = cell.get("source")
        if not isinstance(raw_code, str) or not raw_code.strip():
            continue
        language = _detect_language(raw_code, cell.get("language"))
        if language and language not in languages:
            languages.append(language)
        code_blocks.append((language, raw_code))

    scan_text = "\n".join(code for _, code in code_blocks)
    for canonical, pattern in _PACKAGE_SPECS:
        if re.search(pattern, scan_text):
            if canonical not in packages:
                packages.append(canonical)
    for canonical, pattern in _TEST_SPECS:
        if re.search(pattern, scan_text):
            if canonical not in tests:
                tests.append(canonical)

    languages_sorted = sorted(languages)
    lines: list[str] = [
        f"# {title} — Statistical Methods Draft / 统计方法草稿",
        "",
        "Generated deterministically from detected code cells. Only detected software and tests are listed; no numerical results, sample sizes, or citations are inferred.",
        "本文件仅列出从代码单元中检测到的软件包与统计方法，不推断任何数值结果、样本量或文献引用。",
        "",
        "## Detected Languages / 检测到的语言",
    ]
    if languages_sorted:
        lines.extend(f"- {language}" for language in languages_sorted)
    else:
        lines.append("- None detected / 未检测到")

    lines.extend(["", "## Detected Packages / 检测到的软件包"])
    if packages:
        lines.extend(f"- {_PACKAGE_LABELS.get(name, name)}" for name in packages)
    else:
        lines.append("- None detected / 未检测到")

    lines.extend(["", "## Detected Statistical Tests and Models / 检测到的统计检验与模型"])
    if tests:
        lines.extend(f"- {_TEST_LABELS.get(name, name)}" for name in tests)
    else:
        lines.append("- None detected / 未检测到")

    lines.extend(
        [
            "",
            "## Methods Skeleton / 方法学框架",
            "",
            "### Study Design and Participants / 研究设计与研究对象",
            _EXPLICIT_PLACEHOLDER,
            "",
            "### Statistical Software / 统计软件",
        ]
    )
    if packages:
        package_names = ", ".join(f"`{name}`" for name in packages)
        lines.append(
            f"Analyses were conducted with the detected software packages: {package_names}. / "
            f"使用检测到的软件包开展分析：{package_names}。"
        )
    else:
        lines.append(
            "No statistical software package was detected in the supplied code cells. / "
            "未在提供的代码单元中检测到统计软件包。"
        )
    lines.extend(["", "### Statistical Analysis / 统计分析"])
    if tests:
        test_names = ", ".join(f"`{name}`" for name in tests)
        lines.append(
            f"The detected analysis code applies the following methods: {test_names}. / "
            f"检测到的分析代码使用了以下方法：{test_names}。"
        )
    else:
        lines.append(
            "No statistical test or model was detected in the supplied code cells. / "
            "未在提供的代码单元中检测到统计检验或模型。"
        )
    lines.extend(
        [
            _EXPLICIT_PLACEHOLDER,
            "[TODO: confirm model specification, covariates, and multiple-testing correction]",
            "",
            "### Reproducibility and Reporting / 可重复性与报告",
            "[TODO: record software versions, random seeds, and data/code availability]",
            "",
        ]
    )
    markdown = "\n".join(lines)
    return {
        "packages": packages,
        "tests": tests,
        "languages": languages_sorted,
        "markdown": markdown,
    }


# ---------------------------------------------------------------------------
# Bundle export
# ---------------------------------------------------------------------------


def _ensure_workspace(workspace_dir: Path | str) -> Path:
    try:
        workspace = Path(workspace_dir).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise FileNotFoundError("workspace_dir does not exist") from exc
    if not workspace.is_dir():
        raise ValueError("workspace_dir must be a directory")
    return workspace


def _resolve_workspace_file(workspace: Path, raw: Any) -> Path:
    try:
        raw_text = os.fspath(raw)
    except TypeError as exc:
        raise ValueError("file paths must be strings") from exc
    if isinstance(raw_text, bytes):
        try:
            raw_text = raw_text.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("file path must be valid UTF-8") from exc
    if not isinstance(raw_text, str) or not raw_text or "\0" in raw_text:
        raise ValueError("a non-empty workspace file path is required")
    normalized_parts = raw_text.replace("\\", "/").split("/")
    if ".." in normalized_parts:
        raise ValueError("path traversal is not allowed")
    candidate = Path(raw_text)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError("could not resolve workspace file path") from exc
    try:
        inside = resolved.is_relative_to(workspace)
    except (AttributeError, ValueError):
        inside = False
    if not inside or resolved == workspace:
        raise ValueError("file path escapes the workspace")
    if not resolved.exists():
        raise FileNotFoundError("file not found in workspace")
    if not resolved.is_file():
        raise ValueError("workspace path is not a regular file")
    return resolved


def _discover_files(
    workspace: Path, out_dir: Path, zip_path: Path | None, excluded_dirs: tuple[Path, ...]
) -> list[Path]:
    out_inside = out_dir.is_relative_to(workspace)
    zip_inside = zip_path is not None and zip_path.is_relative_to(workspace)
    found: list[Path] = []
    skip_dirs = {
        ".git",
        "__pycache__",
        ".venv",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
    for root, dirs, files in os.walk(workspace):
        root_path = Path(root)
        kept_dirs = []
        for name in sorted(dirs):
            if name in skip_dirs:
                continue
            candidate_dir = (root_path / name).resolve(strict=False)
            if out_inside and (candidate_dir == out_dir or candidate_dir.is_relative_to(out_dir)):
                continue
            if any(candidate_dir == item or candidate_dir.is_relative_to(item) for item in excluded_dirs):
                continue
            kept_dirs.append(name)
        dirs[:] = kept_dirs
        for name in sorted(files):
            candidate = root_path / name
            try:
                resolved = candidate.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if not resolved.is_file() or not resolved.is_relative_to(workspace):
                continue
            if resolved.suffix.lower() not in _RECOGNIZED_EXTS:
                continue
            if out_inside and (resolved == out_dir or resolved.is_relative_to(out_dir)):
                continue
            if zip_inside and resolved == zip_path:
                continue
            if any(resolved == item or resolved.is_relative_to(item) for item in excluded_dirs):
                continue
            found.append(resolved)
    return found


def _unique_name(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    path = Path(name)
    stem = path.stem
    suffix = "".join(path.suffixes) or path.suffix
    if not suffix and path.suffix:
        suffix = path.suffix
    counter = 2
    while True:
        candidate = f"{stem}_{counter}{suffix}"
        if candidate not in used:
            used.add(candidate)
            return candidate
        counter += 1


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text_file_entry(path: Path, rel_path: str, category: str) -> dict:
    data = path.read_bytes()
    return {
        "rel_path": rel_path,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "category": category,
    }


def _has_vector_sibling(png_path: Path) -> bool:
    parent = png_path.parent
    try:
        for sibling in parent.iterdir():
            try:
                if (
                    sibling.is_file()
                    and sibling.stem == png_path.stem
                    and sibling.suffix.lower() in {".pdf", ".svg"}
                ):
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def _read_delimited_table(path: Path, *, delimiter: str) -> tuple[list[str], list[list[str]], bool]:
    with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        reader = csv.reader(handle, delimiter=delimiter)
        header = next(reader, None)
        if header is None:
            return [], [], False
        rows: list[list[str]] = []
        truncated = False
        for row in reader:
            if not row:
                continue
            if len(rows) >= _MAX_TABLE_ROWS:
                truncated = True
                break
            rows.append(row)
        return header, rows, truncated


def _clean_output_target(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("01_figures", "02_tables", "03_methods"):
        target = out_dir / name
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)
    manifest = out_dir / "MANIFEST.json"
    if manifest.is_file() or manifest.is_symlink():
        manifest.unlink()


def export_deliverable_bundle(
    workspace_dir: Path | str,
    out_dir: Path | str,
    *,
    title: str = "Research Deliverables",
    files: list[str] | None = None,
    cells: list[dict] | None = None,
    table_csv_paths: list[str] | None = None,
    make_zip: bool = True,
) -> dict:
    """Assemble figures, tables, methods draft, manifest, and deterministic ZIP."""
    workspace = _ensure_workspace(workspace_dir)
    try:
        out = Path(out_dir).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError("invalid out_dir") from exc
    if out == workspace:
        raise ValueError("out_dir must be different from workspace_dir")
    zip_path_target = out.parent / f"{out.name}.zip"
    out_inside = out.is_relative_to(workspace)

    explicit_sources: list[Path] = []
    if files is not None:
        if not isinstance(files, (list, tuple)):
            raise ValueError("files must be a list of workspace file paths")
        seen: set[Path] = set()
        for raw in files:
            resolved = _resolve_workspace_file(workspace, raw)
            if resolved not in seen:
                seen.add(resolved)
                explicit_sources.append(resolved)
        explicit_sources.sort(key=lambda p: p.relative_to(workspace).as_posix())
    else:
        explicit_sources = _discover_files(workspace, out, zip_path_target, ())

    csv_sources: list[Path] = []
    if table_csv_paths is not None:
        if not isinstance(table_csv_paths, (list, tuple)):
            raise ValueError("table_csv_paths must be a list of workspace file paths")
        seen_csv: set[Path] = set()
        for raw in table_csv_paths:
            resolved = _resolve_workspace_file(workspace, raw)
            if resolved.suffix.lower() not in {".csv", ".tsv"}:
                raise ValueError("table_csv_paths entries must be .csv or .tsv files")
            if resolved not in seen_csv:
                seen_csv.add(resolved)
                csv_sources.append(resolved)
        csv_sources.sort(key=lambda p: p.relative_to(workspace).as_posix())

    # Include requested CSV/TSV tables even if they were not in `files`.
    source_set = set(explicit_sources)
    for csv_source in csv_sources:
        if csv_source not in source_set:
            source_set.add(csv_source)
            explicit_sources.append(csv_source)
    explicit_sources.sort(key=lambda p: p.relative_to(workspace).as_posix())

    # Validate sources before creating/cleaning output.
    for source in explicit_sources:
        if out_inside and (source == out or source.is_relative_to(out)):
            raise ValueError("workspace input path must not be inside out_dir")

    _clean_output_target(out)

    warnings: list[str] = []
    file_entries: list[dict] = []
    used_names: dict[str, set[str]] = {
        "01_figures": set(),
        "02_tables": set(),
        "03_methods": set(),
    }
    for source in explicit_sources:
        rel = source.relative_to(workspace).as_posix()
        suffix = source.suffix.lower()
        if suffix in _FIGURE_EXTS:
            category_dir = "01_figures"
            category = "figure"
        elif suffix in _TABLE_EXTS:
            category_dir = "02_tables"
            category = "table"
        else:
            warnings.append(f"Unsupported file type skipped: {rel}")
            continue

        dest_name = _unique_name(source.name, used_names[category_dir])
        dest = out / category_dir / dest_name
        shutil.copyfile(source, dest)
        bundle_rel = f"{category_dir}/{dest_name}"
        file_entries.append(_text_file_entry(dest, bundle_rel, category))

        if category_dir == "01_figures" and suffix == ".png":
            info = inspect_png_dpi(source)
            dpi = info.get("dpi")
            if dpi is None:
                warnings.append(f"PNG DPI unknown (<300 DPI): {rel}")
            elif dpi < 300:
                warnings.append(f"Low PNG DPI (<300 DPI): {rel} ({dpi} DPI)")
            if not _has_vector_sibling(source):
                warnings.append(f"PNG has no vector sibling (.pdf/.svg): {rel}")

    # Generate three-line DOCX tables for the requested CSV/TSV files.
    for source in csv_sources:
        rel = source.relative_to(workspace).as_posix()
        suffix = source.suffix.lower()
        delimiter = "\t" if suffix == ".tsv" else ","
        try:
            headers, rows, truncated = _read_delimited_table(source, delimiter=delimiter)
        except (OSError, csv.Error) as exc:
            warnings.append(f"Could not parse table {rel}: {type(exc).__name__}")
            continue
        if not headers:
            warnings.append(f"Empty table skipped: {rel}")
            continue
        if truncated:
            warnings.append(f"Table truncated to first 200 rows: {rel}")
        docx_name = _unique_name(f"{source.stem}_three_line.docx", used_names["02_tables"])
        dest_docx = out / "02_tables" / docx_name
        footnote = f"Source: {rel}"
        if truncated:
            footnote = f"{footnote}. {_TOO_MANY_ROWS_NOTE}"
        write_three_line_table_docx(
            headers, rows, dest_docx, title=source.stem, footnote=footnote
        )
        bundle_rel = f"02_tables/{docx_name}"
        file_entries.append(_text_file_entry(dest_docx, bundle_rel, "table"))

    methods_detected = extract_statistical_methods_draft(cells, title=title)
    methods_path = out / "03_methods" / "STATISTICAL_METHODS_DRAFT.md"
    methods_payload = methods_detected["markdown"].encode("utf-8")
    methods_path.write_bytes(methods_payload)
    file_entries.append(
        {
            "rel_path": "03_methods/STATISTICAL_METHODS_DRAFT.md",
            "size_bytes": len(methods_payload),
            "sha256": hashlib.sha256(methods_payload).hexdigest(),
            "category": "methods",
        }
    )

    file_entries.sort(key=lambda entry: entry["rel_path"])
    warnings = sorted(set(warnings))
    manifest = {
        "title": title,
        "files": file_entries,
        "warnings": warnings,
        "methods_detected": methods_detected,
    }
    manifest_bytes = (
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    manifest_path = out / "MANIFEST.json"
    manifest_path.write_bytes(manifest_bytes)

    final_zip_path: Path | None = None
    if make_zip:
        entries: list[tuple[str, bytes]] = [
            ("MANIFEST.json", manifest_bytes),
        ]
        for entry in file_entries:
            rel_path = entry["rel_path"]
            data = (out / rel_path).read_bytes()
            entries.append((rel_path, data))
        final_zip_path = _write_zip_atomic(zip_path_target, entries, sort_entries=True)

    return {
        "out_dir": str(out),
        "zip_path": str(final_zip_path) if final_zip_path is not None else None,
        "manifest_path": str(manifest_path),
        "file_count": len(file_entries),
        "warnings": warnings,
        "methods_detected": methods_detected,
    }
