"""First-page figure preflight. Raster ink bounds use a near-white threshold."""

from __future__ import annotations

import io
import math
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

_MAX_BYTES = 32 * 1024 * 1024
_MAX_PIXELS = 40_000_000
_URL = re.compile(r"(?:\b[a-z][a-z0-9+.-]{0,31}:)?//\S+|\bwww\.\S+", re.I)


def _targets(pixel_width):
    result = {}
    for mm in (85, 175):
        dpi = pixel_width * 25.4 / mm if pixel_width is not None else None
        result[f"{mm}mm"] = dict(
            width_mm=mm,
            dpi=round(dpi, 2) if dpi is not None else None,
            meets_300=dpi >= 300 if dpi is not None else None,
            meets_600=dpi >= 600 if dpi is not None else None,
        )
    return result


def _set_bounds(out, bounds, method):
    out["crop_method"] = method
    if not bounds:
        return
    x0, y0, x1, y1 = bounds
    width, height = out["width"], out["height"]
    out["crop_bbox"] = [
        round(x0, 4),
        round(y0, 4),
        round(x1 - x0, 4),
        round(y1 - y0, 4),
    ]
    out["crop_box"] = dict(zip(("x", "y", "width", "height"), out["crop_bbox"]))
    out["margin_ratios"] = dict(
        left=round(x0 / width, 5),
        right=round(1 - x1 / width, 5),
        top=round(y0 / height, 5),
        bottom=round(1 - y1 / height, 5),
    )


def eight_bit(img, file_format):
    """``img`` with 8 bits per channel, scaled as a browser shows it.

    Pillow's own conversion of 16-bit grayscale does not scale: every value
    above 255 becomes white. Older versions open the same PNG in mode ``I``.
    """
    if img.mode.startswith("I;16") or (img.mode == "I" and file_format == "PNG"):
        return img.convert("I").point(lambda value: value * (1 / 257)).convert("L")
    return img


def _raster_bounds(img):
    try:
        from PIL import Image
    except ImportError as exc:
        raise ValueError("Raster preflight requires Pillow") from exc
    # Use strips so a publication-resolution RGBA image does not need multiple
    # full-size color conversions just to find whitespace.
    union = None
    threshold = [255 if value < 248 else 0 for value in range(256)]
    for top in range(0, img.height, 128):
        strip = img.crop((0, top, img.width, min(top + 128, img.height))).convert(
            "RGBA"
        )
        flat = Image.new("RGB", strip.size, "white")
        flat.paste(strip, mask=strip.getchannel("A"))
        # A pixel contributes ink when any channel is significantly below white.
        ink = flat.point(threshold * 3).getbbox()
        if ink:
            x0, y0, x1, y1 = ink
            box = (x0, y0 + top, x1, y1 + top)
            union = (
                box
                if union is None
                else (
                    min(union[0], box[0]),
                    min(union[1], box[1]),
                    max(union[2], box[2]),
                    max(union[3], box[3]),
                )
            )
    return union


def _raster(data, allowed):
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("Raster preflight requires Pillow") from exc
    try:
        opened = Image.open(io.BytesIO(data), formats=[allowed])
    except Image.DecompressionBombError as exc:
        raise ValueError("Raster exceeds preview pixel limit") from exc
    with opened as source:
        if source.width * source.height > _MAX_PIXELS:
            raise ValueError("Raster exceeds preview pixel limit")
        image = ImageOps.exif_transpose(source)
        out = dict(
            width=image.width,
            height=image.height,
            units="px",
            color_mode=image.mode,
            effective_dpi=_targets(image.width),
            fonts={"status": "not_applicable"},
            crop_bbox=None,
            crop_box=None,
            margin_ratios=None,
        )
        _set_bounds(out, _raster_bounds(eight_bit(image, allowed)), "raster_ink")
    return out


_LENGTH = re.compile(r"\s*(\d+(?:\.\d+)?|\.\d+)(?:([a-z]+))?\s*", re.I)
_UNITS = {
    "": 1,
    "px": 1,
    "pt": 96 / 72,
    "pc": 16,
    "in": 96,
    "cm": 96 / 2.54,
    "mm": 96 / 25.4,
    "q": 96 / 101.6,
}


def _length(raw):
    m = _LENGTH.fullmatch(raw)
    if not m or (m[2] or "").lower() not in _UNITS:
        return None
    return float(m[1]) * _UNITS[(m[2] or "").lower()]


