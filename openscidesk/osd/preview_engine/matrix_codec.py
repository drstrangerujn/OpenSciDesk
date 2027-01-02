"""Compact columnar point encoding."""

from __future__ import annotations

import math
import numbers
from collections.abc import Sequence
from typing import Any

__all__ = ["encode_columnar_points"]


def _to_number(value: Any) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, (str, bytes)):
        text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
        text = text.strip()
        if not text:
            return None
        try:
            f = float(text)
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    return None


def _is_numeric_like(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, numbers.Real):
        return True
    if isinstance(value, str):
        t = value.strip()
        if not t:
            return True
        try:
            float(t)
        except ValueError:
            return False
        return True
    return False


def _coord(value: Any) -> float | None:
    n = _to_number(value)
    return None if n is None else float(n)


def encode_columnar_points(
    xs: Sequence[float],
    ys: Sequence[float],
    color_values: Sequence[Any] | None = None,
    *,
    numeric: bool | None = None,
) -> dict[str, Any]:
    """Encode points column-wise (JSON-safe: non-finite numbers become None)."""
    n = len(xs)
    if len(ys) != n:
        raise ValueError(f"xs and ys must have equal length ({n} != {len(ys)})")
    if color_values is not None and len(color_values) != n:
        raise ValueError(
            f"color_values must match point count ({len(color_values)} != {n})"
        )

    out: dict[str, Any] = {
        "format": "columnar_v1",
        "count": n,
        "x": [_coord(v) for v in xs],
        "y": [_coord(v) for v in ys],
    }
    if color_values is None:
        return out

    if numeric is None:
        present = [v for v in color_values if v is not None]
        numeric = (
            bool(present)
            and all(_is_numeric_like(v) for v in present)
            and any(
                _to_number(v) is not None
                or (isinstance(v, float) and not math.isfinite(v))
                for v in present
            )
        )

    if numeric:
        out["color_mode"] = "numeric"
        out["color_values"] = [_to_number(v) for v in color_values]
        return out

    categories: list[str] = []
    lookup: dict[str, int] = {}
    codes: list[int] = []
    for v in color_values:
        if v is None:
            codes.append(-1)
            continue
        label = v if isinstance(v, str) else str(v)
        if not label.strip():
            codes.append(-1)
            continue
        code = lookup.get(label)
        if code is None:
            code = lookup[label] = len(categories)
            categories.append(label)
        codes.append(code)
    out["color_mode"] = "categorical"
    out["categories"] = categories
    out["color_codes"] = codes
    return out
