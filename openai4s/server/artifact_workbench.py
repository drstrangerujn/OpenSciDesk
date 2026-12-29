"""Stage 9 Artifact workbench: tables, diffs, locators, and Ketcher.

The official workbench is opt-in through ``stage9_artifact_workbench``. Flag-off
behaviour is unchanged: Ketcher stays the historical placeholder, tables stay
client-capped, and annotations stay image pins.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import marshal
import math
import os
import re
import threading
from array import array
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from openai4s.server.preview_engine import (
    BoundedDiff,
    PreviewCache,
    PreviewKey,
    PreviewResult,
    TableMaterializationCache,
)

KETCHER_VERSION = "3.7.0"
KETCHER_VENDOR = Path(__file__).resolve().parent / "webui" / "vendor" / "ketcher"
_LOCATOR_FIELDS = {
    "docx": ("paragraph_index", "paragraph", "start", "end", "quote"),
    "table": (
        "sheet_id",
        "sheet",
        "row",
        "row_index",
        "col",
        "column",
        "column_index",
        "cell",
        "value",
    ),
    "mol3d": (
        "model",
        "chain",
        "residue",
        "resi",
        "resn",
        "atom",
        "icode",
        "altloc",
        "view",
    ),
    "matrix": (
        "embedding",
        "color",
        "color_by",
        "cluster",
        "category",
        "obs_column",
        "value",
        "x",
        "y",
    ),
}
ANNOTATION_KINDS = frozenset({"image", "pdf", "html", *_LOCATOR_FIELDS})
# A bracket atom ("[13CH3-]"), or one of the elements written without brackets.
_SMILES_ATOM = re.compile(
    r"\[[0-9]*([A-Z][a-z]?|[a-z]{1,2})[^\]]*\]|(Br|Cl|[BCNOPSFI]|[bcnops])"
)
_MAX_MOL_ATOMS = 2_000
# V2000's fixed-width field tops out at 999.  The permissive whitespace
# fallback supports larger historical files, but still needs a hard work bound
# before it enters the bond loop on untrusted HTTP content.
_MAX_MOL_BONDS = 20_000
_MAX_PDF_TEXT_CHARS = 20_000

# Workbench projections run inside the shared daemon.  Keep exact-version
# snapshots useful for moderate scientific results while preventing one team
# user from asking the daemon to materialize a 512 MiB upload.  Thirty-two MiB
# is four times the evidence adapter's general table budget; the lower diff cap
# accounts for difflib retaining both inputs plus its matching/output state.
MAX_WORKBENCH_ARTIFACT_BYTES = 32 * 1024 * 1024
MAX_WORKBENCH_DIFF_BYTES_PER_VERSION = 8 * 1024 * 1024
MAX_WORKBENCH_DIFF_LINES_PER_VERSION = 50_000
MAX_WORKBENCH_TABLE_ROWS = 250_000
MAX_WORKBENCH_TABLE_COLUMNS = 256
MAX_WORKBENCH_TABLE_CELLS = 2_000_000
MAX_WORKBENCH_PARQUET_ROW_GROUPS = 512
MAX_WORKBENCH_PARQUET_DECODED_BYTES = 64 * 1024 * 1024
MAX_WORKBENCH_HTML_ELEMENTS = 20_000
MAX_WORKBENCH_HTML_DEPTH = 256
MAX_WORKBENCH_HTML_OUTLINE_ELEMENTS = 200
_HTML_VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class WorkbenchError(Exception):
    def __init__(self, status: int, message: str, code: str = "workbench_error"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def _artifact_too_large(message: str) -> WorkbenchError:
    return WorkbenchError(413, message, "artifact_too_large")


def _bounded_snapshot_bytes(path: Path, *, max_bytes: int | None = None) -> bytes:
    """Read one immutable snapshot without ever materializing past the cap."""

    limit = MAX_WORKBENCH_ARTIFACT_BYTES if max_bytes is None else max_bytes
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > limit:
            raise _artifact_too_large(
                f"artifact exceeds the {limit}-byte workbench limit"
            )
        data = handle.read(limit + 1)
    if len(data) > limit:
        # Defend the read even if a legacy snapshot is replaced or grows after
        # fstat; a size precheck alone is not a materialization bound.
        raise _artifact_too_large(f"artifact exceeds the {limit}-byte workbench limit")
    return data


def _selected_sheet(sheet: str | None, filters: Mapping[str, str] | None) -> str | None:
    from openai4s.server.table_profile import TableSelection

    if sheet is None and isinstance(filters, TableSelection):
        return filters.sheet
    return sheet


def _table_payload(payload: dict[str, Any]) -> dict[str, Any]:
    from openscidesk.preview.budget import bounded_payload

    try:
        return bounded_payload(payload)
    except ValueError as exc:
        raise _artifact_too_large("table result exceeds the preview budget") from exc


def official_workbench_enabled(config: Any) -> bool:
    flags = getattr(config, "roadmap_features", None)
    return bool(
        flags is not None and getattr(flags, "stage9_artifact_workbench", False)
    )


def require_workbench(config: Any) -> None:
    if not official_workbench_enabled(config):
        raise WorkbenchError(
            403,
            "artifact workbench is disabled",
            "workbench_disabled",
        )


def parse_delimited(text: str, filename: str = "") -> list[list[str]]:
    sample = text[:4096]
    name = str(filename or "").lower()
    dialect = csv.excel_tab if name.endswith(".tsv") else csv.excel
    if "\t" in sample and sample.count("\t") > sample.count(","):
        dialect = csv.excel_tab
    reader = csv.reader(io.StringIO(text), dialect=dialect)
    rows: list[list[str]] = []
    cell_count = 0
    header_width = 0
    try:
        for row_index, raw_row in enumerate(reader):
            # row 0 is the header, so the public row budget describes data
            # rows rather than unexpectedly consuming one slot for metadata.
            if row_index > MAX_WORKBENCH_TABLE_ROWS:
                raise _artifact_too_large(
                    f"table exceeds {MAX_WORKBENCH_TABLE_ROWS} data rows"
                )
            row = list(raw_row)
            if len(row) > MAX_WORKBENCH_TABLE_COLUMNS:
                raise _artifact_too_large(
                    f"table exceeds {MAX_WORKBENCH_TABLE_COLUMNS} columns"
                )
            if row_index == 0:
                header_width = len(row)
            # query_table rectangularizes short rows to the header width.
            # Budget that real allocation, not only the sparse source cells.
            cell_count += len(row) if row_index == 0 else max(len(row), header_width)
            if cell_count > MAX_WORKBENCH_TABLE_CELLS:
                raise _artifact_too_large(
                    f"table exceeds {MAX_WORKBENCH_TABLE_CELLS} cells"
                )
            rows.append(row)
    except csv.Error as error:
        raise WorkbenchError(400, "invalid delimited table", "invalid_table") from error
    return rows


_INTEGER_CELL = re.compile(r"[+-]?\d+")
_NUMBER_CELL = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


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
    """Return one homogeneous, total ordering key for a typed column.

    Type inference deliberately ignores empty cells.  Returning a bare int or
    float for the populated rows and the original string for an empty/malformed
    cell therefore made Python 3 compare unlike values while sorting.  The
    leading discriminator keeps numeric and fallback keys in separate buckets;
    values within either bucket always share a comparable type.
    """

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
    """Filter and sort the full rectangular table. No pagination.

    Type inference, integer/number equality-after-trim, text substring
    (case-insensitive), and header-identical ``sort`` are the same rules
    ``query_table`` has always applied. Pagination clamps stay in
    ``query_table`` so the historical page contract cannot drift.
    """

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


#: Row orders kept per table: the last few combinations of sort and filters.
_MAX_ROW_ORDERS = 4


class PreparedTable:
    """One parsed table that answers ``query_table`` for page after page.

    ``query_table`` pads the whole table, infers the type of every column
    from every cell, filters and sorts it, and then returns up to 500 rows.
    Scrolling repeated all of that for each page. The rows of a cached parse
    never change, so header and types are worked out once here, and the order
    of the rows once per combination of sort and filters.

    Rows are packed in small blocks. That takes a fraction of the memory of
    lists of strings, and a page unpacks only the blocks it touches.
    """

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
        self.columns = [str(name or f"col_{index}") for index, name in enumerate(rows[0])]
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
        """Resident size, with room for the row orders still to come."""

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
        """The same answer as ``query_table`` for the rows given."""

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
        """The same answer as ``materialize_table`` without sorting."""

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
        """The filters that name a column and are not empty."""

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
        """Positions of the matching rows, in the order they are shown."""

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


def _metadata_int(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    return value


def _parquet_shape(parquet_file: Any) -> tuple[int, int]:
    """Prove a bounded Parquet decode from metadata before reading columns."""

    metadata = getattr(parquet_file, "metadata", None)
    rows = _metadata_int(getattr(metadata, "num_rows", None))
    columns = _metadata_int(getattr(metadata, "num_columns", None))
    row_groups = _metadata_int(getattr(metadata, "num_row_groups", None))
    if rows is None or columns is None or row_groups is None:
        raise WorkbenchError(415, "invalid parquet metadata", "invalid_parquet")
    if rows > MAX_WORKBENCH_TABLE_ROWS:
        raise _artifact_too_large(f"table exceeds {MAX_WORKBENCH_TABLE_ROWS} data rows")
    if columns > MAX_WORKBENCH_TABLE_COLUMNS:
        raise _artifact_too_large(
            f"table exceeds {MAX_WORKBENCH_TABLE_COLUMNS} columns"
        )
    if rows * columns > MAX_WORKBENCH_TABLE_CELLS:
        raise _artifact_too_large(f"table exceeds {MAX_WORKBENCH_TABLE_CELLS} cells")
    if row_groups > MAX_WORKBENCH_PARQUET_ROW_GROUPS:
        raise _artifact_too_large(
            f"parquet exceeds {MAX_WORKBENCH_PARQUET_ROW_GROUPS} row groups"
        )

    total_uncompressed = 0
    observed_columns = 0
    try:
        for row_group_index in range(row_groups):
            row_group = metadata.row_group(row_group_index)
            for column_index in range(columns):
                column = row_group.column(column_index)
                size = _metadata_int(getattr(column, "total_uncompressed_size", None))
                if size is None:
                    raise WorkbenchError(
                        415, "invalid parquet metadata", "invalid_parquet"
                    )
                observed_columns += 1
                total_uncompressed += size
                if total_uncompressed > MAX_WORKBENCH_PARQUET_DECODED_BYTES:
                    raise _artifact_too_large(
                        "parquet decoded size exceeds the "
                        f"{MAX_WORKBENCH_PARQUET_DECODED_BYTES}-byte workbench limit"
                    )
    except WorkbenchError:
        raise
    except Exception as error:  # malformed optional-engine metadata
        raise WorkbenchError(
            415, "invalid parquet metadata", "invalid_parquet"
        ) from error
    if observed_columns != row_groups * columns or (rows and total_uncompressed == 0):
        raise WorkbenchError(415, "invalid parquet metadata", "invalid_parquet")
    return rows, columns


def read_parquet_rows(path: Path) -> list[list[str]]:
    # Bound compressed bytes before importing an optional engine or asking it
    # to inspect metadata.  BytesIO pins that exact bounded snapshot throughout
    # the preflight and decode instead of reopening a mutable path.
    compressed = _bounded_snapshot_bytes(path)
    try:
        import pyarrow.parquet as parquet  # type: ignore[import-not-found]
    except ImportError as error:
        raise WorkbenchError(
            415,
            "parquet requires pyarrow from the science extra",
            "parquet_unavailable",
        ) from error
    try:
        parquet_file = parquet.ParquetFile(io.BytesIO(compressed))
        expected_rows, expected_columns = _parquet_shape(parquet_file)
        table = parquet_file.read()
    except WorkbenchError:
        raise
    except Exception as error:  # malformed optional-engine input
        raise WorkbenchError(415, "invalid parquet", "invalid_parquet") from error
    decoded_bytes = _metadata_int(getattr(table, "nbytes", None))
    if decoded_bytes is None:
        raise WorkbenchError(415, "invalid parquet size", "invalid_parquet")
    if decoded_bytes > MAX_WORKBENCH_PARQUET_DECODED_BYTES:
        # Dictionary/RLE metadata describes the encoded column pages, not
        # necessarily the buffers Arrow materializes. Keep the metadata
        # preflight above (so oversized input is refused before decode), and
        # verify the representation the optional engine actually produced too.
        raise _artifact_too_large(
            "parquet decoded table exceeds the "
            f"{MAX_WORKBENCH_PARQUET_DECODED_BYTES}-byte workbench limit"
        )
    header = [str(name) for name in table.column_names]
    if table.num_rows != expected_rows or len(header) != expected_columns:
        raise WorkbenchError(415, "invalid parquet shape", "invalid_parquet")
    projected_bytes = sum(len(value.encode("utf-8", "replace")) for value in header)
    if projected_bytes > MAX_WORKBENCH_PARQUET_DECODED_BYTES:
        raise _artifact_too_large(
            "parquet projected text exceeds the "
            f"{MAX_WORKBENCH_PARQUET_DECODED_BYTES}-byte workbench limit"
        )
    rows = [header]
    projected_rows = 0
    try:
        for batch in table.to_batches(max_chunksize=1024):
            batch_rows = _metadata_int(getattr(batch, "num_rows", None))
            if batch_rows is None:
                raise WorkbenchError(415, "invalid parquet batch", "invalid_parquet")
            columns = [batch.column(index) for index in range(expected_columns)]
            for row_index in range(batch_rows):
                projected_rows += 1
                if projected_rows > expected_rows:
                    raise WorkbenchError(
                        415, "invalid parquet shape", "invalid_parquet"
                    )
                row: list[str] = []
                for column in columns:
                    value = column[row_index].as_py()
                    rendered = "" if value is None else str(value)
                    projected_bytes += len(rendered.encode("utf-8", "replace"))
                    if projected_bytes > MAX_WORKBENCH_PARQUET_DECODED_BYTES:
                        # Convert one scalar at a time and check before retaining
                        # its row. ``batch.to_pylist()`` can expand one compact
                        # dictionary value into 1,024 large Python strings before
                        # a cumulative check gets a chance to reject it.
                        raise _artifact_too_large(
                            "parquet projected text exceeds the "
                            f"{MAX_WORKBENCH_PARQUET_DECODED_BYTES}-byte "
                            "workbench limit"
                        )
                    row.append(rendered)
                rows.append(row)
    except WorkbenchError:
        raise
    except Exception as error:  # malformed optional-engine projection
        raise WorkbenchError(415, "invalid parquet", "invalid_parquet") from error
    if projected_rows != expected_rows:
        raise WorkbenchError(415, "invalid parquet shape", "invalid_parquet")
    return rows


#: Rendered diffs use the prefix/suffix-trimmed O(n) renderer. The byte, line
#: and output caps sit above the historical guards (8 MiB / 50k lines per
#: version) so a diff that passed those guards is never summarised here; only
#: a NUL-bearing (binary) input falls back to the compact JSON summary.
_WORKBENCH_DIFF = BoundedDiff(
    max_bytes=MAX_WORKBENCH_DIFF_BYTES_PER_VERSION + (1 << 20),
    max_lines=MAX_WORKBENCH_DIFF_LINES_PER_VERSION,
    max_out=4 * MAX_WORKBENCH_DIFF_BYTES_PER_VERSION,
    context=3,
)
#: Bounded LRU of rendered workbench diff payloads, keyed by version pair.
_DIFF_CACHE = PreviewCache(max_entries=256, max_bytes=32 << 20)
#: Bounded cache of materialized workbench tables, keyed by
#: ``(f"ver:{version_id}", sheet selection, parse bounds)``.
WORKBENCH_TABLE_CACHE = TableMaterializationCache(
    max_entries=32, max_bytes=64 << 20, query_cache_entries=128
)
#: A packed table may take half of that cache: the cell and byte budgets above
#: admit few larger ones, and re-reading one for every page costs far more.
MAX_CACHED_TABLE_BYTES = 32 << 20


def _table_parse_bounds() -> tuple[int, ...]:
    """Bounds a cached parse was produced under.

    Tests (and operators) may retighten these caps between requests; a cached
    table parsed under different bounds is a different parse.
    """

    return (
        MAX_WORKBENCH_ARTIFACT_BYTES,
        MAX_WORKBENCH_TABLE_ROWS,
        MAX_WORKBENCH_TABLE_COLUMNS,
        MAX_WORKBENCH_TABLE_CELLS,
        MAX_WORKBENCH_PARQUET_ROW_GROUPS,
        MAX_WORKBENCH_PARQUET_DECODED_BYTES,
    )


def _table_entry_size(entry) -> int:
    """Rough resident size of one ``_table_rows`` result, packed or not."""

    _resolved, _name, rows, _checksum, _info = entry
    size = 256
    if isinstance(rows, PreparedTable):
        return size + rows.nbytes
    for row in rows:
        size += 56 + 8 * len(row)
        for cell in row:
            size += len(str(cell)) + 41
    return size


def unified_diff(old: str, new: str, *, from_label: str, to_label: str) -> str:
    def line_count(text: str) -> int:
        if not text:
            return 0
        separators = (
            text.count("\n")
            + text.count("\r")
            - text.count("\r\n")
            + sum(text.count(char) for char in "\v\f\x1c\x1d\x1e\x85\u2028\u2029")
        )
        terminators = (
            "\n",
            "\r",
            "\v",
            "\f",
            "\x1c",
            "\x1d",
            "\x1e",
            "\x85",
            "\u2028",
            "\u2029",
        )
        return separators + (0 if text.endswith(terminators) else 1)

    if (
        line_count(old) > MAX_WORKBENCH_DIFF_LINES_PER_VERSION
        or line_count(new) > MAX_WORKBENCH_DIFF_LINES_PER_VERSION
    ):
        raise _artifact_too_large(
            "diff input exceeds "
            f"{MAX_WORKBENCH_DIFF_LINES_PER_VERSION} lines per version"
        )
    payload, _content_type = _WORKBENCH_DIFF.unified(
        old.encode("utf-8", "replace"),
        new.encode("utf-8", "replace"),
        str(from_label),
        str(to_label),
    )
    if not payload:
        # Identical inputs render as an empty diff, exactly as difflib did.
        return ""
    return payload.decode("utf-8", "replace")


def parse_molfile(text: str) -> dict[str, Any] | None:
    first = str(text or "").split("$$$$", 1)[0]
    lines = first.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if len(lines) < 4 or "V3000" in (lines[3] or "").upper():
        return None
    counts = lines[3]
    try:
        atom_count = int(counts[0:3])
        bond_count = int(counts[3:6])
    except ValueError:
        pieces = counts.split()
        if len(pieces) < 2:
            return None
        try:
            atom_count, bond_count = int(pieces[0]), int(pieces[1])
        except ValueError:
            return None
    if not 1 <= atom_count <= _MAX_MOL_ATOMS:
        return None
    if not 0 <= bond_count <= _MAX_MOL_BONDS:
        return None
    atoms: list[dict[str, Any]] = []
    for index in range(atom_count):
        line = lines[4 + index] if 4 + index < len(lines) else ""
        pieces = line.split()
        element = (line[31:34].strip() if len(line) >= 34 else "") or (
            pieces[3] if len(pieces) > 3 else "C"
        )
        element = re.sub(r"[^A-Za-z]", "", element)[:3] or "C"
        atoms.append({"element": element})
    bonds: list[dict[str, Any]] = []
    for index in range(bond_count):
        line = (
            lines[4 + atom_count + index] if 4 + atom_count + index < len(lines) else ""
        )
        pieces = line.split()
        try:
            left = int(line[0:3] if len(line) >= 3 else pieces[0]) - 1
            right = int(line[3:6] if len(line) >= 6 else pieces[1]) - 1
            order = int(line[6:9] if len(line) >= 9 else pieces[2])
        except (ValueError, IndexError):
            continue
        if 0 <= left < len(atoms) and 0 <= right < len(atoms):
            bonds.append({"a": left, "b": right, "order": order})
    return {"atoms": atoms, "bonds": bonds, "title": (lines[0] or "Molecule").strip()}


def smiles_carbon_count(text: str) -> int:
    # Lower case is an aromatic atom: benzene is "c1ccccc1".
    return sum(1 for match in _SMILES_ATOM.findall(text) if "".join(match) in "Cc")


def _library_summary(count: int, first: dict[str, Any]) -> dict[str, Any]:
    """Atoms and bonds describe the file only when it holds one molecule."""

    if count <= 1:
        return first
    return {
        "format": first["format"],
        "molecule_count": count,
        "carbon_count": None,
        "bond_count": None,
        "atoms": [],
        "first_molecule": first,
    }


def structure_summary(content: str, filename: str = "") -> dict[str, Any]:
    name = str(filename or "").lower()
    if name.endswith((".smi", ".smiles")) or (
        "\n" not in content and re.search(r"[cC]\d*", content)
    ):
        lines = (line.strip() for line in content.splitlines())
        records = [line for line in lines if line and not line.startswith("#")]
        smiles = records[0].split()[0] if records else ""
        carbons = smiles_carbon_count(smiles)
        return _library_summary(
            len(records),
            {
                "format": "smiles",
                "smiles": smiles,
                "carbon_count": carbons,
                "bond_count": None,
                "atoms": [],
            },
        )
    parsed = parse_molfile(content)
    if parsed is None:
        raise WorkbenchError(400, "unrecognized structure file", "invalid_structure")
    carbons = sum(1 for atom in parsed["atoms"] if atom["element"].upper() == "C")
    records = [part for part in re.split(r"(?m)^\$\$\$\$.*$", content) if part.strip()]
    return _library_summary(
        len(records),
        {
            "format": "mol",
            "carbon_count": carbons,
            "bond_count": len(parsed["bonds"]),
            "atoms": parsed["atoms"],
            "bonds": parsed["bonds"],
            "title": parsed.get("title") or "",
        },
    )


def is_benzene(summary: Mapping[str, Any]) -> bool:
    if summary.get("format") == "smiles":
        compact = re.sub(r"\s+", "", str(summary.get("smiles") or ""))
        return compact in {"c1ccccc1", "C1=CC=CC=C1", "c1ccccc1"}
    if int(summary.get("carbon_count") or 0) != 6:
        return False
    bonds = list(summary.get("bonds") or [])
    if len(bonds) < 6:
        return False
    graph: dict[int, list[int]] = {}
    for bond in bonds:
        graph.setdefault(int(bond["a"]), []).append(int(bond["b"]))
        graph.setdefault(int(bond["b"]), []).append(int(bond["a"]))
    carbons = [
        index
        for index, atom in enumerate(summary.get("atoms") or [])
        if str(atom.get("element") or "").upper() == "C"
    ]
    return len(carbons) == 6 and all(
        len(graph.get(index, [])) >= 2 for index in carbons
    )


#: The characters a scan has to stop at. A compressed PDF is mostly stream
#: bytes, so nearly everything between them can be passed over in one step.
_PDF_LITERAL_STOP = re.compile(r"[\\()]")
_PDF_ARRAY_STOP = re.compile(r"[\](]")
_PDF_TEXT_START = re.compile(r"[(\[]")


def _pdf_literal(text: str, start: int) -> tuple[str, int] | None:
    """Read one balanced PDF literal string in linear time.

    PDF strings may contain escaped or nested parentheses.  Keeping this tiny
    scanner here is both more accurate and safer than asking a nested regular
    expression to backtrack over an attacker-controlled Artifact.
    """

    size = len(text)
    if start >= size or text[start] != "(":
        return None
    out: list[str] = []
    room = _MAX_PDF_TEXT_CHARS
    depth = 1
    index = start + 1
    escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
    while index < size:
        char = text[index]
        if char == ")":
            depth -= 1
            if depth == 0:
                return "".join(out), index + 1
        elif char == "(":
            depth += 1
        elif char == "\\":
            index += 1
            if index >= size:
                break
            char = text[index]
            if char == "\r":
                index += 1
                if index < size and text[index] == "\n":
                    index += 1
                continue
            if char == "\n":
                index += 1
                continue
            if char in "01234567":
                end = index + 1
                while end < min(index + 3, size) and text[end] in "01234567":
                    end += 1
                char = chr(int(text[index:end], 8) & 0xFF)
                index = end - 1
            else:
                char = escapes.get(char, char)
        else:
            # Ordinary text, up to the next character that means something.
            found = _PDF_LITERAL_STOP.search(text, index)
            if found is None:
                break
            end = found.start()
            if room > 0:
                out.append(text[index : min(end, index + room)])
                room -= end - index
            index = end
            continue
        if room > 0:
            out.append(char)
            room -= 1
        index += 1
    return None


def _pdf_space_end(text: str, start: int) -> int:
    index = start
    while index < len(text) and text[index] in " \t\r\n\f\x00":
        index += 1
    return index


def _pdf_operator_at(text: str, start: int, operator: str) -> bool:
    end = start + len(operator)
    if text[start:end] != operator:
        return False
    return end >= len(text) or text[end] in " \t\r\n\f\x00[]<>{}()/%"


def extract_pdf_text(data: bytes) -> list[dict[str, Any]]:
    if not data.startswith(b"%PDF"):
        raise WorkbenchError(415, "not a PDF", "not_pdf")
    decoded = data.decode("latin-1", "replace")
    chunks: list[str] = []
    captured = 0

    def append(value: str) -> None:
        nonlocal captured
        if not value.strip() or captured >= _MAX_PDF_TEXT_CHARS:
            return
        room = _MAX_PDF_TEXT_CHARS - captured - (1 if chunks else 0)
        if room <= 0:
            return
        value = value[:room]
        chunks.append(value)
        captured += len(value) + (1 if len(chunks) > 1 else 0)

    index = 0
    while index < len(decoded) and captured < _MAX_PDF_TEXT_CHARS:
        if decoded[index] == "(":
            literal = _pdf_literal(decoded, index)
            if literal is None:
                break
            value, end = literal
            operator = _pdf_space_end(decoded, end)
            if _pdf_operator_at(decoded, operator, "Tj"):
                append(value)
                index = operator + 2
            else:
                index = end
            continue
        if decoded[index] == "[":
            cursor = index + 1
            parts: list[str] = []
            parts_chars = 0
            closed = False
            while True:
                # Numeric kerning values and other non-string array tokens do
                # not contribute text, but they are legal between strings.
                token = _PDF_ARRAY_STOP.search(decoded, cursor)
                if token is None:
                    break
                cursor = token.start()
                if decoded[cursor] == "]":
                    closed = True
                    break
                literal = _pdf_literal(decoded, cursor)
                if literal is None:
                    break
                value, cursor = literal
                if parts_chars < _MAX_PDF_TEXT_CHARS:
                    value = value[: _MAX_PDF_TEXT_CHARS - parts_chars]
                    parts.append(value)
                    parts_chars += len(value)
            if not closed:
                break
            operator = _pdf_space_end(decoded, cursor + 1)
            if _pdf_operator_at(decoded, operator, "TJ"):
                append("".join(parts))
                index = operator + 2
            else:
                index = cursor + 1
            continue
        found = _PDF_TEXT_START.search(decoded, index)
        if found is None:
            break
        index = found.start()
    return [{"page": 1, "index": 0, "text": " ".join(chunks)}]


class _OutlineParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.outline: list[dict[str, str]] = []
        self._stack: list[str] = []
        self._skip = 0
        self._element_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._element_count += 1
        if self._element_count > MAX_WORKBENCH_HTML_ELEMENTS:
            raise _artifact_too_large(
                f"HTML exceeds {MAX_WORKBENCH_HTML_ELEMENTS} elements"
            )
        if tag in {"script", "style"}:
            self._skip += 1
            return
        if len(self._stack) >= MAX_WORKBENCH_HTML_DEPTH:
            raise _artifact_too_large(
                f"HTML exceeds a nesting depth of {MAX_WORKBENCH_HTML_DEPTH}"
            )
        mapping = {name: value or "" for name, value in attrs}
        ident = mapping.get("id")
        selector = f"#{ident}" if ident else tag
        if ident:
            path = selector
        else:
            path = ">".join([*self._stack, tag]) if self._stack else tag
        if tag not in _HTML_VOID_ELEMENTS:
            self._stack.append(tag)
        if len(self.outline) < MAX_WORKBENCH_HTML_OUTLINE_ELEMENTS:
            self.outline.append(
                {
                    "tag": tag,
                    "selector": path[:240],
                    "id": ident or "",
                    "text": "",
                }
            )

    def handle_data(self, data: str) -> None:
        if (
            self._skip
            or not self.outline
            or self._element_count > MAX_WORKBENCH_HTML_OUTLINE_ELEMENTS
        ):
            return
        text = " ".join(data.split())
        if text and not self.outline[-1]["text"]:
            self.outline[-1]["text"] = text[:240]

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self._skip:
            self._skip -= 1
            return
        if self._stack and self._stack[-1] == tag:
            self._stack.pop()


def html_outline(text: str) -> list[dict[str, str]]:
    parser = _OutlineParser()
    parser.feed(text)
    parser.close()
    return [
        item
        for item in parser.outline
        if item["tag"] not in {"html", "head", "meta", "link"}
    ][:MAX_WORKBENCH_HTML_OUTLINE_ELEMENTS]


IMAGE_REGION_SHAPES = ("circle", "rect", "lasso")
_REGION_FIELDS = {"rel_w", "rel_h", "points"}


def _image_coordinate(value: Any, *, clamp: bool = False) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise WorkbenchError(
            400, "image locator coordinates must be numbers", "invalid_locator"
        ) from error
    if not math.isfinite(number):
        raise WorkbenchError(
            400, "image locator coordinates must be finite numbers", "invalid_locator"
        )
    return max(0.0, min(1.0, number)) if clamp else number


def normalize_locator(kind: str, locator: Any) -> dict[str, Any]:
    if kind not in ANNOTATION_KINDS:
        raise WorkbenchError(400, "unsupported annotation kind", "invalid_kind")
    data = dict(locator or {}) if isinstance(locator, Mapping) else {}
    if kind in _LOCATOR_FIELDS:
        normalized = {}
        for key in _LOCATOR_FIELDS[kind]:
            value = data.get(key)
            if value is None or value == "":
                continue
            if key == "view" and isinstance(value, list) and 1 <= len(value) <= 16:
                if all(type(v) in (int, float) and math.isfinite(v) for v in value):
                    normalized[key] = value
                    continue
            if isinstance(value, str):
                normalized[key] = value[: 2000 if key == "quote" else 256]
            elif type(value) in (int, float) and abs(value) <= 1e15:
                normalized[key] = value
            else:
                raise WorkbenchError(400, "invalid locator field", "invalid_locator")
        if not normalized:
            raise WorkbenchError(
                400, "locator requires a position or selection", "invalid_locator"
            )
        return normalized
    if kind == "image":
        shape = data.get("shape") or "pin"
        region = shape in IMAGE_REGION_SHAPES or bool(_REGION_FIELDS & data.keys())
        if not region and shape == "pin":
            return {
                "rel_x": _image_coordinate(data.get("rel_x") or data.get("x") or 0),
                "rel_y": _image_coordinate(data.get("rel_y") or data.get("y") or 0),
            }
        if shape == "pin":
            shape = "lasso" if "points" in data else "rect"
        if shape not in IMAGE_REGION_SHAPES:
            raise WorkbenchError(400, "unknown image locator shape", "invalid_locator")
        normalized = {
            "shape": shape,
            "rel_x": _image_coordinate(data.get("rel_x", data.get("x", 0)), clamp=True),
            "rel_y": _image_coordinate(data.get("rel_y", data.get("y", 0)), clamp=True),
            "rel_w": _image_coordinate(data.get("rel_w", 0), clamp=True),
            "rel_h": _image_coordinate(data.get("rel_h", 0), clamp=True),
        }
        if shape == "lasso":
            points = data.get("points", [])
            if not isinstance(points, list):
                raise WorkbenchError(
                    400, "lasso points must be a list", "invalid_locator"
                )
            clean = []
            for point in points[:128]:
                if not isinstance(point, (list, tuple)) or len(point) != 2:
                    raise WorkbenchError(
                        400, "lasso points must be [x, y] pairs", "invalid_locator"
                    )
                clean.append([_image_coordinate(value, clamp=True) for value in point])
            normalized["points"] = clean
        return normalized
    if kind == "pdf":
        quote = str(data.get("quote") or data.get("text") or "").strip()
        if not quote:
            raise WorkbenchError(400, "pdf locator requires quote", "invalid_locator")
        try:
            return {
                "page": int(data.get("page") or 1),
                "start": int(data.get("start") or 0),
                "end": int(data.get("end") or 0),
                "quote": quote[:2000],
            }
        except (TypeError, ValueError) as error:
            raise WorkbenchError(
                400, "pdf locator offsets must be integers", "invalid_locator"
            ) from error
    selector = str(data.get("selector") or "").strip()
    quote = str(data.get("quote") or data.get("text") or "").strip()
    if not selector and not quote:
        raise WorkbenchError(
            400, "html locator requires selector or quote", "invalid_locator"
        )
    return {"selector": selector[:500], "quote": quote[:2000]}


def _locator_object(locator: Any) -> Mapping[str, Any]:
    if isinstance(locator, str):
        try:
            locator = json.loads(locator)
        except json.JSONDecodeError:
            return {}
    return locator if isinstance(locator, Mapping) else {}


def image_region(
    locator: Any,
) -> tuple[str, tuple[float, float, float, float], list] | None:
    """Resolve the drawn bounds as (left, top, right, bottom)."""
    data = _locator_object(locator)
    if data.get("shape") not in IMAGE_REGION_SHAPES:
        return None
    try:
        region = normalize_locator("image", data)
    except WorkbenchError:
        return None
    shape = region["shape"]
    points = region.get("points", [])
    if shape == "lasso":
        if len(points) < 3:
            return None
        xs, ys = zip(*points)
        bounds = (min(xs), min(ys), max(xs), max(ys))
    else:
        x, y = region["rel_x"], region["rel_y"]
        bounds = (x, y, min(1.0, x + region["rel_w"]), min(1.0, y + region["rel_h"]))
    return shape, bounds, points


def format_image_region(locator: Any) -> str:
    region = image_region(locator)
    if region is None:
        return ""
    shape, (left, top, right, bottom), _ = region
    label = {"circle": "圈选区域", "rect": "框选区域", "lasso": "套索区域"}[shape]
    return f"{label} x={left:.0%}~{right:.0%}, y={top:.0%}~{bottom:.0%}"


def format_located_annotations(annos: Sequence[Mapping[str, Any]]) -> str:
    lines = [
        "【Workbench 标注反馈】用户在 Artifact 的精确位置写下了意见。",
        "请按 version 与 locator 修改对应文件，不要改到别的版本。",
    ]
    if any(item.get("kind") in ANNOTATION_KINDS - {"image"} for item in annos):
        lines.append("[Pinned Locator Context]")
    for item in annos:
        kind = str(item.get("kind") or "image")
        locator = _locator_object(item.get("locator"))
        name = item.get("artifact_name") or item.get("artifact_id") or "artifact"
        version = item.get("version_id") or ""
        if kind == "pdf":
            where = f"PDF p.{locator.get('page', 1)} «{locator.get('quote', '')}»"
        elif kind == "html":
            where = f"HTML {locator.get('selector') or ''} «{locator.get('quote', '')}»"
        elif kind in _LOCATOR_FIELDS:
            fields = {
                key: locator[key] for key in _LOCATOR_FIELDS[kind] if key in locator
            }
            where = f"{kind} {json.dumps(fields, ensure_ascii=False)[:2500]}"
        else:
            where = format_image_region(locator) or (
                f"image x={locator.get('rel_x', item.get('rel_x'))} "
                f"y={locator.get('rel_y', item.get('rel_y'))}"
            )
        lines.append(
            f"• {name}#{version} [{item.get('number')}] {where}: "
            f"{str(item.get('body') or '').strip()}"
        )
    return "\n".join(lines)


def ketcher_assets_present() -> bool:
    return (KETCHER_VENDOR / "static" / "js" / "main.8617f334.js").is_file()


def ketcher_document(config: Any, query: Mapping[str, Any] | None = None) -> bytes:
    if not official_workbench_enabled(config) or not ketcher_assets_present():
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            "<title>Ketcher</title></head><body style='font:14px system-ui;"
            "padding:2rem;color:#444'><p>Chemical structure editor placeholder. "
            "Bundle Ketcher assets here to enable in-browser structure drawing."
            "</p></body></html>"
        ).encode("utf-8")
    params = query or {}

    def _one(name: str) -> str:
        value = params.get(name)
        if isinstance(value, list):
            value = value[0] if value else ""
        text = str(value or "")
        return re.sub(r"[^A-Za-z0-9._:-]", "", text)[:128]

    artifact_id = _one("artifact_id") or _one("artifact")
    return _KETCHER_WRAPPER.replace(
        "__ARTIFACT__", html.escape(artifact_id, quote=True)
    ).encode("utf-8")


_KETCHER_WRAPPER = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Ketcher v3.7.0</title>
  <style>
    html,body{height:100%;margin:0;font:13px system-ui,sans-serif}
    #openai4s-artifact{display:flex;gap:8px;align-items:center;padding:8px 12px;border-bottom:1px solid #ddd}
    iframe{border:0;width:100%;height:calc(100% - 46px)}
    button{font:inherit}
  </style>
</head>
<body>
  <div id="openai4s-artifact" data-ketcher-core="ketcher-core" data-ketcher-js="ketcher.js" data-artifact-id="__ARTIFACT__">
    <strong>Ketcher v3.7.0</strong>
    <button type="button" id="ketcher-save">Save artifact version</button>
    <span id="ketcher-status">loading real editor assets</span>
  </div>
  <iframe id="ketcher-frame" title="Ketcher" src="/static/vendor/ketcher/index.html"></iframe>
  <script src="/static/ketcher-page.js"></script>
</body>
</html>
"""


