"""Curated journal figure specifications and a pure-stdlib preflight auditor.

This module intentionally depends only on the Python standard library so it can
be imported from sandboxed kernels and release smoke tests run with ``-I -S``.
It provides publication presets for common journals, a lightweight figure
auditor for PNG/PDF/SVG deliverables, and a safe matplotlib rcParams snippet
generator.
"""

from __future__ import annotations

import copy
import math
import re
import struct
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any

__all__ = [
    "OKABE_ITO_PALETTE",
    "JOURNAL_SPECS",
    "list_journal_specs",
    "get_journal_spec",
    "audit_figure_for_journal",
    "generate_matplotlib_rc_snippet",
]

# Okabe-Ito colorblind-safe qualitative palette.
OKABE_ITO_PALETTE: tuple[str, ...] = (
    "#000000",  # black
    "#E69F00",  # orange
    "#56B4E9",  # sky blue
    "#009E73",  # bluish green
    "#F0E442",  # yellow
    "#0072B2",  # blue
    "#D55E00",  # vermillion
    "#CC79A7",  # reddish purple
)

_BASE_FONT_FAMILIES: tuple[str, ...] = ("Arial", "Helvetica", "DejaVu Sans")
_CJK_FONT_FAMILIES: tuple[str, ...] = (
    "Noto Sans CJK SC",
    "Source Han Sans SC",
    "PingFang SC",
    "Microsoft YaHei",
)


def _font_policy(min_font_pt: int) -> dict[str, Any]:
    return {
        "sans_serif_families": list(_BASE_FONT_FAMILIES),
        "min_font_pt": min_font_pt,
        "embed_truetype": True,
    }


def _column_spec(
    *,
    name_zh: str,
    name_en: str,
    single_col_mm: float,
    double_col_mm: float,
    max_height_mm: float,
    min_dpi: dict[str, int],
    preferred_formats: tuple[str, ...],
    min_font_pt: int,
) -> dict[str, Any]:
    return {
        "name_zh": name_zh,
        "name_en": name_en,
        "single_col_mm": single_col_mm,
        "double_col_mm": double_col_mm,
        "single_col_in": single_col_mm / 25.4,
        "double_col_in": double_col_mm / 25.4,
        "max_height_mm": max_height_mm,
        "min_dpi": dict(min_dpi),
        "preferred_formats": tuple(preferred_formats),
        "font_policy": _font_policy(min_font_pt),
        "palette": OKABE_ITO_PALETTE,
    }


JOURNAL_SPECS: dict[str, dict[str, Any]] = {
    "nature": _column_spec(
        name_zh="自然（Nature）",
        name_en="Nature",
        single_col_mm=89.0,
        double_col_mm=183.0,
        max_height_mm=247.0,
        min_dpi={"lineart": 1000, "combo": 600, "photo": 300},
        preferred_formats=("pdf", "svg", "eps"),
        min_font_pt=5,
    ),
    "science": _column_spec(
        name_zh="科学（Science）",
        name_en="Science",
        single_col_mm=55.0,
        double_col_mm=175.0,
        max_height_mm=240.0,
        min_dpi={"lineart": 1000, "combo": 600, "photo": 300},
        preferred_formats=("pdf", "eps", "svg"),
        min_font_pt=6,
    ),
    "cell": _column_spec(
        name_zh="细胞（Cell）",
        name_en="Cell",
        single_col_mm=85.0,
        double_col_mm=178.0,
        max_height_mm=230.0,
        min_dpi={"lineart": 1000, "combo": 600, "photo": 300},
        preferred_formats=("pdf", "eps", "svg"),
        min_font_pt=6,
    ),
    "nejm": _column_spec(
        name_zh="新英格兰医学杂志（NEJM）",
        name_en="New England Journal of Medicine",
        single_col_mm=86.0,
        double_col_mm=178.0,
        max_height_mm=220.0,
        min_dpi={"lineart": 1200, "combo": 600, "photo": 300},
        preferred_formats=("pdf", "eps", "tiff"),
        min_font_pt=6,
    ),
    "lancet": _column_spec(
        name_zh="柳叶刀（The Lancet）",
        name_en="The Lancet",
        single_col_mm=90.0,
        double_col_mm=190.0,
        max_height_mm=240.0,
        min_dpi={"lineart": 1000, "combo": 600, "photo": 300},
        preferred_formats=("pdf", "eps", "tiff"),
        min_font_pt=6,
    ),
    "general_sci": _column_spec(
        name_zh="通用科学期刊",
        name_en="General Scientific Journal",
        single_col_mm=85.0,
        double_col_mm=170.0,
        max_height_mm=240.0,
        min_dpi={"lineart": 600, "combo": 300, "photo": 300},
        preferred_formats=("pdf", "svg", "eps"),
        min_font_pt=6,
    ),
}