def _vector(width, height, units, color):
    if not all(math.isfinite(v) and 0 < v <= 1e7 for v in (width, height)):
        raise ValueError("Invalid figure dimensions")
    return dict(
        width=width,
        height=height,
        units=units,
        color_mode=color,
        effective_dpi=_targets(None),
        resolution_scope="Vector canvas has no fixed pixel DPI",
        crop_bbox=None,
        crop_box=None,
        margin_ratios=None,
        crop_method="not_measured",
    )


def _renderable_svg(root):
    # Matplotlib uses local <use> for glyphs. Bound the expanded drawing cost,
    # including references to clip paths, and discard RDF metadata before paint.
    for parent in root.iter():
        for child in list(parent):
            if child.tag.rsplit("}", 1)[-1] == "metadata":
                parent.remove(child)
    tags = set(
        (
            "svg g path rect circle ellipse line polyline polygon text tspan "
            "title desc defs style clipPath use"
        ).split()
    )
    ids = {n.get("id"): n for n in root.iter() if n.get("id")}
    weights, refs = {}, {}
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag not in tags or (tag == "svg" and node is not root):
            return False
        values = list(node.attrib.values())
        if tag == "style":
            values.append(node.text or "")
        href = next(
            (v for k, v in node.attrib.items() if k.rsplit("}", 1)[-1] == "href"), None
        )
        links = []
        if href is not None:
            if tag != "use" or not href.startswith("#") or href[1:] not in ids:
                return False
            links.append(ids[href[1:]])
        for value in values:
            if any(
                token in value.lower()
                for token in ("@", "/*", "\\", "://", "file:", "data:")
            ):
                return False
            for m in re.finditer(r"url\s*\(([^)]*)\)", value, re.I):
                link = m[1].strip(" \"'")
                if not link.startswith("#") or link[1:] not in ids or tag == "style":
                    return False
                links.append(ids[link[1:]])
        weights[node] = 1 + sum(map(len, values))
        refs[node] = [*node, *links]

    costs = {}
    active = set()

    def expanded(node, depth):
        if node in active or depth > 64:
            return 2_000_001
        if node not in costs:
            active.add(node)
            cost = weights[node]
            for ref in refs[node]:
                cost += expanded(ref, depth + 1)
                if cost > 2_000_000:
                    break
            active.remove(node)
            costs[node] = cost
        return costs[node]

    return expanded(root, 0) <= 2_000_000


def _iter_font_face_blocks(text: str):
    """Yield CSS ``@font-face { ... }`` bodies in linear time."""
    low = text.lower()
    marker = "@font-face"
    pos = 0
    length = len(low)
    while pos < length:
        idx = low.find(marker, pos)
        if idx < 0:
            break
        cursor = idx + len(marker)
        while cursor < length and low[cursor].isspace():
            cursor += 1
        if cursor >= length or low[cursor] != "{":
            pos = idx + len(marker)
            continue
        end = low.find("}", cursor + 1)
        if end < 0:
            break
        body = text[cursor + 1 : end]
        if body:
            yield body
        pos = end + 1


def _iter_css_urls(text: str):
    """Yield CSS ``url(...)`` argument substrings in linear time."""
    low = text.lower()
    pos = 0
    length = len(low)
    while pos < length:
        idx = low.find("url", pos)
        if idx < 0:
            break
        cursor = idx + 3
        while cursor < length and low[cursor].isspace():
            cursor += 1
        if cursor >= length or low[cursor] != "(":
            pos = idx + 3
            continue
        end = low.find(")", cursor + 1)
        if end < 0:
            break
        yield text[cursor + 1 : end]
        pos = end + 1


