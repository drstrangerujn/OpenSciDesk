"""Tests for curated journal figure specs and the stdlib preflight auditor."""

from __future__ import annotations

import ast
import json
import time
import struct
import zlib
from pathlib import Path

import pytest

from openscidesk.documents.journal_specs import (
    JOURNAL_SPECS,
    OKABE_ITO_PALETTE,
    audit_figure_for_journal,
    generate_matplotlib_rc_snippet,
    get_journal_spec,
    list_journal_specs,
)


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + chunk_type
        + payload
        + struct.pack(">I", zlib.crc32(chunk_type + payload) & 0xFFFFFFFF)
    )


def _make_png(
    width: int,
    height: int,
    *,
    dpi: float | None = None,
    dpi_y: float | None = None,
) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunks = [b"\x89PNG\r\n\x1a\n", _png_chunk(b"IHDR", ihdr)]
    if dpi is not None:
        ppu_x = round(dpi / 0.0254)
        ppu_y = round((dpi_y if dpi_y is not None else dpi) / 0.0254)
        chunks.append(_png_chunk(b"pHYs", struct.pack(">IIB", ppu_x, ppu_y, 1)))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"".join(chunks)


def _make_pdf(width_mm: float, height_mm: float, *, extra: str = "") -> bytes:
    width_pt = width_mm / 25.4 * 72.0
    height_pt = height_mm / 25.4 * 72.0
    body = (
        "%PDF-1.7\n"
        "1 0 obj\n"
        "<< /Type /Page "
        f"/MediaBox [0 0 {width_pt:.4f} {height_pt:.4f}] >>\n"
        "endobj\n"
        f"{extra}"
        "%%EOF\n"
    )
    return body.encode("ascii")


def _issue_codes(result: dict) -> set[str]:
    return {issue["code"] for issue in result["issues"]}


def test_all_six_journals_and_required_fields() -> None:
    expected_ids = {"nature", "science", "cell", "nejm", "lancet", "general_sci"}
    assert set(JOURNAL_SPECS) == expected_ids
    assert len(OKABE_ITO_PALETTE) >= 8
    assert all(color.startswith("#") and len(color) == 7 for color in OKABE_ITO_PALETTE)

    for journal_id in expected_ids:
        spec = get_journal_spec(journal_id)
        assert spec["name_zh"]
        assert spec["name_en"]
        assert spec["single_col_mm"] > 0
        assert spec["double_col_mm"] > spec["single_col_mm"]
        assert spec["single_col_in"] == pytest.approx(spec["single_col_mm"] / 25.4)
        assert spec["double_col_in"] == pytest.approx(spec["double_col_mm"] / 25.4)
        assert spec["max_height_mm"] > 0
        assert set(spec["min_dpi"]) == {"lineart", "combo", "photo"}
        assert spec["min_dpi"]["lineart"] >= spec["min_dpi"]["combo"] >= spec["min_dpi"]["photo"]
        assert isinstance(spec["preferred_formats"], tuple)
        assert "pdf" in spec["preferred_formats"]
        font_policy = spec["font_policy"]
        assert "Arial" in font_policy["sans_serif_families"]
        assert "Helvetica" in font_policy["sans_serif_families"]
        assert font_policy["min_font_pt"] > 0
        assert font_policy["embed_truetype"] is True
        assert spec["palette"] == OKABE_ITO_PALETTE


def test_deep_copy_immutability() -> None:
    listed = list_journal_specs()
    assert len(listed) == 6
    listed[0]["name_en"] = "MUTATED"
    listed[0]["min_dpi"]["combo"] = 1
    listed[0]["font_policy"]["sans_serif_families"].append("Comic Sans MS")
    assert get_journal_spec("nature")["name_en"] != "MUTATED"
    assert get_journal_spec("nature")["min_dpi"]["combo"] != 1
    assert "Comic Sans MS" not in get_journal_spec("nature")["font_policy"]["sans_serif_families"]

    first = get_journal_spec("general_sci")
    first["min_dpi"]["photo"] = 9999
    first["font_policy"]["embed_truetype"] = False
    second = get_journal_spec("general_sci")
    assert second["min_dpi"]["photo"] == 300
    assert second["font_policy"]["embed_truetype"] is True
    assert JOURNAL_SPECS["general_sci"]["min_dpi"]["photo"] == 300