_LAYOUTS: dict[str, str] = {
    "single_column": "single_col_mm",
    "double_column": "double_col_mm",
}
_KINDS: frozenset[str] = frozenset({"lineart", "combo", "photo"})
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MAX_INPUT_BYTES = 64 * 1024 * 1024
_PT_TO_MM = 25.4 / 72.0
_PX_TO_MM = 25.4 / 96.0
_WIDTH_TOLERANCE_MM = 0.5
_DPI_TOLERANCE = 1.0


def list_journal_specs() -> list[dict[str, Any]]:
    """Return deep copies of every curated journal preset."""

    return [copy.deepcopy(JOURNAL_SPECS[key]) for key in JOURNAL_SPECS]


def get_journal_spec(journal_id: str) -> dict[str, Any]:
    """Return a deep copy of one preset, raising ``KeyError`` if unknown."""

    if journal_id not in JOURNAL_SPECS:
        raise KeyError(journal_id)
    return copy.deepcopy(JOURNAL_SPECS[journal_id])


def _issue(code: str, severity: str, message_zh: str, message_en: str) -> dict[str, str]:
    return {
        "code": code,
        "severity": severity,
        "message_zh": message_zh,
        "message_en": message_en,
    }


def _build_result(
    *,
    journal_id: str,
    fmt: str,
    measured: dict[str, Any],
    issues: list[dict[str, str]],
) -> dict[str, Any]:
    if any(issue["severity"] == "error" for issue in issues):
        status = "fail"
    elif any(issue["severity"] == "warning" for issue in issues):
        status = "warn"
    else:
        status = "pass"
    return {
        "ok": status == "pass",
        "status": status,
        "journal_id": journal_id,
        "format": fmt,
        "measured": measured,
        "issues": issues,
    }


def _parse_png_bytes(data: bytes) -> dict[str, Any]:
    if not data.startswith(_PNG_MAGIC):
        raise ValueError("invalid PNG signature")
    offset = 8
    seen_ihdr = False
    width: int | None = None
    height: int | None = None
    dpi_x: float | None = None
    dpi_y: float | None = None
    while offset + 8 <= len(data):
        length = int.from_bytes(data[offset : offset + 4], "big")
        chunk_type = data[offset + 4 : offset + 8]
        payload_start = offset + 8
        payload_end = payload_start + length
        if payload_end + 4 > len(data):
            raise ValueError("truncated PNG chunk")
        payload = data[payload_start:payload_end]
        offset = payload_end + 4
        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError("invalid IHDR length")
            width, height = struct.unpack(">II", payload[:8])
            if width == 0 or height == 0:
                raise ValueError("invalid PNG dimensions")
            seen_ihdr = True
        elif chunk_type == b"pHYs":
            if length == 9:
                ppu_x, ppu_y, unit = struct.unpack(">IIB", payload)
                if unit == 1 and ppu_x > 0 and ppu_y > 0:
                    dpi_x = ppu_x * 0.0254
                    dpi_y = ppu_y * 0.0254
        elif chunk_type == b"IEND":
            break
    else:
        raise ValueError("missing IEND (file is truncated)")
    if not seen_ihdr or width is None or height is None:
        raise ValueError("missing IHDR")
    return {
        "width_px": width,
        "height_px": height,
        "dpi_x": dpi_x,
        "dpi_y": dpi_y,
    }


