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
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Iterable
from xml.sax.saxutils import escape

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_FIGURE_EXTS = frozenset({".pdf", ".svg", ".png"})
_TABLE_EXTS = frozenset({".xlsx", ".csv", ".tsv", ".docx"})
_RECOGNIZED_EXTS = _FIGURE_EXTS | _TABLE_EXTS
_MAX_TABLE_ROWS = 200
_MAX_WORD_COLUMNS = 63
_MAX_BUNDLE_BYTES = 1024 * 1024 * 1024
_PRIVACY_CHECK_ROWS = 2000
_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)
_TOO_MANY_ROWS_NOTE = "First 200 data rows shown; see the source table for the full dataset."
_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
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
    target: Path,
    entries: Iterable[tuple[str, bytes | str | Path]],
    *,
    sort_entries: bool = True,
) -> Path:
    """Write entries to ``target``; a ``Path`` entry is read when its turn comes."""
    items: list[tuple[str, bytes | Path]] = []
    for name, data in entries:
        payload = data.encode("utf-8") if isinstance(data, str) else data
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
                if isinstance(payload, Path):
                    payload = payload.read_bytes()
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
        '<w:pPr><w:spacing w:after="160"/><w:jc w:val="center"/></w:pPr>'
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
            '<w:pPr><w:spacing w:before="40" w:after="40"/>'
            '<w:jc w:val="center"/></w:pPr>'
            if header
            else '<w:pPr><w:spacing w:before="30" w:after="30"/>'
            '<w:jc w:val="left"/></w:pPr>'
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


#: A quoted name that is still a use of the method: ``library("limma")``,
#: ``method = "t.test"``, ``test.use="DESeq2"``.
_NAMING_CALL = re.compile(
    r"(?:\b(?:library|require|requireNamespace|loadNamespace|import_module|__import__)"
    r"\s*\(\s*|\b(?:method|test)[\w.]*\s*=\s*)\Z"
)
_COMMENT_OR_STRING = {
    "Python": re.compile(
        r"""#[^\n]*"""
        r"""|\"\"\"(?:\\.|[^\\])*?(?:\"\"\"|\Z)|\'\'\'(?:\\.|[^\\])*?(?:\'\'\'|\Z)"""
        r"""|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?""",
        re.DOTALL,
    ),
    "R": re.compile(
        r"""#[^\n]*"""
        r"""|\b[rR](["'])(-*)(?:\(.*?\)|\[.*?\]|\{.*?\})\2\1"""
        r"""|"(?:\\.|[^"\\])*"?|'(?:\\.|[^'\\])*'?""",
        re.DOTALL,
    ),
}
_INSTALL_LINE = re.compile(r"(?m)^[ \t]*[!%][ \t]*(?:pip|conda|mamba|uv|apt)\b[^\n]*")


def _executed_code(code: str, language: str | None) -> str:
    """``code`` without comments and prose strings, so neither counts as a method.

    Other languages use these characters differently and stay as they are.
    """
    pattern = _COMMENT_OR_STRING.get(language or "Python")
    if pattern is None:
        return code

    def replace(match: re.Match[str]) -> str:
        if match.group().startswith("#"):
            return ""
        name = match.group()[1:-1]
        if re.fullmatch(r"[\w.]+", name) and (
            name == "fdr_bh"
            or _NAMING_CALL.search(code[max(0, match.start() - 80) : match.start()])
        ):
            return f'"{name}"'
        return '""'

    if language != "R":
        code = _INSTALL_LINE.sub("", code)
    return pattern.sub(replace, code)