def test_unknown_journal_and_invalid_options() -> None:
    with pytest.raises(KeyError):
        get_journal_spec("not_a_journal")
    with pytest.raises(KeyError):
        audit_figure_for_journal("whatever.png", "not_a_journal")
    with pytest.raises(KeyError):
        generate_matplotlib_rc_snippet("not_a_journal")
    with pytest.raises(ValueError):
        audit_figure_for_journal("whatever.png", layout="triple_column")
    with pytest.raises(ValueError):
        audit_figure_for_journal("whatever.png", kind="sketch")
    with pytest.raises(ValueError):
        generate_matplotlib_rc_snippet(layout="triple_column")


def test_png_high_dpi_with_vector_sibling_passes(tmp_path: Path) -> None:
    png = tmp_path / "figure.png"
    png.write_bytes(_make_png(800, 800, dpi=300))
    (tmp_path / "figure.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    result = audit_figure_for_journal(png, "general_sci", layout="single_column", kind="combo")
    assert result["status"] == "pass"
    assert result["ok"] is True
    assert result["format"] == "png"
    assert result["journal_id"] == "general_sci"
    assert result["issues"] == []
    assert result["measured"]["width_px"] == 800
    assert result["measured"]["dpi"] == pytest.approx(300, abs=0.1)
    assert result["measured"]["width_mm"] == pytest.approx(800 / 300 * 25.4, abs=0.1)
    assert result["measured"]["vector_sibling"] == "figure.pdf"


def test_png_low_dpi_fails(tmp_path: Path) -> None:
    png = tmp_path / "low.png"
    png.write_bytes(_make_png(400, 400, dpi=100))
    result = audit_figure_for_journal(png, "general_sci", kind="combo")
    assert result["status"] == "fail"
    assert result["ok"] is False
    assert "dpi_too_low" in _issue_codes(result)
    issue = next(item for item in result["issues"] if item["code"] == "dpi_too_low")
    assert issue["severity"] == "error"
    assert issue["message_zh"] and issue["message_en"]


def test_png_missing_phys_warns(tmp_path: Path) -> None:
    png = tmp_path / "nophys.png"
    png.write_bytes(_make_png(400, 400))
    result = audit_figure_for_journal(png, "general_sci", kind="combo")
    assert result["status"] == "warn"
    assert result["ok"] is False
    assert "missing_phys" in _issue_codes(result)
    assert result["measured"]["dpi"] is None


def test_png_physical_width_check(tmp_path: Path) -> None:
    png = tmp_path / "wide.png"
    png.write_bytes(_make_png(2000, 600, dpi=300))
    (tmp_path / "wide.svg").write_text("<svg/>", encoding="utf-8")
    single = audit_figure_for_journal(png, "general_sci", layout="single_column")
    assert single["status"] == "fail"
    assert "width_exceeds_column" in _issue_codes(single)
    assert "no_vector_sibling" not in _issue_codes(single)
    assert single["measured"]["vector_sibling"] == "wide.svg"

    double = audit_figure_for_journal(png, "general_sci", layout="double_column")
    assert "width_exceeds_column" not in _issue_codes(double)
    assert double["status"] == "pass"

    low_y = tmp_path / "anisotropic.png"
    low_y.write_bytes(_make_png(1000, 1000, dpi=300, dpi_y=150))
    anisotropic = audit_figure_for_journal(low_y, "general_sci", kind="combo")
    assert anisotropic["status"] == "fail"
    assert "dpi_too_low" in _issue_codes(anisotropic)
    assert anisotropic["measured"]["dpi"] == pytest.approx(150, abs=0.1)


def test_png_vector_sibling_detection(tmp_path: Path) -> None:
    png = tmp_path / "plot.png"
    png.write_bytes(_make_png(800, 800, dpi=300))
    without = audit_figure_for_journal(png, "general_sci", kind="combo")
    assert without["status"] == "warn"
    assert "no_vector_sibling" in _issue_codes(without)
    assert without["measured"]["vector_sibling"] is None

    (tmp_path / "plot.svg").write_text("<svg/>", encoding="utf-8")
    with_svg = audit_figure_for_journal(png, "general_sci", kind="combo")
    assert with_svg["status"] == "pass"
    assert with_svg["measured"]["vector_sibling"] == "plot.svg"


def test_png_corrupt_missing_and_unsupported(tmp_path: Path) -> None:
    missing = audit_figure_for_journal(tmp_path / "absent.png", "general_sci")
    assert missing["status"] == "fail"
    assert "file_not_found" in _issue_codes(missing)
    assert missing["format"] == "png"

    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not a png at all")
    corrupt_result = audit_figure_for_journal(corrupt, "general_sci")
    assert corrupt_result["status"] == "fail"
    assert "invalid_png" in _issue_codes(corrupt_result)

    truncated = tmp_path / "truncated.png"
    truncated.write_bytes(_make_png(100, 100, dpi=300)[:20])
    truncated_result = audit_figure_for_journal(truncated, "general_sci")
    assert truncated_result["status"] == "fail"
    assert "invalid_png" in _issue_codes(truncated_result)

    unsupported = tmp_path / "figure.txt"
    unsupported.write_text("hello", encoding="utf-8")
    unsupported_result = audit_figure_for_journal(unsupported, "general_sci")
    assert unsupported_result["status"] == "fail"
    assert unsupported_result["format"] == "txt"
    assert "unsupported_format" in _issue_codes(unsupported_result)

    directory = tmp_path / "folder.png"
    directory.mkdir()
    directory_result = audit_figure_for_journal(directory, "general_sci")
    assert directory_result["status"] == "fail"
    assert "not_a_file" in _issue_codes(directory_result)


def test_pdf_valid_mediabox_passes(tmp_path: Path) -> None:
    pdf = tmp_path / "figure.pdf"
    pdf.write_bytes(_make_pdf(80.0, 100.0))
    result = audit_figure_for_journal(pdf, "general_sci", layout="single_column")
    assert result["status"] == "pass"
    assert result["ok"] is True
    assert result["format"] == "pdf"
    assert result["measured"]["width_mm"] == pytest.approx(80.0, abs=0.1)
    assert result["measured"]["height_mm"] == pytest.approx(100.0, abs=0.1)
    assert result["measured"]["has_type3"] is False


def test_pdf_oversized_width_fails(tmp_path: Path) -> None:
    pdf = tmp_path / "wide.pdf"
    pdf.write_bytes(_make_pdf(160.0, 100.0))
    result = audit_figure_for_journal(pdf, "general_sci", layout="single_column")
    assert result["status"] == "fail"
    assert "width_exceeds_column" in _issue_codes(result)
    assert result["measured"]["width_mm"] == pytest.approx(160.0, abs=0.1)

    double = audit_figure_for_journal(pdf, "general_sci", layout="double_column")
    assert double["status"] == "pass"


def test_pdf_type3_font_warns(tmp_path: Path) -> None:
    pdf = tmp_path / "type3.pdf"
    pdf.write_bytes(_make_pdf(80.0, 100.0, extra="2 0 obj\n<< /Subtype /Type3 >>\nendobj\n"))
    result = audit_figure_for_journal(pdf, "general_sci")
    assert result["status"] == "warn"
    assert result["ok"] is False
    assert "type3_font" in _issue_codes(result)
    assert result["measured"]["has_type3"] is True


def test_pdf_invalid_header_and_missing_mediabox(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    bad_result = audit_figure_for_journal(bad, "general_sci")
    assert bad_result["status"] == "fail"
    assert "invalid_pdf_header" in _issue_codes(bad_result)

    no_box = tmp_path / "nobox.pdf"
    no_box.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Page >>\nendobj\n%%EOF\n")
    no_box_result = audit_figure_for_journal(no_box, "general_sci")
    assert no_box_result["status"] == "warn"
    assert "missing_mediabox" in _issue_codes(no_box_result)


def test_svg_clean_passes(tmp_path: Path) -> None:
    svg = tmp_path / "figure.svg"
    svg.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="100mm" '
        'viewBox="0 0 80 100">'
        '<line x1="0" y1="0" x2="80" y2="100" stroke="#000"/>'
        "</svg>",
        encoding="utf-8",
    )
    result = audit_figure_for_journal(svg, "general_sci")
    assert result["status"] == "pass"
    assert result["ok"] is True
    assert result["format"] == "svg"
    assert result["measured"]["width_mm"] == pytest.approx(80.0, abs=0.1)
    assert result["measured"]["height_mm"] == pytest.approx(100.0, abs=0.1)
    assert result["measured"]["has_text_length"] is False
    assert result["measured"]["has_white_background"] is False


def test_svg_textlength_warns(tmp_path: Path) -> None:
    svg = tmp_path / "text.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="100mm" '
        'viewBox="0 0 80 100"><text x="5" y="10" textLength="40" '
        'lengthAdjust="spacingAndGlyphs">Label</text></svg>',
        encoding="utf-8",
    )
    result = audit_figure_for_journal(svg, "general_sci")
    assert result["status"] == "warn"
    assert "textlength_attribute" in _issue_codes(result)
    assert result["measured"]["has_text_length"] is True


