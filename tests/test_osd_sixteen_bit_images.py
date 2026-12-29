"""16-bit grayscale images, as microscopes and gel scanners save them."""

from __future__ import annotations

import io
import random

import pytest

Image = pytest.importorskip("PIL.Image")

from openai4s.server.gateway import _build_image_thumbnail  # noqa: E402
from openscidesk.preview.figures import inspect_figure  # noqa: E402

WIDTH, HEIGHT = 400, 300


def _save(values, file_format: str) -> bytes:
    pixels = b"".join(value.to_bytes(2, "little") for value in values)
    image = Image.frombytes("I;16", (WIDTH, HEIGHT), pixels)
    out = io.BytesIO()
    image.save(out, file_format)
    return out.getvalue()


@pytest.mark.parametrize("file_format", ["PNG", "TIFF"])
def test_a_thumbnail_keeps_the_gray_levels(file_format) -> None:
    # Four vertical bands, with a little noise so the original is not tiny.
    levels = [0, 20_000, 40_000, 65_000]
    noise = random.Random(1)
    data = _save(
        (
            levels[x * 4 // WIDTH] + noise.randrange(500)
            for _y in range(HEIGHT)
            for x in range(WIDTH)
        ),
        file_format,
    )
    body, _ctype = _build_image_thumbnail(data, None, len(data), 100)
    thumb = Image.open(io.BytesIO(body)).convert("L")
    found = [thumb.getpixel((12 + 25 * band, 37)) for band in range(4)]
    for value, level in zip(found, levels):
        assert abs(value - level / 65_535 * 255) < 8, (found, levels)


def test_gray_ink_counts_for_the_figure_bounds(tmp_path) -> None:
    def ink(x: int, y: int) -> bool:
        return 150 <= x < 250 and 100 <= y < 200

    path = tmp_path / "gel.png"
    path.write_bytes(
        _save(
            (30_000 if ink(x, y) else 65_535 for y in range(HEIGHT) for x in range(WIDTH)),
            "PNG",
        )
    )
    report = inspect_figure(path)
    assert report["crop_bbox"] == [150, 100, 100, 100]
    assert report["color_mode"].startswith("I")


def test_eight_bit_images_are_unchanged(tmp_path) -> None:
    image = Image.new("L", (WIDTH, HEIGHT), 255)
    image.paste(200, (10, 20, 60, 90))
    path = tmp_path / "plain.png"
    image.save(path)
    assert inspect_figure(path)["crop_bbox"] == [10, 20, 50, 70]