def checksum_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ArtifactWorkbenchService:
    """Session-facing table/diff/structure/locator operations."""

    def __init__(self, *, store: Any, artifacts: Any, broadcast: Any = None) -> None:
        self.store = store
        self.artifacts = artifacts
        self.broadcast = broadcast

    def _artifact(self, artifact_id: str) -> dict[str, Any]:
        artifact = self.store.get_artifact(artifact_id)
        if not artifact:
            raise WorkbenchError(404, "artifact not found", "artifact_not_found")
        return artifact

    def _version_snapshot(
        self, artifact: Mapping[str, Any], version_id: str | None = None
    ) -> tuple[str, Path]:
        version = version_id or artifact.get("latest_version_id")
        if version:
            meta = self.store.version_meta(str(version))
            # Version ids are globally unique, while this operation is scoped
            # to one Artifact.  Never let a caller use another Artifact's
            # otherwise-valid version id as a read capability.  Unknown and
            # foreign ids deliberately share the same response so this check
            # does not become an existence oracle.
            if not meta or meta.get("artifact_id") != artifact.get("artifact_id"):
                raise WorkbenchError(
                    404, "artifact version not found", "artifact_version_not_found"
                )
            # A version response must come from that version's immutable
            # snapshot.  ``path`` is the mutable workspace head and can point
            # at completely different bytes after a later Cell or external
            # edit.  Legacy rows without a snapshot are unavailable rather
            # than being served under an exact version id with false identity.
            path = meta.get("snapshot_path")
            if path and ".." not in Path(path).parts:
                root = self.artifacts.data_dir.resolve() / "artifact-versions"
                snapshot = Path(path).resolve()
                if snapshot.is_relative_to(root) and snapshot.is_file():
                    return str(version), snapshot
            raise WorkbenchError(
                404, "artifact version not found", "artifact_version_not_found"
            )
        raise WorkbenchError(404, "artifact bytes not found", "artifact_missing")

    def _bytes(
        self,
        artifact: Mapping[str, Any],
        version_id: str | None = None,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        _version, snapshot = self._version_snapshot(artifact, version_id)
        return _bounded_snapshot_bytes(snapshot, max_bytes=max_bytes)

    def _table_rows(
        self,
        artifact: Mapping[str, Any],
        version_id: str | None = None,
        sheet: str | None = None,
    ) -> tuple[str, str, list[list[str]], str, dict]:
        """Load one exact snapshot as a rectangular table.

        A provided ``version_id`` is resolved as that immutable snapshot and
        is never replaced with latest. An omitted id still reads the current
        latest snapshot, matching the historical ``/table`` default.
        """

        requested = str(version_id or "")
        if requested:
            resolved, snapshot = self._version_snapshot(artifact, requested)
            if resolved != requested:
                raise WorkbenchError(
                    404,
                    "artifact version not found",
                    "artifact_version_not_found",
                )
        else:
            resolved, snapshot = self._version_snapshot(artifact)
        name = str(artifact.get("filename") or "")
        table_info = {}
        if name.lower().endswith((".xls", ".xlsx", ".csv.gz", ".tsv.gz")):
            from openscidesk.preview.tabular import read_table

            table_info, rows = read_table(snapshot, filename=name, sheet=sheet)
        elif sheet not in (None, "", "0", "Table"):
            raise WorkbenchError(400, "unknown worksheet", "invalid_table")
        elif name.lower().endswith(".parquet"):
            rows = read_parquet_rows(snapshot)
        else:
            raw = _bounded_snapshot_bytes(snapshot)
            rows = parse_delimited(raw.decode("utf-8", "replace"), name)
        meta = self.store.version_meta(resolved) or {}
        checksum = str(meta.get("checksum") or "")
        if not table_info:
            count = max(0, len(rows) - 1)
            table_info = {
                "sheet_id": "0",
                "row_count": count,
                "exact_count": True,
                "sample_rows": count,
                "sample_scope": "full",
            }
        return resolved, name, rows, checksum, table_info

    def _prepared_table(
        self,
        artifact: Mapping[str, Any],
        version_id: str,
        selection: str | None,
    ) -> tuple[str, str, PreparedTable, str, dict]:
        """``_table_rows`` with the rows prepared for queries, cached."""

        def load() -> tuple[str, str, PreparedTable, str, dict]:
            resolved, name, rows, checksum, info = self._table_rows(
                artifact, version_id, selection
            )
            return resolved, name, PreparedTable(rows), checksum, info

        version = version_id or str(artifact.get("latest_version_id") or "")
        return WORKBENCH_TABLE_CACHE.parsed_entry(
            (f"ver:{version}", str(selection or "0"), _table_parse_bounds()),
            load,
            measure=_table_entry_size,
            largest=MAX_CACHED_TABLE_BYTES,
        )

    def table_meta(self, artifact_id, *, version_id=None, sheet=None):
        from openscidesk.preview.tabular import table_meta

        artifact = self._artifact(artifact_id)
        version, snapshot = self._version_snapshot(artifact, version_id)
        return {
            **table_meta(snapshot, filename=artifact["filename"], sheet=sheet),
            "artifact_id": artifact_id,
            "version_id": version,
        }

    def table(
        self,
        artifact_id: str,
        *,
        sort: str = "",
        descending: bool = False,
        filters: Mapping[str, str] | None = None,
        offset: int = 0,
        limit: int = 50,
        version_id: str | None = None,
        sheet: str | None = None,
    ) -> dict[str, Any]:
        artifact = self._artifact(artifact_id)
        selection = _selected_sheet(sheet, filters)
        # The resolved version is knowable without re-reading the snapshot:
        # an explicit id is enforced to resolve to itself, and the default is
        # the artifact's current latest. Immutable snapshots make the parse
        # reusable, so repeat pages/sorts/filters skip the decode entirely.
        requested = str(version_id or "")
        if requested:
            # A cached parse answers before ``_version_snapshot`` could refuse
            # a version that belongs to another artifact.
            meta = self.store.version_meta(requested)
            if not meta or meta.get("artifact_id") != artifact.get("artifact_id"):
                raise WorkbenchError(
                    404, "artifact version not found", "artifact_version_not_found"
                )
        if requested or artifact.get("latest_version_id"):
            resolved, name, prepared, _checksum, info = self._prepared_table(
                artifact, requested, selection
            )
            result = prepared.query(
                sort=sort,
                descending=descending,
                filters=filters,
                offset=offset,
                limit=limit,
            )
        else:
            resolved, name, rows, _checksum, info = self._table_rows(
                artifact, version_id, selection
            )
            result = query_table(
                rows,
                sort=sort,
                descending=descending,
                filters=filters,
                offset=offset,
                limit=limit,
            )
        result.update(info)
        result["artifact_id"] = artifact_id
        result["version_id"] = resolved
        result["filename"] = name
        return _table_payload(result)

    def table_profile(
        self,
        artifact_id: str,
        *,
        version_id: str,
        filters: Mapping[str, str] | None = None,
        sheet: str | None = None,
    ) -> dict[str, Any]:
        from openai4s.server.table_profile import (
            canonical_profile_key,
            profile_cache_get,
            profile_cache_put,
            profile_from_prepared,
        )

        requested = str(version_id or "")
        if not requested:
            raise WorkbenchError(400, "version_id is required", "invalid_query")
        artifact = self._artifact(artifact_id)
        selection = _selected_sheet(sheet, filters)
        # Refuses a foreign version or a missing snapshot, cached or not.
        self._version_snapshot(artifact, requested)
        resolved, _name, table, checksum, info = self._prepared_table(
            artifact, requested, selection
        )
        cache_key = canonical_profile_key(
            checksum, table.applied_filters(filters), info["sheet_id"]
        )
        cached = profile_cache_get(cache_key)
        if cached is not None:
            payload = {**cached, **info}
            payload["artifact_id"] = artifact_id
            payload["version_id"] = resolved
            payload["checksum"] = checksum
            return _table_payload(payload)
        stats = profile_from_prepared(table.filtered(filters))
        payload = {
            "artifact_id": artifact_id,
            "version_id": resolved,
            "checksum": checksum,
            "filtered_rows": stats["filtered_rows"],
            **info,
            "approximate": stats["approximate"] or info["sample_scope"] != "full",
            "schema_version": stats["schema_version"],
            "columns": stats["columns"],
            "filters": stats["filters"],
        }
        payload = _table_payload(payload)
        profile_cache_put(
            cache_key,
            {
                "filtered_rows": payload["filtered_rows"],
                "approximate": payload["approximate"],
                "schema_version": payload["schema_version"],
                "columns": payload["columns"],
                "filters": payload["filters"],
            },
        )
        return payload

    def table_export(
        self,
        artifact_id: str,
        *,
        version_id: str,
        sort: str = "",
        descending: bool = False,
        filters: Mapping[str, str] | None = None,
        spreadsheet_safe: bool = False,
        sheet: str | None = None,
    ) -> dict[str, Any]:
        from openai4s.server.table_profile import (
            csv_export_filename,
            export_csv_chunks,
            export_response_headers,
        )

        requested = str(version_id or "")
        if not requested:
            raise WorkbenchError(400, "version_id is required", "invalid_query")
        artifact = self._artifact(artifact_id)
        resolved, name, rows, checksum, info = self._table_rows(
            artifact, requested, _selected_sheet(sheet, filters)
        )
        if info["sample_scope"] != "full":
            raise _artifact_too_large("full CSV export exceeds the worksheet budget")
        prepared = materialize_table(
            rows, sort=sort, descending=descending, filters=filters
        )
        chunks = export_csv_chunks(
            prepared["columns"],
            prepared["rows"],
            spreadsheet_safe=spreadsheet_safe,
        )
        body = b"".join(chunks)
        filename = csv_export_filename(name)
        return {
            "body": body,
            "chunks": chunks,
            "content_type": "text/csv; charset=utf-8",
            "filename": filename,
            "headers": export_response_headers(
                artifact_id=artifact_id,
                version_id=resolved,
                checksum=checksum,
                filtered_rows=int(prepared["total_rows"]),
                filename=name,
                approximate=False,
            ),
            "artifact_id": artifact_id,
            "version_id": resolved,
            "checksum": checksum,
            "filtered_rows": int(prepared["total_rows"]),
            "approximate": False,
        }

    def diff(
        self,
        artifact_id: str,
        *,
        from_version: str | None = None,
        to_version: str | None = None,
    ) -> dict[str, Any]:
        artifact = self._artifact(artifact_id)
        versions = self.store.list_versions(artifact_id) or []
        if not versions:
            raise WorkbenchError(404, "no versions", "no_versions")
        # ``Store.list_versions`` is newest-first.  The endpoint default is a
        # chronological comparison (first version -> current version), so do
        # not accidentally render the whole history backwards when callers
        # omit the explicit query parameters.
        oldest = versions[-1]["version_id"]
        newest = versions[0]["version_id"]
        left_id = from_version or oldest
        right_id = to_version or newest
        # Both sides are immutable snapshots, so a rendered pair is reusable.
        # The current read caps are part of the key: a caller (or test) that
        # retightens them must observe the tightened refusal, not a cache hit.
        key = PreviewKey(
            "workbench-diff",
            f"{left_id}|{right_id}",
            0,
            0,
            (
                MAX_WORKBENCH_DIFF_BYTES_PER_VERSION,
                MAX_WORKBENCH_DIFF_LINES_PER_VERSION,
            ),
        )
        cached = _DIFF_CACHE.get(key)
        if cached is not None:
            return json.loads(cached.body.decode("utf-8"))
        left = self._bytes(
            artifact,
            left_id,
            max_bytes=MAX_WORKBENCH_DIFF_BYTES_PER_VERSION,
        ).decode("utf-8", "replace")
        right = self._bytes(
            artifact,
            right_id,
            max_bytes=MAX_WORKBENCH_DIFF_BYTES_PER_VERSION,
        ).decode("utf-8", "replace")
        result = {
            "artifact_id": artifact_id,
            "from_version_id": left_id,
            "to_version_id": right_id,
            "changed": left != right,
            "diff": unified_diff(
                left, right, from_label=str(left_id), to_label=str(right_id)
            ),
        }
        encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
        _DIFF_CACHE.put(key, PreviewResult(encoded, "application/json", key.etag()))
        return result

    def save_structure(
        self,
        artifact_id: str,
        *,
        content: str,
        fmt: str = "mol",
        expected_version_id: str | None = None,
    ) -> dict[str, Any]:
        artifact = self._artifact(artifact_id)
        text = str(content or "")
        summary = structure_summary(text, artifact.get("filename") or f"struct.{fmt}")
        current_id = artifact.get("latest_version_id")
        if expected_version_id is not None:
            expected = str(expected_version_id).strip()
            if not expected:
                raise WorkbenchError(
                    400,
                    "expected_version_id must be a nonempty string",
                    "invalid_query",
                )
            if expected != current_id:
                raise WorkbenchError(
                    409,
                    "artifact changed before structure save",
                    "artifact_conflict",
                )
        current = self.store.version_meta(current_id) if current_id else None
        digest = checksum_text(text)
        if current and current.get("checksum") == digest:
            return {
                "ok": True,
                "artifact_id": artifact_id,
                "version_id": current_id,
                "unchanged": True,
                "structure": summary,
            }
        try:
            uploaded = self.artifacts.replace_artifact_text(
                artifact_id,
                text,
                broadcast=self.broadcast,
            )
        except Exception as error:
            # Preserve public Artifact errors without importing the gateway
            # facade into this focused service.
            from openai4s.server.artifacts import ArtifactOperationError

            if isinstance(error, ArtifactOperationError):
                raise WorkbenchError(
                    error.code, error.message, "structure_save_failed"
                ) from error
            raise
        if uploaded.get("artifact_id") != artifact_id:
            # The scope+filename lookup above is the transaction's identity
            # check.  Reaching here would mean the Artifact changed under an
            # uncoordinated caller; do not misreport a different object as the
            # requested one.
            raise WorkbenchError(
                409, "artifact changed before structure save", "artifact_conflict"
            )
        record = self.store.version_meta(str(uploaded.get("version_id") or ""))
        if not record:
            raise WorkbenchError(500, "structure save failed", "structure_save_failed")
        return {
            "ok": True,
            "artifact_id": artifact_id,
            "version_id": record["version_id"],
            "unchanged": False,
            "structure": summary,
        }

    def pdf_text(
        self, artifact_id: str, *, version_id: str | None = None
    ) -> dict[str, Any]:
        artifact = self._artifact(artifact_id)
        resolved_version_id, snapshot = self._version_snapshot(artifact, version_id)
        pages = extract_pdf_text(_bounded_snapshot_bytes(snapshot))
        return {
            "artifact_id": artifact_id,
            "version_id": resolved_version_id,
            "pages": pages,
        }

    def html_outline(
        self, artifact_id: str, *, version_id: str | None = None
    ) -> dict[str, Any]:
        artifact = self._artifact(artifact_id)
        resolved_version_id, snapshot = self._version_snapshot(artifact, version_id)
        outline = html_outline(
            _bounded_snapshot_bytes(snapshot).decode("utf-8", "replace")
        )
        return {
            "artifact_id": artifact_id,
            "version_id": resolved_version_id,
            "elements": outline,
        }