def test_svg_white_background_rect_warns(tmp_path: Path) -> None:
    variants = (
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<rect width="100%" height="100%" style="fill: #FFF; stroke: none"/>',
        '<rect width="100%" height="100%" fill="WHITE"/>',
        '<rect x="0" y="0" width="80" height="100" fill="#fff"/>',
    )
    for index, rect in enumerate(variants):
        svg = tmp_path / f"bg{index}.svg"
        svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="100mm" '
            f'viewBox="0 0 80 100">{rect}</svg>',
            encoding="utf-8",
        )
        result = audit_figure_for_journal(svg, "general_sci")
        assert result["status"] == "warn", (index, result)
        assert "opaque_white_background" in _issue_codes(result), (index, result)
        assert result["measured"]["has_white_background"] is True


def test_svg_transparent_white_rect_does_not_warn(tmp_path: Path) -> None:
    svg = tmp_path / "transparent.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="100mm" '
        'viewBox="0 0 80 100">'
        '<rect width="100%" height="100%" fill="#ffffff" fill-opacity="0"/>'
        "</svg>",
        encoding="utf-8",
    )
    result = audit_figure_for_journal(svg, "general_sci")
    assert result["status"] == "pass"
    assert result["measured"]["has_white_background"] is False


def test_svg_doctype_entity_and_malformed_rejected(tmp_path: Path) -> None:
    doctype = tmp_path / "doctype.svg"
    doctype.write_text(
        '<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        '<svg xmlns="http://www.w3.org/2000/svg" width="80mm" height="100mm">'
        "<text>&xxe;</text></svg>",
        encoding="utf-8",
    )
    doctype_result = audit_figure_for_journal(doctype, "general_sci")
    assert doctype_result["status"] == "fail"
    assert "xxe_doctype_entity" in _issue_codes(doctype_result)
    assert doctype_result["measured"] == {}

    entity = tmp_path / "entity.svg"
    entity.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><!ENTITY foo "bar"></svg>',
        encoding="utf-8",
    )
    entity_result = audit_figure_for_journal(entity, "general_sci")
    assert entity_result["status"] == "fail"
    assert "xxe_doctype_entity" in _issue_codes(entity_result)

    malformed = tmp_path / "malformed.svg"
    malformed.write_text('<svg width="10mm"><rect></svg>', encoding="utf-8")
    malformed_result = audit_figure_for_journal(malformed, "general_sci")
    assert malformed_result["status"] == "fail"
    assert "invalid_svg" in _issue_codes(malformed_result)

    not_svg = tmp_path / "other.svg"
    not_svg.write_text("<html><body/></html>", encoding="utf-8")
    not_svg_result = audit_figure_for_journal(not_svg, "general_sci")
    assert not_svg_result["status"] == "fail"
    assert "invalid_svg_root" in _issue_codes(not_svg_result)