def _audit_png(
    path: Path,
    data: bytes,
    spec: dict[str, Any],
    column_mm: float,
    kind: str,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    issues: list[dict[str, str]] = []
    try:
        parsed = _parse_png_bytes(data)
    except (ValueError, struct.error) as exc:
        issues.append(
            _issue(
                "invalid_png",
                "error",
                f"PNG 文件已损坏或结构无效：{exc}",
                f"PNG file is corrupt or structurally invalid: {exc}",
            )
        )
        return {}, issues

    width_px = parsed["width_px"]
    height_px = parsed["height_px"]
    dpi_x = parsed["dpi_x"]
    dpi_y = parsed["dpi_y"]
    required_dpi = int(spec["min_dpi"][kind])
    max_height_mm = float(spec["max_height_mm"])

    measured: dict[str, Any] = {
        "width_px": width_px,
        "height_px": height_px,
        "dpi_x": round(dpi_x, 2) if dpi_x is not None else None,
        "dpi_y": round(dpi_y, 2) if dpi_y is not None else None,
        "dpi": None,
        "width_mm": None,
        "height_mm": None,
        "required_dpi": required_dpi,
        "column_width_mm": column_mm,
        "max_height_mm": max_height_mm,
    }

    if dpi_x is None or dpi_y is None:
        issues.append(
            _issue(
                "missing_phys",
                "warning",
                "PNG 缺少有效的 pHYs DPI 元数据，无法核验分辨率与物理尺寸。",
                "PNG has no valid pHYs DPI metadata; cannot verify resolution or physical size.",
            )
        )
    else:
        effective_dpi = min(dpi_x, dpi_y)
        width_mm = width_px / dpi_x * 25.4
        height_mm = height_px / dpi_y * 25.4
        measured["dpi"] = round(effective_dpi, 2)
        measured["width_mm"] = round(width_mm, 2)
        measured["height_mm"] = round(height_mm, 2)
        if effective_dpi + _DPI_TOLERANCE < required_dpi:
            issues.append(
                _issue(
                    "dpi_too_low",
                    "error",
                    f"图像分辨率 {effective_dpi:.1f} DPI 低于要求的 {required_dpi} DPI。",
                    f"Image resolution {effective_dpi:.1f} DPI is below the required {required_dpi} DPI.",
                )
            )
        if width_mm > column_mm + _WIDTH_TOLERANCE_MM:
            issues.append(
                _issue(
                    "width_exceeds_column",
                    "error",
                    f"图像物理宽度 {width_mm:.1f} mm 超过栏宽 {column_mm:.1f} mm。",
                    f"Image physical width {width_mm:.1f} mm exceeds the {column_mm:.1f} mm column width.",
                )
            )
        if height_mm > max_height_mm + _WIDTH_TOLERANCE_MM:
            issues.append(
                _issue(
                    "height_exceeds_max",
                    "error",
                    f"图像物理高度 {height_mm:.1f} mm 超过最大高度 {max_height_mm:.1f} mm。",
                    f"Image physical height {height_mm:.1f} mm exceeds the {max_height_mm:.1f} mm maximum height.",
                )
            )

    vector_siblings: list[str] = []
    for ext in (".pdf", ".svg"):
        for candidate in (path.with_suffix(ext), path.with_suffix(ext.upper())):
            if candidate.is_file():
                vector_siblings.append(candidate.name)
                break
    measured["vector_sibling"] = vector_siblings[0] if vector_siblings else None
    if not vector_siblings:
        issues.append(
            _issue(
                "no_vector_sibling",
                "warning",
                "未找到同名 PDF/SVG 矢量源文件，建议同时交付矢量版本。",
                "No same-stem PDF/SVG vector source found alongside; deliver a vector version too.",
            )
        )
    return measured, issues


_MEDIABOX_RE = re.compile(
    rb"/MediaBox\s*\[\s*"
    rb"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s+"
    rb"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s+"
    rb"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s+"
    rb"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*\]"
)
_TYPE3_RE = re.compile(rb"/Subtype\s*/Type3\b")
_OBJSTM_RE = re.compile(rb"/Type\s*/ObjStm\b")
_MAX_OBJSTM_BYTES = 32 * 1024 * 1024


def _pdf_object_text(data: bytes) -> bytes:
    """Return ``data`` plus its Flate object streams, which hide fonts and pages."""

    chunks = [data]
    budget = _MAX_OBJSTM_BYTES
    for match in _OBJSTM_RE.finditer(data):
        start = data.find(b"stream", match.end(), match.end() + 1024)
        if start < 0:
            continue
        start += len(b"stream")
        start += 2 if data[start : start + 2] == b"\r\n" else 1
        inflater = zlib.decompressobj()
        try:
            chunk = inflater.decompress(data[start : start + budget], budget)
        except zlib.error:
            continue
        chunks.append(chunk)
        budget -= len(chunk)
        if budget <= 0:
            break
    return b"\n".join(chunks)


def _audit_pdf(
    data: bytes,
    spec: dict[str, Any],
    column_mm: float,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    issues: list[dict[str, str]] = []
    if not data.startswith(b"%PDF-"):
        issues.append(
            _issue(
                "invalid_pdf_header",
                "error",
                "文件缺少有效的 %PDF- 文件头。",
                "File is missing a valid %PDF- header.",
            )
        )
        return {}, issues

    data = _pdf_object_text(data)
    measured: dict[str, Any] = {
        "has_type3": bool(_TYPE3_RE.search(data)),
    }
    match = _MEDIABOX_RE.search(data)
    if match is None:
        issues.append(
            _issue(
                "missing_mediabox",
                "warning",
                "PDF 中未找到 /MediaBox，无法核验页面物理尺寸。",
                "No /MediaBox found in PDF; cannot verify physical page size.",
            )
        )
    else:
        # Longer numbers are not page sizes, and could overflow to infinity.
        x0, y0, x1, y1 = (float(value[:32]) for value in match.groups())
        width_pt = abs(x1 - x0)
        height_pt = abs(y1 - y0)
        width_mm = width_pt * _PT_TO_MM
        height_mm = height_pt * _PT_TO_MM
        max_height_mm = float(spec["max_height_mm"])
        measured.update(
            {
                "mediabox": [x0, y0, x1, y1],
                "width_pt": round(width_pt, 3),
                "height_pt": round(height_pt, 3),
                "width_mm": round(width_mm, 2),
                "height_mm": round(height_mm, 2),
                "column_width_mm": column_mm,
                "max_height_mm": max_height_mm,
            }
        )
        if width_mm > column_mm + _WIDTH_TOLERANCE_MM:
            issues.append(
                _issue(
                    "width_exceeds_column",
                    "error",
                    f"PDF 页面宽度 {width_mm:.1f} mm 超过栏宽 {column_mm:.1f} mm。",
                    f"PDF page width {width_mm:.1f} mm exceeds the {column_mm:.1f} mm column width.",
                )
            )
        if height_mm > max_height_mm + _WIDTH_TOLERANCE_MM:
            issues.append(
                _issue(
                    "height_exceeds_max",
                    "error",
                    f"PDF 页面高度 {height_mm:.1f} mm 超过最大高度 {max_height_mm:.1f} mm。",
                    f"PDF page height {height_mm:.1f} mm exceeds the {max_height_mm:.1f} mm maximum height.",
                )
            )

    if measured["has_type3"]:
        issues.append(
            _issue(
                "type3_font",
                "warning",
                "检测到 Type3 字体，部分期刊不接受 Type3；建议改用 TrueType（pdf.fonttype = 42）。",
                "Type3 fonts detected; many journals reject Type3. Use TrueType instead (pdf.fonttype = 42).",
            )
        )
    return measured, issues


_LENGTH_RE = re.compile(
    r"^\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*([a-zA-Z%]*)\s*$"
)
_DOCTYPE_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
# The external SVG 1.x doctype that matplotlib and Inkscape write.  It is dropped
# before parsing; a doctype with an internal subset or an entity is still refused.
_SVG_DOCTYPE_RE = re.compile(r"<!DOCTYPE\s+svg\b[^<>\[\]]*>", re.IGNORECASE)
_TEXTLENGTH_RE = re.compile(r"\btextLength\s*=")


def _svg_length_to_mm(value: str | None) -> float | None:
    if value is None:
        return None
    match = _LENGTH_RE.match(value)
    if match is None:
        return None
    number = float(match.group(1))
    if not math.isfinite(number):
        return None
    unit = match.group(2).lower()
    if unit in ("", "px"):
        return number * _PX_TO_MM
    if unit == "mm":
        return number
    if unit == "cm":
        return number * 10.0
    if unit == "in":
        return number * 25.4
    if unit == "pt":
        return number * _PT_TO_MM
    if unit == "pc":
        return number * 25.4 / 6.0
    return None


def _svg_numeric(value: str | None) -> float | None:
    if value is None:
        return None
    match = _LENGTH_RE.match(value)
    if match is None:
        return None
    if match.group(2):
        return None
    return float(match.group(1))


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _style_value(style: str | None, key: str) -> str | None:
    if not style:
        return None
    for declaration in style.split(";"):
        if ":" not in declaration:
            continue
        name, value = declaration.split(":", 1)
        if name.strip().lower() == key:
            return value.strip()
    return None


def _is_white_paint(value: str | None) -> bool:
    if not value:
        return False
    normalized = re.sub(r"\s+", "", value.strip().strip("\"'")).lower()
    return normalized in {"#fff", "#ffffff", "white", "rgb(255,255,255)", "rgb(100%,100%,100%)"}


def _is_transparent(attrs: dict[str, str]) -> bool:
    style = attrs.get("style")
    opacity_raw = _style_value(style, "opacity") or attrs.get("opacity")
    fill_opacity_raw = _style_value(style, "fill-opacity") or attrs.get("fill-opacity")
    for raw in (opacity_raw, fill_opacity_raw):
        if raw is None:
            continue
        try:
            if float(raw.strip().rstrip("%")) <= 0.01:
                return True
        except ValueError:
            continue
    return False


def _rect_is_full_canvas(
    attrs: dict[str, str],
    viewbox: tuple[float, float, float, float] | None,
) -> bool:
    width_raw = attrs.get("width")
    height_raw = attrs.get("height")
    if width_raw is None or height_raw is None:
        return False
    normalized = {width_raw.strip().lower(), height_raw.strip().lower()}
    if normalized <= {"100%", "100.0%"}:
        return True
    x_val = _svg_numeric(attrs.get("x")) or 0.0
    y_val = _svg_numeric(attrs.get("y")) or 0.0
    if abs(x_val) > 0.01 or abs(y_val) > 0.01:
        return False
    if viewbox is not None:
        rect_w = _svg_numeric(width_raw)
        rect_h = _svg_numeric(height_raw)
        if (
            rect_w is not None
            and rect_h is not None
            and rect_w >= viewbox[2] * 0.99
            and rect_h >= viewbox[3] * 0.99
        ):
            return True
    return False


_POLYGON_PATH_RE = re.compile(r"[\s,\d.eE+MLZz-]*")
_NUMBER_RE = re.compile(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
_MAX_BACKGROUND_PATH_CHARS = 1000


def _path_is_full_canvas(
    path_data: str | None,
    viewbox: tuple[float, float, float, float] | None,
) -> bool:
    """Whether a rectangle drawn as a path, as matplotlib does, covers the canvas."""

    if viewbox is None or not path_data or len(path_data) > _MAX_BACKGROUND_PATH_CHARS:
        return False
    if _POLYGON_PATH_RE.fullmatch(path_data) is None:
        return False
    numbers = [float(value) for value in _NUMBER_RE.findall(path_data)]
    points = set(zip(numbers[::2], numbers[1::2]))
    if len(numbers) % 2 or len(points) != 4:
        return False
    xs = sorted({x for x, _y in points})
    ys = sorted({y for _x, y in points})
    if len(xs) != 2 or len(ys) != 2:
        return False
    slack_x, slack_y = viewbox[2] * 0.01, viewbox[3] * 0.01
    return (
        xs[0] <= viewbox[0] + slack_x
        and ys[0] <= viewbox[1] + slack_y
        and xs[1] >= viewbox[0] + viewbox[2] - slack_x
        and ys[1] >= viewbox[1] + viewbox[3] - slack_y
    )


def _audit_svg(
    data: bytes,
    spec: dict[str, Any],
    column_mm: float,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    issues: list[dict[str, str]] = []
    text = _SVG_DOCTYPE_RE.sub("", data.decode("utf-8", "replace"), count=1)
    if _DOCTYPE_ENTITY_RE.search(text):
        issues.append(
            _issue(
                "xxe_doctype_entity",
                "error",
                "SVG 包含 <!DOCTYPE 或 <!ENTITY 声明，存在 XXE 风险，已拒绝解析。",
                "SVG contains a <!DOCTYPE or <!ENTITY declaration (XXE risk); parsing rejected.",
            )
        )
        return {}, issues

    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        issues.append(
            _issue(
                "invalid_svg",
                "error",
                f"SVG XML 解析失败：{exc}",
                f"SVG XML parsing failed: {exc}",
            )
        )
        return {}, issues
    if _local_name(root.tag) != "svg":
        issues.append(
            _issue(
                "invalid_svg_root",
                "error",
                "SVG 根元素不是 <svg>。",
                "SVG root element is not <svg>.",
            )
        )
        return {}, issues

    viewbox: tuple[float, float, float, float] | None = None
    viewbox_raw = root.attrib.get("viewBox") or root.attrib.get("viewbox")
    if viewbox_raw:
        parts = [part for part in re.split(r"[,\s]+", viewbox_raw.strip()) if part]
        if len(parts) == 4:
            try:
                min_x, min_y, width, height = (float(part) for part in parts)
                viewbox = (min_x, min_y, width, height)
                if not all(math.isfinite(part) for part in viewbox):
                    viewbox = None
            except ValueError:
                viewbox = None

    width_mm = _svg_length_to_mm(root.attrib.get("width"))
    height_mm = _svg_length_to_mm(root.attrib.get("height"))
    if viewbox is not None and viewbox[2] > 0 and viewbox[3] > 0:
        if width_mm is None:
            width_mm = viewbox[2] * _PX_TO_MM
        if height_mm is None:
            height_mm = viewbox[3] * _PX_TO_MM

    measured: dict[str, Any] = {
        "width_mm": round(width_mm, 2) if width_mm is not None else None,
        "height_mm": round(height_mm, 2) if height_mm is not None else None,
        "viewbox": list(viewbox) if viewbox is not None else None,
        "has_text_length": bool(_TEXTLENGTH_RE.search(text)),
        "has_white_background": False,
        "column_width_mm": column_mm,
        "max_height_mm": float(spec["max_height_mm"]),
    }

    if width_mm is None or height_mm is None:
        issues.append(
            _issue(
                "missing_dimensions",
                "warning",
                "SVG 缺少可识别的 width/height/viewBox，无法核验物理尺寸。",
                "SVG has no usable width/height/viewBox; cannot verify physical size.",
            )
        )
    else:
        max_height_mm = float(spec["max_height_mm"])
        if width_mm > column_mm + _WIDTH_TOLERANCE_MM:
            issues.append(
                _issue(
                    "width_exceeds_column",
                    "error",
                    f"SVG 宽度 {width_mm:.1f} mm 超过栏宽 {column_mm:.1f} mm。",
                    f"SVG width {width_mm:.1f} mm exceeds the {column_mm:.1f} mm column width.",
                )
            )
        if height_mm > max_height_mm + _WIDTH_TOLERANCE_MM:
            issues.append(
                _issue(
                    "height_exceeds_max",
                    "error",
                    f"SVG 高度 {height_mm:.1f} mm 超过最大高度 {max_height_mm:.1f} mm。",
                    f"SVG height {height_mm:.1f} mm exceeds the {max_height_mm:.1f} mm maximum height.",
                )
            )

    if measured["has_text_length"]:
        issues.append(
            _issue(
                "textlength_attribute",
                "warning",
                "SVG 使用了 textLength 属性，可能在替换字体后产生文字挤压或拉伸。",
                "SVG uses textLength attributes, which can squash or stretch text after font substitution.",
            )
        )

    has_white_bg = False
    for element in root.iter():
        tag = _local_name(element.tag)
        if tag not in ("rect", "path"):
            continue
        attrs = {key: value for key, value in element.attrib.items()}
        fill = attrs.get("fill") or _style_value(attrs.get("style"), "fill")
        if not _is_white_paint(fill):
            continue
        if _is_transparent(attrs):
            continue
        if tag == "path":
            if _path_is_full_canvas(attrs.get("d"), viewbox):
                has_white_bg = True
                break
            continue
        full_canvas = _rect_is_full_canvas(attrs, viewbox)
        if not full_canvas and width_mm is not None and height_mm is not None:
            rect_w_mm = _svg_length_to_mm(attrs.get("width"))
            rect_h_mm = _svg_length_to_mm(attrs.get("height"))
            x_val = _svg_numeric(attrs.get("x")) or 0.0
            y_val = _svg_numeric(attrs.get("y")) or 0.0
            if (
                rect_w_mm is not None
                and rect_h_mm is not None
                and abs(x_val) <= 0.01
                and abs(y_val) <= 0.01
                and rect_w_mm >= width_mm * 0.99
                and rect_h_mm >= height_mm * 0.99
            ):
                full_canvas = True
        if full_canvas:
            has_white_bg = True
            break

    measured["has_white_background"] = has_white_bg
    if has_white_bg:
        issues.append(
            _issue(
                "opaque_white_background",
                "warning",
                "检测到铺满画布的白色不透明背景矩形，期刊通常要求透明背景。",
                "Full-canvas opaque white background rectangle detected; journals usually require transparency.",
            )
        )
    return measured, issues


def audit_figure_for_journal(
    path: str | Path,
    journal_id: str = "general_sci",
    *,
    layout: str = "single_column",
    kind: str = "combo",
) -> dict[str, Any]:
    """Audit one figure file against a journal preset without raising I/O errors.

    Unknown ``journal_id`` raises ``KeyError``; invalid ``layout`` or ``kind``
    raise ``ValueError``. Missing, unreadable, corrupt and unsupported files are
    reported as structured failure issues instead of exceptions.
    """

    if journal_id not in JOURNAL_SPECS:
        raise KeyError(journal_id)
    if layout not in _LAYOUTS:
        raise ValueError(f"unsupported layout: {layout!r}")
    if kind not in _KINDS:
        raise ValueError(f"unsupported kind: {kind!r}")

    spec = JOURNAL_SPECS[journal_id]
    column_mm = float(spec[_LAYOUTS[layout]])
    figure_path = Path(path)
    fmt = figure_path.suffix.lower().lstrip(".") or "unknown"
    measured: dict[str, Any] = {}
    issues: list[dict[str, str]] = []

    if not figure_path.exists():
        issues.append(
            _issue(
                "file_not_found",
                "error",
                "指定的图像文件不存在。",
                "The specified figure file does not exist.",
            )
        )
        return _build_result(
            journal_id=journal_id, fmt=fmt, measured=measured, issues=issues
        )
    if not figure_path.is_file():
        issues.append(
            _issue(
                "not_a_file",
                "error",
                "指定路径不是普通文件。",
                "The specified path is not a regular file.",
            )
        )
        return _build_result(
            journal_id=journal_id, fmt=fmt, measured=measured, issues=issues
        )
    try:
        size = figure_path.stat().st_size
        if size > _MAX_INPUT_BYTES:
            issues.append(
                _issue(
                    "file_too_large",
                    "error",
                    f"文件大小超过 {_MAX_INPUT_BYTES} 字节上限。",
                    f"File exceeds the {_MAX_INPUT_BYTES} byte limit.",
                )
            )
            return _build_result(
                journal_id=journal_id, fmt=fmt, measured=measured, issues=issues
            )
        data = figure_path.read_bytes()
    except OSError as exc:
        issues.append(
            _issue(
                "unreadable_file",
                "error",
                f"无法读取图像文件：{exc}",
                f"Could not read the figure file: {exc}",
            )
        )
        return _build_result(
            journal_id=journal_id, fmt=fmt, measured=measured, issues=issues
        )

    if fmt == "png":
        measured, issues = _audit_png(figure_path, data, spec, column_mm, kind)
    elif fmt == "pdf":
        measured, issues = _audit_pdf(data, spec, column_mm)
    elif fmt == "svg":
        measured, issues = _audit_svg(data, spec, column_mm)
    else:
        issues.append(
            _issue(
                "unsupported_format",
                "error",
                f"不支持的文件格式：{fmt or 'unknown'}（支持 PNG、PDF、SVG）。",
                f"Unsupported file format: {fmt or 'unknown'} (PNG, PDF, SVG supported).",
            )
        )
    return _build_result(
        journal_id=journal_id, fmt=fmt, measured=measured, issues=issues
    )


def generate_matplotlib_rc_snippet(
    journal_id: str = "general_sci",
    *,
    layout: str = "single_column",
    include_cjk: bool = False,
) -> str:
    """Return an ``ast.parse``-clean matplotlib rcParams snippet for a journal."""

    if journal_id not in JOURNAL_SPECS:
        raise KeyError(journal_id)
    if layout not in _LAYOUTS:
        raise ValueError(f"unsupported layout: {layout!r}")

    spec = JOURNAL_SPECS[journal_id]
    width_in = float(
        spec["single_col_in" if layout == "single_column" else "double_col_in"]
    )
    height_in = 4.0
    families = list(spec["font_policy"]["sans_serif_families"])
    if include_cjk:
        families.extend(family for family in _CJK_FONT_FAMILIES if family not in families)
    font_size = int(spec["font_policy"]["min_font_pt"])
    raster_dpi = max(spec["min_dpi"].values())
    layout_label = layout.replace("_", " ")
    lines = [
        f"# Matplotlib publication settings for {spec['name_en']} ({journal_id}, {layout_label}).",
        "import matplotlib as mpl",
        "",
        "mpl.rcParams.update(",
        "    {",
        '        "pdf.fonttype": 42,',
        '        "ps.fonttype": 42,',
        '        "svg.fonttype": "none",',
        '        "font.family": "sans-serif",',
        f'        "font.sans-serif": {families!r},',
        f'        "font.size": {font_size},',
        f'        "axes.titlesize": {font_size + 1},',
        f'        "axes.labelsize": {font_size},',
        f'        "xtick.labelsize": {font_size},',
        f'        "ytick.labelsize": {font_size},',
        f'        "figure.figsize": ({width_in!r}, {height_in!r}),',
        '        "figure.dpi": 300,',
        f'        "savefig.dpi": {raster_dpi},',
        '        "savefig.transparent": True,',
        '        "savefig.bbox": "standard",  # "tight" would change the column width',
        '        "figure.constrained_layout.use": True,',
        '        "figure.facecolor": "none",',
        '        "axes.facecolor": "none",',
    ]
    if include_cjk:
        lines.extend(
            [
                '        "axes.unicode_minus": False,',
            ]
        )
    lines.extend(
        [
            "    }",
            ")",
            "",
        ]
    )
    if include_cjk:
        lines.append(
            "# CJK font hint: install Noto Sans CJK SC or Source Han Sans SC if glyphs are missing."
        )
    lines.extend(
        [
            "# Preview guidance: render draft raster previews at 300 DPI with transparent=True.",
            f"# Final line art: render at {raster_dpi} DPI (the journal's line-art minimum) and prefer vector export.",
            '# Example vector export: fig.savefig("figure.pdf", transparent=True)',
            '# Example preview export: fig.savefig("figure_preview.png", dpi=300, transparent=True)',
            "",
        ]
    )
    return "\n".join(lines)
