"""Materialized-table LRU with a query (filter+sort) result cache.

Preserves leading-zero identifier strings such as ``"007"`` as strings rather
than coercing them to integers (O21 §2.4 #13).
"""

from __future__ import annotations

import math
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = ["MAX_PAGE_LIMIT", "TableMaterializationCache"]

MAX_PAGE_LIMIT = 500

_INT_RE = re.compile(r"^[+-]?\d+$")
_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")

CacheKey = tuple[Any, ...]


def _has_leading_zero_id(text: str) -> bool:
    """Return True for identifier-like leading-zero strings such as '007' or '0123'."""
    unsigned = text[1:] if text and text[0] in "+-" else text
    return len(unsigned) > 1 and unsigned[0] == "0" and unsigned[1].isdigit()


def _parse_number(text: str) -> float | None:
    t = text.strip()
    if not _NUM_RE.match(t):
        return None
    try:
        value = float(t)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _infer_type(cells: Sequence[str]) -> str:
    seen = False
    all_int = True
    for raw in cells:
        t = raw.strip()
        if not t:
            continue
        seen = True
        # Preserve leading-zero IDs (e.g. "007", "00123") as strings (O21 §2.4 #13).
        if _has_leading_zero_id(t):
            return "string"
        if all_int and _INT_RE.match(t):
            continue
        all_int = False
        if _NUM_RE.match(t) is None or _parse_number(t) is None:
            return "string"
    if not seen:
        return "string"
    return "integer" if all_int else "number"


def _coerce(raw: str, col_type: str) -> Any:
    if col_type == "string":
        return raw
    t = raw.strip()
    if not t:
        return None
    if col_type == "integer":
        return int(t)
    return float(t)