def test_svg_viewbox_fallback_and_width_check(tmp_path: Path) -> None:
    svg = tmp_path / "wide.svg"
    svg.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 200">'
        '<line x1="0" y1="0" x2="600" y2="200"/></svg>',
        encoding="utf-8",
    )
    single = audit_figure_for_journal(svg, "general_sci", layout="single_column")
    assert single["measured"]["width_mm"] == pytest.approx(600 * 25.4 / 96, abs=0.1)
    assert single["status"] == "fail"
    assert "width_exceeds_column" in _issue_codes(single)

    double = audit_figure_for_journal(svg, "general_sci", layout="double_column")
    assert "width_exceeds_column" not in _issue_codes(double)
    assert double["status"] == "pass"


def test_matplotlib_rc_snippet_all_journals_layouts_and_cjk() -> None:
    for journal_id in JOURNAL_SPECS:
        spec = JOURNAL_SPECS[journal_id]
        for layout, width_key in (
            ("single_column", "single_col_in"),
            ("double_column", "double_col_in"),
        ):
            for include_cjk in (False, True):
                snippet = generate_matplotlib_rc_snippet(
                    journal_id, layout=layout, include_cjk=include_cjk
                )
                ast.parse(snippet)
                assert '"pdf.fonttype": 42' in snippet
                assert '"ps.fonttype": 42' in snippet
                assert '"svg.fonttype": "none"' in snippet
                assert "Arial" in snippet
                assert "Helvetica" in snippet
                assert "transparent" in snippet
                assert "300" in snippet
                assert f'"savefig.dpi": {spec["min_dpi"]["lineart"]}' in snippet
                assert repr(float(spec[width_key])) in snippet
                if include_cjk:
                    assert "Noto Sans CJK SC" in snippet
                    assert '"axes.unicode_minus": False' in snippet
                else:
                    assert "Noto Sans CJK SC" not in snippet
                    assert "axes.unicode_minus" not in snippet


