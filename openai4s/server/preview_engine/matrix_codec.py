"""Deterministic point sampling and compact columnar point encoding."""
from __future__ import annotations

import math
import numbers
import random
import threading
from collections import OrderedDict
from typing import Any, Sequence

__all__ = ["SampleIndexCache", "encode_columnar_points"]


class SampleIndexCache:
    """LRU of sorted sampled point indices.

    Keyed by ``(version_id, total_points, max_points, seed)`` so re-rendering
    with a different colour column reuses exactly the same sample.

    ``seed == 0`` selects evenly strided sampling; any other seed selects a
    deterministic ``random.Random(seed)`` sample.
    """

    def __init__(self, max_entries: int = 64) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be >= 1")
        self.max_entries = int(max_entries)
        self._data: OrderedDict[tuple, tuple[int, ...]] = OrderedDict()
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

    def get(
        self, version_id: str, total_points: int, max_points: int, seed: int = 0
    ) -> tuple[int, ...]:
        total_points, max_points, seed = int(total_points), int(max_points), int(seed)
        if total_points < 0 or max_points < 0:
            raise ValueError("total_points and max_points must be >= 0")
        key = (str(version_id), total_points, max_points, seed)
        with self._lock:
            cached = self._data.get(key)
            if cached is not None:
                self._data.move_to_end(key)
                self._hits += 1
                return cached
            self._misses += 1
        indices = self._sample(total_points, max_points, seed)
        with self._lock:
            existing = self._data.get(key)
            if existing is not None:  # another thread raced us; keep one copy
                return existing
            self._data[key] = indices
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)
        return indices

    indices = get  # readable alias

    @staticmethod
    def _sample(total: int, k: int, seed: int) -> tuple[int, ...]:
        if total <= k:
            return tuple(range(total))
        if k == 0:
            return ()
        if seed == 0:
            return tuple((i * total) // k for i in range(k))
        return tuple(sorted(random.Random(seed).sample(range(total), k)))

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._data),
                "hits": self._hits,
                "misses": self._misses,
                "max_entries": self.max_entries,
            }

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


def _to_number(value: Any) -> float | int | None:
    """Finite number or None. Accepts real numbers and numeric strings."""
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
            return True  # blank is "missing", not evidence of categorical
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
        raise ValueError("xs and ys must have equal length (%d != %d)" % (n, len(ys)))
    if color_values is not None and len(color_values) != n:
        raise ValueError(
            "color_values must match point count (%d != %d)" % (len(color_values), n)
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
        numeric = bool(present) and all(_is_numeric_like(v) for v in present) and any(
            _to_number(v) is not None or (isinstance(v, float) and not math.isfinite(v))
            for v in present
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