def _svg(data):
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("SVG exceeds preview byte limit")
    text = data.decode("utf-8-sig")
    # Scientific plotting programs commonly include a public SVG DTD. Discard
    # simple declarations entirely and reject internal subsets/entity definitions.
    text = re.sub(r"<!DOCTYPE\s+svg\b[^<>\[\]]*>", "", text, flags=re.I)
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", text, re.I):
        raise ValueError("SVG document declarations are unsupported")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError("Invalid SVG") from exc
    if root.tag.rsplit("}", 1)[-1] != "svg":
        raise ValueError("Expected an SVG root")
    dims = re.split(r"[\s,]+", root.get("viewBox", "").strip())
    w, h = _length(root.get("width", "")), _length(root.get("height", ""))
    if len(dims) == 4:
        vw, vh = map(float, dims[2:])
        if vw <= 0 or vh <= 0:
            raise ValueError("Invalid SVG viewBox")
        w, h = w or (vw * h / vh if h else vw), h or (vh * w / vw if w else vh)
    if w is None or h is None:
        raise ValueError("SVG lacks an absolute viewport or viewBox")
    out = _vector(w, h, "css_px", "sRGB")
    families = set()
    text_nodes = images = embedded_faces = external_faces = 0
    for count, node in enumerate(root.iter(), 1):
        if count > 20000:
            raise ValueError("SVG exceeds preview element limit")
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "text":
            text_nodes += 1
        if tag == "image":
            images += 1
        if tag == "style":
            for face in _iter_font_face_blocks(node.text or ""):
                urls = list(_iter_css_urls(face))
                embedded_faces += any(
                    u.strip(" \"'").lower().startswith("data:") for u in urls
                )
                external_faces += any(
                    not u.strip(" \"'").lower().startswith(("data:", "#")) for u in urls
                )
        style = node.get("style", "")
        font = node.get("font-family", "")
        if font:
            families.add(_URL.sub("", font[:100]))
        for value in re.findall(
            r"(?:^|[;{])\s*font-family\s*:\s*([^;}]+)",
            style if tag != "style" else (node.text or ""),
            re.I,
        ):
            families.add(_URL.sub("", value.strip()[:100]))
    out["fonts"] = dict(
        status="text_present" if text_nodes else "no_live_text",
        families=sorted(families)[:64],
        text_elements=text_nodes,
        embedding="declared_inline"
        if embedded_faces
        else ("not_verified" if text_nodes else "not_applicable"),
        inline_font_faces=embedded_faces,
        external_font_faces=external_faces,
    )
    out["embedded_images"] = images
    if _renderable_svg(root):
        try:
            from cairosvg.surface import PNGSurface
            from PIL import Image
        except ImportError:
            return out

        def no_fetch(*args, **kwargs):
            raise ValueError("External SVG resource unsupported")

        scale = 512 / max(w, h)
        rw, rh = max(1, round(w * scale)), max(1, round(h * scale))
        try:
            png = PNGSurface.convert(
                bytestring=ET.tostring(root),
                output_width=rw,
                output_height=rh,
                url_fetcher=no_fetch,
            )
            with Image.open(io.BytesIO(png), formats=["PNG"]) as img:
                _sampled_bounds(out, img)
        except (ValueError, OSError, RuntimeError, ArithmeticError):
            pass
    return out


def _pdf_page(reader):
    # Descend the first-page path directly. Iterating reader.pages can flatten
    # every page and allocate in proportion to untrusted page counts.
    node = reader.trailer["/Root"]["/Pages"]
    inherited = {}
    for _ in range(64):
        for k in ("/Resources", "/MediaBox", "/CropBox", "/Rotate"):
            if k in node:
                inherited[k] = node[k]
        if node.get("/Type") == "/Page":
            return node, inherited
        kids = node.get("/Kids")
        if not kids:
            break
        node = kids[0].get_object()
    raise ValueError("Invalid or excessively deep PDF page tree")


def _pdf_fonts(resources):
    fonts = []
    queue = [resources]
    visited = set()
    inspected = 0
    while queue:
        res = queue.pop()
        if id(res) in visited:
            continue
        visited.add(id(res))
        if len(visited) > 128:
            raise ValueError("PDF resource limit exceeded")
        font_refs = res["/Font"].values() if "/Font" in res else ()
        for ref in font_refs:
            inspected += 1
            if inspected > 256:
                raise ValueError("PDF font limit exceeded")
            font = ref.get_object()
            parts = font["/DescendantFonts"] if "/DescendantFonts" in font else [font]
            if len(parts) > 8:
                raise ValueError("Invalid or excessive PDF descendant fonts")
            embedded = bool(parts)
            for part in parts:
                part = part.get_object()
                descriptor = part.get("/FontDescriptor")
                descriptor = descriptor.get_object() if descriptor else {}
                embedded &= part.get("/Subtype") == "/Type3" or any(
                    k in descriptor for k in ("/FontFile", "/FontFile2", "/FontFile3")
                )
            fonts.append(
                dict(
                    name=_URL.sub("", str(font.get("/BaseFont", "")).lstrip("/")[:128]),
                    embedded=embedded,
                )
            )
        objects = res.get("/XObject")
        if objects:
            for ref in objects.get_object().values():
                inspected += 1
                if inspected > 256:
                    raise ValueError("PDF resource limit exceeded")
                obj = ref.get_object()
                if obj.get("/Subtype") == "/Form" and obj.get("/Resources"):
                    queue.append(obj["/Resources"])
    return dict(
        status="checked" if fonts else "no_font_resources",
        items=fonts,
        unembedded=[item["name"] for item in fonts if not item["embedded"]],
    )