def extract_statistical_methods_draft(
    cells: list[dict] | None, *, title: str = "Research Deliverables"
) -> dict:
    """Scan Python/R code cells and draft a methods skeleton from detections.

    Only packages/tests that literally appear in the supplied code are listed;
    comments and prose strings do not count.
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

    scan_text = "\n".join(_executed_code(code, lang) for lang, code in code_blocks)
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


_SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "node_modules",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
    }
)
_RECOGNIZED_ENDINGS = tuple(sorted(_RECOGNIZED_EXTS))


def _is_within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def _discover_files(
    workspace: Path, out_dir: Path, zip_path: Path | None, excluded_dirs: tuple[Path, ...]
) -> list[Path]:
    """Recognized files under ``workspace``, which must already be resolved.

    Directory symlinks are never followed, so an entry that is not itself a
    symlink is already at its resolved path. Only file symlinks need resolving;
    the workspace's other files cost one directory entry each.
    """
    pruned = [str(item) for item in excluded_dirs]
    if out_dir.is_relative_to(workspace):
        pruned.append(str(out_dir))
    zip_text = str(zip_path) if zip_path is not None else None
    found: list[Path] = []
    pending = [str(workspace)]
    while pending:
        root = pending.pop()
        try:
            with os.scandir(root) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError:
            continue
        subdirs: list[str] = []
        for entry in entries:
            path = os.path.join(root, entry.name)
            try:
                if entry.is_symlink():
                    resolved = Path(path).resolve(strict=True)
                    if (
                        resolved.suffix.lower() not in _RECOGNIZED_EXTS
                        or not resolved.is_relative_to(workspace)
                        or not resolved.is_file()
                    ):
                        continue
                elif entry.is_dir(follow_symlinks=False):
                    if entry.name not in _SKIP_DIRS and not any(
                        _is_within(path, item) for item in pruned
                    ):
                        subdirs.append(path)
                    continue
                elif not entry.name.lower().endswith(
                    _RECOGNIZED_ENDINGS
                ) or not entry.is_file(follow_symlinks=False):
                    continue
                else:
                    resolved = Path(path)
                    if resolved.suffix.lower() not in _RECOGNIZED_EXTS:
                        continue
            except (OSError, RuntimeError):
                continue
            text = str(resolved)
            if text == zip_text or any(_is_within(text, item) for item in pruned):
                continue
            found.append(resolved)
        pending.extend(reversed(subdirs))
    return found


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _unique_name(
    name: str, used: set[str], next_counters: dict[str, int] | None = None
) -> str:
    """Reserve ``name``, or its first free numbered variant, in ``used``.

    ``next_counters`` remembers where the last search for the same name ended.
    Names are never released, so the numbers below that are still taken.
    ``used`` holds folded names: on macOS and Windows ``Table.csv`` and
    ``table.csv`` are one file, and the second copy would replace the first.
    """
    if _name_key(name) not in used:
        used.add(_name_key(name))
        return name
    path = Path(name)
    stem = path.stem
    suffix = "".join(path.suffixes) or path.suffix
    if not suffix and path.suffix:
        suffix = path.suffix
    counter = 2 if next_counters is None else next_counters.get(name, 2)
    while True:
        candidate = f"{stem}_{counter}{suffix}"
        if _name_key(candidate) not in used:
            used.add(_name_key(candidate))
            if next_counters is not None:
                next_counters[name] = counter + 1
            return candidate
        counter += 1


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text_file_entry(path: Path, rel_path: str, category: str) -> dict:
    return {
        "rel_path": rel_path,
        "size_bytes": path.stat().st_size,
        "sha256": _sha256_file(path),
        "category": category,
    }


def _vector_stems(directory: Path) -> frozenset[str]:
    """Stems of the ``.pdf`` and ``.svg`` files directly inside ``directory``."""
    stems: set[str] = set()
    try:
        with os.scandir(directory) as scan:
            for entry in scan:
                if not entry.name.lower().endswith((".pdf", ".svg")):
                    continue
                name = Path(entry.name)
                try:
                    if name.suffix.lower() in {".pdf", ".svg"} and entry.is_file():
                        stems.add(name.stem)
                except OSError:
                    continue
    except OSError:
        pass
    return frozenset(stems)


def _has_vector_sibling(
    png_path: Path, stems_by_dir: dict[Path, frozenset[str]] | None = None
) -> bool:
    """Whether a same-named vector file exists; lists each directory once."""
    parent = png_path.parent
    if stems_by_dir is None:
        stems_by_dir = {}
    if parent not in stems_by_dir:
        stems_by_dir[parent] = _vector_stems(parent)
    return png_path.stem in stems_by_dir[parent]


def _table_encodings(path: Path) -> tuple[str, ...]:
    with open(path, "rb") as handle:
        bom = handle.read(2)
    if bom in (b"\xff\xfe", b"\xfe\xff"):
        return ("utf-16",)  # Excel "Unicode Text"
    return ("utf-8-sig", "gb18030")


def _read_delimited_table(path: Path, *, delimiter: str) -> tuple[list[str], list[list[str]], bool]:
    """Read a table strictly; undecodable text raises instead of becoming U+FFFD."""
    encodings = _table_encodings(path)
    for encoding in encodings:
        try:
            return _read_table_as(path, delimiter, encoding)
        except UnicodeDecodeError:
            if encoding == encodings[-1]:
                raise
    raise AssertionError("unreachable")


def _read_table_as(
    path: Path, delimiter: str, encoding: str
) -> tuple[list[str], list[list[str]], bool]:
    with open(path, "r", encoding=encoding, newline="") as handle:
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


def _table_delimiter(path: Path) -> str:
    """The delimiter that splits the first rows into equal, multi-column rows.

    Excel writes ``;`` in locales with a decimal comma. Anything unclear, and
    text :func:`_read_delimited_table` cannot decode, stays with the suffix.
    """
    default = "\t" if path.suffix.lower() == ".tsv" else ","
    best, best_width = default, 1
    for delimiter in (default, *(item for item in ",;\t" if item != default)):
        try:
            header, rows, _more = _read_delimited_table(path, delimiter=delimiter)
        except (OSError, UnicodeDecodeError, csv.Error):
            return default
        widths = {len(row) for row in [header, *rows]}
        if len(widths) == 1 and max(widths) > best_width:
            best, best_width = delimiter, max(widths)
        elif delimiter == default and len(header) > 1:
            return default  # uneven rows, but clearly this delimiter
    return best


def _check_bundle_size(sources: list[Path], workspace: Path) -> None:
    """Refuse an oversized bundle before the previous one is cleared."""
    sizes = sorted(((path.stat().st_size, path) for path in sources), reverse=True)
    total = sum(size for size, _path in sizes)
    if total <= _MAX_BUNDLE_BYTES:
        return
    mib = 1024 * 1024
    largest = ", ".join(
        f"{path.relative_to(workspace).as_posix()} ({size / mib:.0f} MiB)"
        for size, path in sizes[:3]
    )
    raise ValueError(
        f"The selected files total {total / mib:.0f} MiB; a bundle may hold "
        f"{_MAX_BUNDLE_BYTES / mib:.0f} MiB. Deselect the largest: {largest}"
    )


def _privacy_warning(source: Path, rel: str) -> str | None:
    """A warning when a table about to be shared still looks personal."""
    from openscidesk.preview.data_health import scan_file_pii

    try:
        report = scan_file_pii(source, max_rows=_PRIVACY_CHECK_ROWS)
    except Exception:  # noqa: BLE001 — an unreadable table must not stop the export
        return f"Privacy check could not read this table, review it before sharing: {rel}"
    columns = [
        f"{finding['column']} ({', '.join(finding['categories'])})"
        for finding in report["findings"]
        if set(finding["categories"]) != {"date"}
    ]
    if not columns:
        return None
    return (
        "Table may contain personal data, anonymize it before sharing: "
        f"{rel} [{'; '.join(columns)}]"
    )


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
    include_figures: bool = True,
    include_tables: bool = True,
    include_methods: bool = True,
    word_tables: bool = False,
) -> dict:
    """Assemble figures, tables, methods draft, manifest, and deterministic ZIP.

    ``word_tables`` renders every bundled CSV/TSV as a three-line Word table
    when ``table_csv_paths`` does not name particular ones.
    """
    if not (include_figures or include_tables or include_methods):
        raise ValueError("select at least one of figures, tables and methods")
    workspace = _ensure_workspace(workspace_dir)
    try:
        out = Path(out_dir).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError("invalid out_dir") from exc
    if out == workspace:
        raise ValueError("out_dir must be different from workspace_dir")
    # The output folder is emptied first, so a link planted in the workspace
    # must not redirect that to somewhere else.
    lexical = Path(os.path.abspath(Path(out_dir).expanduser()))
    if lexical.is_symlink() or (
        lexical.is_relative_to(workspace) and not out.is_relative_to(workspace)
    ):
        raise ValueError("out_dir must not pass through a symbolic link")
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
        # A link and its target are one file.
        explicit_sources = list(
            dict.fromkeys(_discover_files(workspace, out, zip_path_target, ()))
        )

    kept_exts = (_FIGURE_EXTS if include_figures else frozenset()) | (
        _TABLE_EXTS if include_tables else frozenset()
    )
    explicit_sources = [
        source
        for source in explicit_sources
        if source.suffix.lower() in kept_exts
        or source.suffix.lower() not in _FIGURE_EXTS | _TABLE_EXTS
    ]

    csv_sources: list[Path] = []
    if include_tables and table_csv_paths is None and word_tables:
        csv_sources = [
            source
            for source in explicit_sources
            if source.suffix.lower() in {".csv", ".tsv"}
        ]
    elif include_tables and table_csv_paths is not None:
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

    _check_bundle_size(
        [
            source
            for source in explicit_sources
            if source.suffix.lower() in _RECOGNIZED_EXTS
        ],
        workspace,
    )
    _clean_output_target(out)

    warnings: list[str] = []
    file_entries: list[dict] = []
    used_names: dict[str, set[str]] = {
        "01_figures": set(),
        "02_tables": set(),
        "03_methods": set(),
    }
    next_counters: dict[str, dict[str, int]] = {name: {} for name in used_names}
    vector_stems_by_dir: dict[Path, frozenset[str]] = {}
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

        dest_name = _unique_name(
            source.name, used_names[category_dir], next_counters[category_dir]
        )
        dest = out / category_dir / dest_name
        shutil.copyfile(source, dest)
        bundle_rel = f"{category_dir}/{dest_name}"
        file_entries.append(_text_file_entry(dest, bundle_rel, category))

        if suffix in {".csv", ".tsv", ".xlsx"}:
            privacy = _privacy_warning(source, rel)
            if privacy:
                warnings.append(privacy)

        if category_dir == "01_figures" and suffix == ".png":
            info = inspect_png_dpi(source)
            dpi = info.get("dpi")
            if dpi is None:
                warnings.append(f"PNG DPI unknown (<300 DPI): {rel}")
            elif dpi < 300:
                warnings.append(f"Low PNG DPI (<300 DPI): {rel} ({dpi} DPI)")
            if not _has_vector_sibling(source, vector_stems_by_dir):
                warnings.append(f"PNG has no vector sibling (.pdf/.svg): {rel}")

    # Generate three-line DOCX tables for the requested CSV/TSV files.
    for source in csv_sources:
        rel = source.relative_to(workspace).as_posix()
        try:
            headers, rows, truncated = _read_delimited_table(
                source, delimiter=_table_delimiter(source)
            )
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            warnings.append(f"Could not parse table {rel}: {type(exc).__name__}")
            continue
        if not headers:
            warnings.append(f"Empty table skipped: {rel}")
            continue
        width = max(len(headers), *(len(row) for row in rows), 0)
        if width > _MAX_WORD_COLUMNS:
            warnings.append(
                f"Table has {width} columns, Word allows {_MAX_WORD_COLUMNS}; "
                f"no Word table made: {rel}"
            )
            continue
        if truncated:
            warnings.append(f"Table truncated to first 200 rows: {rel}")
        docx_name = _unique_name(
            f"{source.stem}_three_line.docx",
            used_names["02_tables"],
            next_counters["02_tables"],
        )
        dest_docx = out / "02_tables" / docx_name
        footnote = f"Source: {rel}"
        if truncated:
            footnote = f"{footnote}. {_TOO_MANY_ROWS_NOTE}"
        write_three_line_table_docx(
            headers, rows, dest_docx, title=source.stem, footnote=footnote
        )
        bundle_rel = f"02_tables/{docx_name}"
        file_entries.append(_text_file_entry(dest_docx, bundle_rel, "table"))

    methods_detected: dict = {
        "packages": [],
        "tests": [],
        "languages": [],
        "markdown": "",
    }
    if include_methods:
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
        entries: list[tuple[str, bytes | str | Path]] = [
            ("MANIFEST.json", manifest_bytes),
        ]
        for entry in file_entries:
            entries.append((entry["rel_path"], out / entry["rel_path"]))
        final_zip_path = _write_zip_atomic(zip_path_target, entries, sort_entries=True)

    return {
        "out_dir": str(out),
        "zip_path": str(final_zip_path) if final_zip_path is not None else None,
        "manifest_path": str(manifest_path),
        "file_count": len(file_entries),
        "warnings": warnings,
        "methods_detected": methods_detected,
    }