# ---------------------------------------------------------------------------
# Regressions
# ---------------------------------------------------------------------------

_SVG_DOCTYPE = (
    '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN"\n'
    '  "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">'
)


def _svg(tmp_path: Path, prolog: str = "", attrs: str = 'width="80mm" height="50mm"') -> dict:
    path = tmp_path / "figure.svg"
    path.write_text(
        f'<?xml version="1.0"?>\n{prolog}\n<svg xmlns="http://www.w3.org/2000/svg" {attrs}/>',
        encoding="utf-8",
    )
    return audit_figure_for_journal(path)


def test_svg_with_the_standard_matplotlib_doctype_is_audited(tmp_path: Path) -> None:
    result = _svg(tmp_path, _SVG_DOCTYPE)
    assert result["status"] == "pass"
    assert result["measured"]["width_mm"] == 80.0


@pytest.mark.parametrize(
    "prolog",
    [
        '<!DOCTYPE svg SYSTEM "x.dtd" [<!ENTITY a "b">]>',
        "<!DOCTYPE svg [<!ELEMENT svg ANY>]>",
        _SVG_DOCTYPE + '<!DOCTYPE svg [<!ENTITY a "b">]>',
        '<!DOCTYPE html PUBLIC "x" "y">',
    ],
)
def test_svg_with_any_other_dtd_is_still_refused(tmp_path: Path, prolog: str) -> None:
    assert _issue_codes(_svg(tmp_path, prolog)) == {"xxe_doctype_entity"}


@pytest.mark.parametrize(
    "attrs",
    ['width="1e999" height="nan"', 'viewBox="0 0 inf nan"', 'viewBox="0 0 1e999 5"'],
)
def test_svg_sizes_stay_valid_json(tmp_path: Path, attrs: str) -> None:
    result = _svg(tmp_path, attrs=attrs)
    json.dumps(result, allow_nan=False)
    assert "missing_dimensions" in _issue_codes(result)


def test_long_digit_runs_do_not_stall_the_audit(tmp_path: Path) -> None:
    digits = "1" * 50_000
    started = time.perf_counter()
    _svg(tmp_path, attrs=f'width="{digits}!" height="1"')
    pdf = tmp_path / "figure.pdf"
    pdf.write_bytes(b"%PDF-1.7\n/MediaBox [0 0 " + digits.encode() + b"!")
    audit_figure_for_journal(pdf)
    assert time.perf_counter() - started < 2