def _unique_headers(header: Sequence[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for i, name in enumerate(header):
        base = ("" if name is None else str(name)).strip() or f"column_{i + 1}"
        candidate, n = base, 2
        while candidate in seen:
            candidate = f"{base}_{n}"
            n += 1
        seen.add(candidate)
        out.append(candidate)
    return out


@dataclass(eq=False)
class _Table:
    columns: list[str]
    column_types: list[str]
    rows: list[tuple[Any, ...]]
    nbytes: int
    index: dict[str, int] = field(default_factory=dict)


def _materialize(raw_rows: Sequence[Sequence[Any]]) -> _Table:
    raw = list(raw_rows)
    if not raw:
        return _Table([], [], [], 64)
    columns = _unique_headers(raw[0])
    width = len(columns)
    body: list[list[str]] = []
    nbytes = 64 + sum(len(c) + 49 for c in columns)
    for r in raw[1:]:
        cells = ["" if v is None else str(v) for v in list(r)[:width]]
        if len(cells) < width:
            cells.extend([""] * (width - len(cells)))
        body.append(cells)
        nbytes += 56 + 8 * width + sum(len(c) + 41 for c in cells)
    types = [_infer_type([row[j] for row in body]) for j in range(width)]
    rows = [tuple(_coerce(row[j], types[j]) for j in range(width)) for row in body]
    return _Table(columns, types, rows, nbytes, {c: i for i, c in enumerate(columns)})


class TableMaterializationCache:
    """Caches parsed tables and filtered/sorted row orders."""

    def __init__(
        self,
        max_entries: int = 32,
        max_bytes: int = 64 << 20,
        query_cache_entries: int = 128,
    ) -> None:
        if max_entries < 1 or max_bytes < 1 or query_cache_entries < 0:
            raise ValueError("invalid cache bounds")
        self.max_entries = int(max_entries)
        self.max_bytes = int(max_bytes)
        self.query_cache_entries = int(query_cache_entries)
        self._lock = threading.Lock()
        self._tables: OrderedDict[CacheKey, _Table] = OrderedDict()
        self._queries: OrderedDict[tuple[Any, ...], tuple[_Table, Sequence[int]]] = (
            OrderedDict()
        )
        self._key_locks: dict[CacheKey, threading.Lock] = {}
        self._parsed: OrderedDict[CacheKey, tuple[Any, int]] = OrderedDict()
        self._parsed_bytes = 0
        self._bytes = 0
        self._table_hits = 0
        self._table_misses = 0
        self._loads = 0
        self._query_hits = 0
        self._query_misses = 0
        self._evictions = 0

    def query_page(
        self,
        cache_key: tuple[str, str],
        loader: Callable[[], Sequence[Sequence[str]]],
        *,
        sort: str = "",
        descending: bool = False,
        filters: Mapping[str, str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        key = tuple(cache_key)
        table = self._get_table(key, loader)
        canon = self._canonical_filters(table, filters)
        sort_col = sort if sort and sort in table.index else ""
        desc = bool(descending) if sort_col else False

        qkey = (key, sort_col, desc, canon)
        order = self._lookup_query(qkey, table)
        if order is None:
            order = self._compute_order(table, sort_col, desc, canon)
            self._store_query(qkey, table, order)

        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        try:
            limit = min(MAX_PAGE_LIMIT, max(1, int(limit)))
        except (TypeError, ValueError):
            limit = 50
        rows = [list(table.rows[i]) for i in order[offset : offset + limit]]
        return {
            "columns": list(table.columns),
            "column_types": list(table.column_types),
            "rows": rows,
            "total_rows": len(order),
            "offset": offset,
            "limit": limit,
            "sorted_by": sort_col,
            "descending": desc,
            "filters": dict(canon),
        }

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "tables": len(self._tables),
                "bytes": self._bytes,
                "table_hits": self._table_hits,
                "table_misses": self._table_misses,
                "loads": self._loads,
                "queries": len(self._queries),
                "query_hits": self._query_hits,
                "query_misses": self._query_misses,
                "evictions": self._evictions,
                "max_entries": self.max_entries,
                "max_bytes": self.max_bytes,
            }

    def clear(self) -> None:
        with self._lock:
            self._tables.clear()
            self._queries.clear()
            self._parsed.clear()
            self._bytes = 0
            self._parsed_bytes = 0

    def parsed_entry(
        self,
        cache_key: CacheKey,
        loader: Callable[[], Any],
        *,
        measure: Callable[[Any], int],
        largest: int | None = None,
    ) -> Any:
        key = tuple(cache_key)
        with self._lock:
            entry = self._parsed.get(key)
            if entry is not None:
                self._parsed.move_to_end(key)
                return entry[0]
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                entry = self._parsed.get(key)
                if entry is not None:
                    self._parsed.move_to_end(key)
                    return entry[0]
            try:
                value = loader()
                size = max(64, int(measure(value)))
            finally:
                with self._lock:
                    if self._key_locks.get(key) is key_lock:
                        del self._key_locks[key]
            with self._lock:
                if size > (self.max_bytes // 4 if largest is None else largest):
                    return value
                self._parsed[key] = (value, size)
                self._parsed_bytes += size
                while self._parsed and (
                    len(self._parsed) > self.max_entries
                    or self._parsed_bytes > self.max_bytes
                ):
                    _, (_, victim_size) = self._parsed.popitem(last=False)
                    self._parsed_bytes -= victim_size
                    self._evictions += 1
            return value

    def _get_table(self, cache_key: CacheKey, loader: Callable[[], Any]) -> _Table:
        with self._lock:
            table = self._tables.get(cache_key)
            if table is not None:
                self._tables.move_to_end(cache_key)
                self._table_hits += 1
                return table
            key_lock = self._key_locks.setdefault(cache_key, threading.Lock())
        with key_lock:
            with self._lock:
                table = self._tables.get(cache_key)
                if table is not None:
                    self._tables.move_to_end(cache_key)
                    self._table_hits += 1
                    return table
                self._table_misses += 1
            try:
                table = _materialize(loader())
            finally:
                with self._lock:
                    if self._key_locks.get(cache_key) is key_lock:
                        del self._key_locks[cache_key]
            with self._lock:
                self._loads += 1
                if table.nbytes <= self.max_bytes:
                    self._tables[cache_key] = table
                    self._bytes += table.nbytes
                    while (
                        len(self._tables) > self.max_entries
                        or self._bytes > self.max_bytes
                    ):
                        victim_key, victim = self._tables.popitem(last=False)
                        self._bytes -= victim.nbytes
                        self._evictions += 1
                        self._purge_queries(victim_key)
            return table

    def _purge_queries(self, cache_key: CacheKey) -> None:
        for qk in [qk for qk in self._queries if qk[0] == cache_key]:
            del self._queries[qk]

    def _lookup_query(
        self, qkey: tuple[Any, ...], table: _Table
    ) -> Sequence[int] | None:
        with self._lock:
            entry = self._queries.get(qkey)
            if entry is not None and entry[0] is table:
                self._queries.move_to_end(qkey)
                self._query_hits += 1
                return entry[1]
            if entry is not None:
                del self._queries[qkey]
            self._query_misses += 1
            return None

    def _store_query(
        self, qkey: tuple[Any, ...], table: _Table, order: Sequence[int]
    ) -> None:
        if self.query_cache_entries == 0:
            return
        with self._lock:
            if self._tables.get(qkey[0]) is not table:
                return
            self._queries[qkey] = (table, order)
            self._queries.move_to_end(qkey)
            while len(self._queries) > self.query_cache_entries:
                self._queries.popitem(last=False)

    @staticmethod
    def _canonical_filters(
        table: _Table, filters: Mapping[str, str] | None
    ) -> tuple[tuple[str, str], ...]:
        if not filters:
            return ()
        out = []
        for col, value in filters.items():
            if col not in table.index or value is None:
                continue
            v = str(value).strip()
            if v:
                out.append((col, v))
        return tuple(sorted(out))

    @staticmethod
    def _compute_order(
        table: _Table,
        sort_col: str,
        desc: bool,
        canon: tuple[tuple[str, str], ...],
    ) -> Sequence[int]:
        n = len(table.rows)
        if not canon and not sort_col:
            return range(n)

        predicates: list[Callable[[tuple[Any, ...]], bool]] = []
        for col, value in canon:
            j = table.index[col]
            if table.column_types[j] == "string":
                needle = value.casefold()
                predicates.append(
                    lambda row, j=j, needle=needle: needle in row[j].casefold()
                )
            else:
                target = _parse_number(value)
                if target is None:
                    return ()
                predicates.append(
                    lambda row, j=j, target=target: row[j] is not None
                    and row[j] == target
                )
        rows = table.rows
        if predicates:
            idx = [i for i in range(n) if all(p(rows[i]) for p in predicates)]
        else:
            idx = list(range(n))

        if sort_col:
            j = table.index[sort_col]
            present = [i for i in idx if rows[i][j] is not None and rows[i][j] != ""]
            missing = [i for i in idx if rows[i][j] is None or rows[i][j] == ""]
            if table.column_types[j] == "string":
                present.sort(
                    key=lambda i: (rows[i][j].casefold(), rows[i][j]),
                    reverse=desc,
                )
            else:
                present.sort(key=lambda i: rows[i][j], reverse=desc)
            idx = present + missing
        return tuple(idx)
