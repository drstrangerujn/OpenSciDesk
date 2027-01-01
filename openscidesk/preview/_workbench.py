"""Minimal vendored table workbench helpers for ``openscidesk.preview.tabular``."""

from __future__ import annotations

import marshal
import os
import re
import threading
from array import array
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from openscidesk.osd.errors import WorkbenchError

MAX_WORKBENCH_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_WORKBENCH_TABLE_COLUMNS = 256
MAX_WORKBENCH_PARQUET_DECODED_BYTES = 64 * 1024 * 1024
MAX_CACHED_TABLE_BYTES = 32 << 20

_INTEGER_CELL = re.compile(r"[+-]?\d+")
_NUMBER_CELL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_MAX_ROW_ORDERS = 4


def _artifact_too_large(message: str) -> WorkbenchError:
    return WorkbenchError(413, message, "artifact_too_large")


def _bounded_snapshot_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read one snapshot without materializing past the configured byte cap."""
    limit = MAX_WORKBENCH_ARTIFACT_BYTES if max_bytes is None else max_bytes
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > limit:
            raise _artifact_too_large(
                f"artifact exceeds the {limit}-byte workbench limit"
            )
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise _artifact_too_large(f"artifact exceeds the {limit}-byte workbench limit")
    return data


def infer_column_type(values: Sequence[str]) -> str:
    nonempty = [text for text in [item.strip() for item in values] if text]
    if not nonempty:
        return "text"
    if all(map(_INTEGER_CELL.fullmatch, nonempty)):
        return "integer"
    if all(map(_NUMBER_CELL.fullmatch, nonempty)):
        return "number"
    return "text"


def _coerce(value: str, kind: str) -> tuple[int, Any]:
    text = str(value)
    if kind == "integer":
        try:
            return (0, int(text))
        except ValueError:
            return (1, text.lower())
    if kind == "number":
        try:
            return (0, float(text))
        except ValueError:
            return (1, text.lower())
    return (0, text.lower())


def materialize_table(
    rows: Sequence[Sequence[str]],
    *,
    sort: str = "",
    descending: bool = False,
    filters: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    if not rows:
        return {
            "columns": [],
            "column_types": [],
            "rows": [],
            "total_rows": 0,
            "sorted_by": None,
            "descending": False,
            "filters": {},
        }
    header = [str(name or f"col_{index}") for index, name in enumerate(rows[0])]
    body = [
        (list(row) + [""] * max(0, len(header) - len(row)))[: len(header)]
        for row in rows[1:]
    ]
    types = [
        infer_column_type([row[index] if index < len(row) else "" for row in body])
        for index in range(len(header))
    ]
    filtered = body
    applied: dict[str, str] = {}
    for name, needle in dict(filters or {}).items():
        if name not in header or needle == "":
            continue
        index = header.index(name)
        applied[name] = str(needle)
        hay = str(needle).lower()
        kind = types[index]
        if kind in {"integer", "number"}:
            filtered = [
                row
                for row in filtered
                if str(row[index] if index < len(row) else "").strip()
                == str(needle).strip()
            ]
        else:
            filtered = [
                row
                for row in filtered
                if hay in str(row[index] if index < len(row) else "").lower()
            ]
    sort_name = sort if sort in header else None
    if sort_name:
        index = header.index(sort_name)
        kind = types[index]
        filtered = sorted(
            filtered,
            key=lambda row: _coerce(row[index] if index < len(row) else "", kind),
            reverse=bool(descending),
        )
    return {
        "columns": header,
        "column_types": types,
        "rows": filtered,
        "total_rows": len(filtered),
        "sorted_by": sort_name,
        "descending": bool(descending) if sort_name else False,
        "filters": applied,
    }


def query_table(
    rows: Sequence[Sequence[str]],
    *,
    sort: str = "",
    descending: bool = False,
    filters: Mapping[str, str] | None = None,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    if not rows:
        return {
            "columns": [],
            "column_types": [],
            "rows": [],
            "total_rows": 0,
            "offset": 0,
            "limit": limit,
            "sorted_by": None,
            "filters": {},
        }
    prepared = materialize_table(
        rows, sort=sort, descending=descending, filters=filters
    )
    start = max(0, int(offset))
    size = max(1, min(int(limit), 500))
    page = prepared["rows"][start : start + size]
    return {
        "columns": prepared["columns"],
        "column_types": prepared["column_types"],
        "rows": page,
        "total_rows": prepared["total_rows"],
        "offset": start,
        "limit": size,
        "sorted_by": prepared["sorted_by"],
        "descending": prepared["descending"],
        "filters": prepared["filters"],
    }


class PreparedTable:
    """Packed, cached tabular view supporting sorted and filtered page queries."""

    def __init__(self, rows: Sequence[Sequence[str]]) -> None:
        self.empty = not rows
        self.columns: list[str] = []
        self.column_types: list[str] = []
        self._count = 0
        self._block_rows = 1
        self._blocks: list[bytes] = []
        self._orders: OrderedDict[tuple, Sequence[int]] = OrderedDict()
        self._lock = threading.Lock()
        if self.empty:
            return
        self.columns = [
            str(name or f"col_{index}") for index, name in enumerate(rows[0])
        ]
        width = len(self.columns)
        self._count = len(rows) - 1
        self._block_rows = max(1, min(64, 512 // max(1, width)))
        columns: list[list[str]] = [[] for _ in range(width)]
        for start in range(1, len(rows), self._block_rows):
            block = [
                (list(row) + [""] * max(0, width - len(row)))[:width]
                for row in rows[start : start + self._block_rows]
            ]
            self._blocks.append(marshal.dumps(block))
            for values, cells in zip(columns, zip(*block)):
                values.extend(cells)
        self.column_types = [infer_column_type(values) for values in columns]

    @property
    def nbytes(self) -> int:
        return (
            1024
            + sum(len(block) + 48 for block in self._blocks)
            + sum(len(name) + 128 for name in self.columns)
            + 4 * self._count * _MAX_ROW_ORDERS
        )

    def query(
        self,
        *,
        sort: str = "",
        descending: bool = False,
        filters: Mapping[str, str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        if self.empty:
            return query_table(
                [], sort=sort, descending=descending, filters=filters, limit=limit
            )
        applied = self.applied_filters(filters)
        sort_name = sort if sort in self.columns else None
        backwards = bool(descending) if sort_name else False
        order = self._order(sort_name, backwards, applied)
        start = max(0, int(offset))
        size = max(1, min(int(limit), 500))
        return {
            "columns": list(self.columns),
            "column_types": list(self.column_types),
            "rows": self._pick(order[start : start + size]),
            "total_rows": len(order),
            "offset": start,
            "limit": size,
            "sorted_by": sort_name,
            "descending": backwards,
            "filters": applied,
        }

    def filtered(self, filters: Mapping[str, str] | None = None) -> dict[str, Any]:
        if self.empty:
            return materialize_table([])
        applied = self.applied_filters(filters)
        rows = self._pick(self._order(None, False, applied))
        return {
            "columns": list(self.columns),
            "column_types": list(self.column_types),
            "rows": rows,
            "total_rows": len(rows),
            "sorted_by": None,
            "descending": False,
            "filters": applied,
        }

    def applied_filters(self, filters: Mapping[str, str] | None) -> dict[str, str]:
        return {
            name: str(needle)
            for name, needle in dict(filters or {}).items()
            if name in self.columns and needle != ""
        }

    def _pick(self, order: Sequence[int]) -> list[list[str]]:
        opened: dict[int, list[list[str]]] = {}
        picked = []
        for row in order:
            at, inside = divmod(row, self._block_rows)
            block = opened.get(at)
            if block is None:
                block = opened[at] = marshal.loads(self._blocks[at])
            picked.append(block[inside])
        return picked

    def _column(self, name: str) -> list[str]:
        index = self.columns.index(name)
        return [
            row[index] for block in self._blocks for row in marshal.loads(block)
        ]

    def _order(
        self, sort_name: str | None, descending: bool, applied: Mapping[str, str]
    ) -> Sequence[int]:
        if sort_name is None and not applied:
            return range(self._count)
        key = (sort_name, descending, tuple(applied.items()))
        with self._lock:
            known = self._orders.get(key)
            if known is not None:
                self._orders.move_to_end(key)
                return known
        order: Sequence[int] = range(self._count)
        for name, needle in applied.items():
            cells = self._column(name)
            kind = self.column_types[self.columns.index(name)]
            if kind in {"integer", "number"}:
                wanted = needle.strip()
                order = [row for row in order if cells[row].strip() == wanted]
            else:
                hay = needle.lower()
                order = [row for row in order if hay in cells[row].lower()]
        if sort_name is not None:
            kind = self.column_types[self.columns.index(sort_name)]
            keys = [_coerce(cell, kind) for cell in self._column(sort_name)]
            order = sorted(order, key=keys.__getitem__, reverse=descending)
        order = array("I", order)
        with self._lock:
            self._orders[key] = order
            self._orders.move_to_end(key)
            while len(self._orders) > _MAX_ROW_ORDERS:
                self._orders.popitem(last=False)
        return order


__all__ = [
    "MAX_CACHED_TABLE_BYTES",
    "MAX_WORKBENCH_ARTIFACT_BYTES",
    "MAX_WORKBENCH_PARQUET_DECODED_BYTES",
    "MAX_WORKBENCH_TABLE_COLUMNS",
    "PreparedTable",
    "WorkbenchError",
    "_bounded_snapshot_bytes",
    "infer_column_type",
    "materialize_table",
    "query_table",
]