def _sampled_bounds(out, img):
    box = _raster_bounds(img)
    sx, sy = out["width"] / img.width, out["height"] / img.height
    bounds = [box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy] if box else None
    _set_bounds(out, bounds, "sampled_vector_ink")


def _boxed_pdf_bounds(out, data):
    """Render stdin with local Poppler on Linux, with no workspace or network."""
    sandbox, limits = shutil.which("bwrap"), shutil.which("prlimit")
    renderer = "/usr/bin/pdftoppm"
    if not (sandbox and limits and Path(renderer).is_file()):
        return
    try:
        from PIL import Image
    except ImportError:
        return
    argv = [
        limits,
        "--as=536870912",
        "--cpu=5",
        "--",
        sandbox,
        "--unshare-all",
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    for system in (
        "/usr/lib",
        "/lib",
        "/lib64",
        "/usr/share/poppler",
        "/usr/share/fonts",
        "/etc/fonts",
        renderer,
    ):
        if Path(system).exists():
            argv.extend(("--ro-bind", system, system))
    argv.extend(
        (
            renderer,
            "-f",
            "1",
            "-l",
            "1",
            "-singlefile",
            "-cropbox",
            "-scale-to",
            "512",
            "-png",
            "-",
        )
    )
    try:
        result = subprocess.run(
            argv,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=8,
            check=True,
        )
        with Image.open(io.BytesIO(result.stdout), formats=["PNG"]) as img:
            if max(img.size) <= 513:
                _sampled_bounds(out, img)
    except (subprocess.SubprocessError, OSError, ValueError):
        return


def _pdf(data):
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("PDF preflight requires pypdf") from exc
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
    except Exception as exc:
        raise ValueError("Invalid PDF") from exc
    if reader.is_encrypted:
        raise ValueError("Encrypted PDF")
    try:
        page, attrs = _pdf_page(reader)
        x0, y0, x1, y1 = map(float, attrs.get("/CropBox") or attrs["/MediaBox"])
        fonts = _pdf_fonts(attrs.get("/Resources", {}))
    except Exception as exc:
        raise ValueError("Invalid or excessive PDF page resources") from exc
    unit = float(page.get("/UserUnit", 1))
    w, h = (x1 - x0) * unit, (y1 - y0) * unit
    if int(attrs.get("/Rotate", 0)) % 180:
        w, h = h, w
    out = _vector(w, h, "pt", "document_defined")
    out["fonts"] = fonts
    out["page"] = 1
    # Measure actual ink only when a local, memory-backed PDF rasterizer is
    # present. A declared page CropBox alone does not measure white margins.
    try:
        import pypdfium2 as pdfium
    except ImportError:
        out["crop_method"] = "unavailable_pdf_rasterizer"
        _boxed_pdf_bounds(out, data)
        return out
    with pdfium.PdfDocument(data) as doc:
        pdf_page = doc[0]
        try:
            sizes = pdf_page.get_size()
            if not all(math.isfinite(v) and v > 0 for v in sizes):
                raise ValueError("Invalid PDF render size")
            bitmap = pdf_page.render(scale=512 / max(sizes))
            try:
                _sampled_bounds(out, bitmap.to_pil())
            finally:
                bitmap.close()
        finally:
            pdf_page.close()
    return out


def inspect_figure(path, *, filename=None):
    suffix = Path(filename or path).suffix.lower()
    rasters = {
        ".png": "PNG",
        ".jpg": "JPEG",
        ".jpeg": "JPEG",
        ".webp": "WEBP",
    }
    if suffix not in rasters and suffix not in {".pdf", ".svg"}:
        raise ValueError("Unsupported figure format")
    with Path(path).open("rb") as handle:
        data = handle.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise ValueError("Figure exceeds preview byte limit")
    if suffix in rasters:
        return _raster(data, rasters[suffix])
    if suffix == ".svg":
        return _svg(data)
    return _pdf(data)
