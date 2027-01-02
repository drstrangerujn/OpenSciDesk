"""The inspector offers Data Health only for files the server can check."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from openscidesk.preview.data_health import inspect_data_health

_INSPECTOR = (
    Path(__file__).resolve().parents[1]
    / "frontend/src/features/osd/OsdInspector.tsx"
)


def _offered() -> list[str]:
    source = _INSPECTOR.read_text(encoding="utf-8")
    match = re.search(r"DATA_HEALTH_EXT = /\\\.\(([a-z0-9|]+)\)\$/i", source)
    assert match, "DATA_HEALTH_EXT is no longer a plain list of extensions"
    return match[1].split("|")


@pytest.mark.parametrize("extension", _offered())
def test_offered_file_types_are_supported(tmp_path, extension) -> None:
    path = tmp_path / f"cohort.{extension}"
    path.write_bytes(b"a,b\n1,2\n")
    try:
        kind = inspect_data_health(path)["kind"]
    except ValueError as exc:  # Not a real workbook, but the type must still be recognised.
        msg = str(exc).lower()
        assert "unsupported" not in msg and "unknown" not in msg, (
            f"unexpected unsupported-format ValueError for .{extension}: {exc}"
        )
        return
    assert kind != "unknown"


def test_the_common_types_are_still_offered() -> None:
    assert {"csv", "tsv", "xlsx", "pdf", "bib"} <= set(_offered())
