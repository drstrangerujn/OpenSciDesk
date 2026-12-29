"""A pinned 16-bit figure reaches the model with its picture in it.

Microscopy and blot images are usually 16-bit grayscale. The copy with the
numbered pins turned every pixel above 255 white, so the model was asked about
a blank image.
"""

from __future__ import annotations

import base64
import io

import pytest

from openai4s.server.gateway import _figure_with_pins

Image = pytest.importorskip("PIL.Image")

PIN = {"number": 1, "rel_x": 0.9, "rel_y": 0.9}


def _pinned(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    data, mime = _figure_with_pins(buffer.getvalue(), [PIN])
    assert mime == "image/png"
    return Image.open(io.BytesIO(base64.b64decode(data)))


@pytest.mark.parametrize("value, shown", [(0, 0), (257 * 40, 40), (65535, 255)])
def test_16_bit_gray_levels_are_scaled(value, shown):
    image = Image.new("I;16", (200, 200), value)
    assert _pinned(image).getpixel((20, 20)) == (shown,) * 3


@pytest.mark.parametrize("mode, color", [("L", 90), ("RGB", (10, 20, 30))])
def test_8_bit_pictures_are_unchanged(mode, color):
    expected = color if mode == "RGB" else (color,) * 3
    image = Image.new(mode, (200, 200), color)
    assert _pinned(image).getpixel((20, 20)) == expected


def test_the_pin_is_drawn():
    colors = {
        color for _, color in _pinned(Image.new("I;16", (200, 200), 0)).getcolors()
    }
    assert (214, 40, 40) in colors