def test_truncated_png_is_invalid(tmp_path: Path) -> None:
    whole = _make_png(945, 600, dpi=300)
    path = tmp_path / "figure.png"
    path.write_bytes(whole[:-12])  # exactly the IEND chunk
    assert _issue_codes(audit_figure_for_journal(path)) == {"invalid_png"}


def test_pdf_fonts_and_page_size_inside_object_streams_are_seen(tmp_path: Path) -> None:
    hidden = zlib.compress(b"<< /Type /Page /MediaBox [0 0 600 200] >> << /Type /Font /Subtype /Type3 >>")
    path = tmp_path / "figure.pdf"
    path.write_bytes(
        b"%PDF-1.7\n1 0 obj\n<< /Type /ObjStm /N 2 /First 10 /Filter /FlateDecode /Length "
        + str(len(hidden)).encode()
        + b" >>\nstream\r\n"
        + hidden
        + b"\r\nendstream\nendobj\n%%EOF\n"
    )
    assert _issue_codes(audit_figure_for_journal(path)) == {"type3_font", "width_exceeds_column"}


def test_rc_snippet_meets_the_font_and_dpi_minimums_it_is_generated_for() -> None:
    for journal_id, spec in JOURNAL_SPECS.items():
        tree = ast.parse(generate_matplotlib_rc_snippet(journal_id))
        params = next(
            {
                key.value: ast.literal_eval(value)
                for key, value in zip(node.keys, node.values, strict=True)
            }
            for node in ast.walk(tree)
            if isinstance(node, ast.Dict)
        )
        for name, value in params.items():
            if name.endswith("size") and name != "figure.figsize":
                assert value >= spec["font_policy"]["min_font_pt"], (journal_id, name)
        assert params["savefig.dpi"] >= max(spec["min_dpi"].values())
        # "tight" crops or pads the canvas, so the file is no longer column-wide.
        assert params["savefig.bbox"] == "standard"


@pytest.mark.parametrize(
    ("path_data", "style", "expected"),
    [
        # What matplotlib writes for the figure background of a 216 pt square.
        ("M 0 216 \nL 216 216 \nL 216 0 \nL 0 0 \nz\n", "fill: #ffffff", True),
        ("M 0 216 L 216 216 L 216 0 L 0 0 L 0 216 z", "fill: #ffffff", True),
        ("M 0 216 L 216 216 L 216 0 L 0 0 z", "fill: none", False),
        ("M 0 216 L 216 216 L 216 0 L 0 0 z", "fill: #eeeeee", False),
        ("M 0 216 L 216 216 L 216 0 L 0 0 z", "fill: #ffffff; opacity: 0", False),
        # The plot area, a triangle and a curve do not cover the canvas.
        ("M 27 190 L 200 190 L 200 26 L 27 26 z", "fill: #ffffff", False),
        ("M 0 216 L 216 216 L 216 0 z", "fill: #ffffff", False),
        ("M 0 216 C 216 216 216 0 0 0 z", "fill: #ffffff", False),
        ("M 0 216 L 216", "fill: #ffffff", False),
    ],
)
def test_svg_background_drawn_as_a_path(tmp_path, path_data, style, expected) -> None:
    path = tmp_path / "figure.svg"
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="216pt" height="216pt" '
        f'viewBox="0 0 216 216"><g id="patch_1"><path d="{path_data}" '
        f'style="{style}"/></g></svg>',
        encoding="utf-8",
    )
    result = audit_figure_for_journal(path, "nature")
    assert result["measured"]["has_white_background"] is expected


def test_real_matplotlib_background_is_seen(tmp_path) -> None:
    matplotlib = pytest.importorskip("matplotlib")
    matplotlib.use("Agg")
    from matplotlib import pyplot

    figure, axes = pyplot.subplots(figsize=(3, 3))
    axes.plot([1, 2])
    for transparent in (False, True):
        path = tmp_path / f"{transparent}.svg"
        figure.savefig(path, transparent=transparent)
        measured = audit_figure_for_journal(path, "nature")["measured"]
        assert measured["has_white_background"] is not transparent
    pyplot.close(figure)
