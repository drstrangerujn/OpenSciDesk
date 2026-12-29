"""Read-only evidence adapters for frozen Artifact versions.

Filenames are never sufficient. Each adapter either returns a complete
representation or an honest incomplete coverage record. Optional science
libraries are imported only inside a try/except; missing them is recorded as
incomplete coverage rather than as a silent filename-only pass.
"""

from __future__ import annotations

import csv
import importlib
import io
import json
import math
import re
import struct
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

_TABLE_SUFFIXES = (".csv", ".tsv", ".tab", ".json")
_PDF_SUFFIXES = (".pdf",)
_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
_STRUCTURE_SUFFIXES = (".mol", ".sdf", ".smi", ".smiles")

_TABLE_READ_LIMIT = 8 * 1024 * 1024
_PDF_READ_LIMIT = 4 * 1024 * 1024
_IMAGE_HEADER_LIMIT = 32 * 1024
_STRUCTURE_READ_LIMIT = 200_000
# Parquet is compressed, so this is an input budget rather than a claim about
# its decoded size.  Most importantly, it is checked before importing pandas or
# asking an optional engine to materialize a table in the daemon.
_PARQUET_FILE_LIMIT = 8 * 1024 * 1024
_PARQUET_ROW_LIMIT = 250_000
_PARQUET_COLUMN_LIMIT = 64
_PARQUET_ROW_GROUP_LIMIT = 128
_PARQUET_UNCOMPRESSED_LIMIT = 32 * 1024 * 1024


def classify_artifact(filename: str, content_type: str = "") -> str | None:
    """Return the adapter kind required for this artifact, if any."""

    name = str(filename or "").lower()
    ctype = str(content_type or "").lower()
    if name.endswith(_PDF_SUFFIXES) or ctype == "application/pdf":
        return "pdf"
    if name.endswith(_IMAGE_SUFFIXES) or ctype.startswith("image/"):
        return "image"
    if name.endswith(_STRUCTURE_SUFFIXES) or ctype in {
        "chemical/x-mdl-molfile",
        "chemical/x-mdl-sdfile",
        "chemical/x-daylight-smiles",
    }:
        return "structure"
    if name.endswith(_TABLE_SUFFIXES) or ctype in {
        "text/csv",
        "text/tab-separated-values",
        "application/json",
    }:
        return "table"
    if name.endswith((".parquet", ".pq")) or ctype == "application/vnd.apache.parquet":
        return "table"
    return None


def _base(
    *,
    kind: str,
    version_id: str,
    artifact_id: str,
    complete: bool,
    summary: dict[str, Any],
    omission_reason: str | None = None,
) -> dict[str, Any]:
    row = {
        "adapter": kind,
        "version_id": version_id,
        "artifact_id": artifact_id,
        "complete": complete,
        "summary": summary,
    }
    if omission_reason:
        row["omission_reason"] = omission_reason
    return row


def _read_prefix(path: Path, limit: int) -> tuple[bytes, bool]:
    """Read at most ``limit`` bytes and report whether the input had a tail."""

    with path.open("rb") as handle:
        data = handle.read(limit + 1)
    return data[:limit], len(data) > limit


def _truncated(
    *,
    kind: str,
    version_id: str,
    artifact_id: str,
    summary: dict[str, Any],
) -> dict[str, Any]:
    """Return the one fail-closed record for a bounded adapter input."""

    return _base(
        kind=kind,
        version_id=version_id,
        artifact_id=artifact_id,
        complete=False,
        summary=summary,
        omission_reason="adapter_input_truncated",
    )


def _metadata_int(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return None
    return value


def _parquet_budget(
    *,
    rows: Any,
    columns: Any,
    row_groups: Any,
    uncompressed_sizes: Any,
) -> dict[str, Any] | None:
    """Validate metadata and return its bounded materialization budget."""

    row_count = _metadata_int(rows)
    column_count = _metadata_int(columns)
    row_group_count = _metadata_int(row_groups)
    if row_count is None or column_count is None or row_group_count is None:
        return None
    result: dict[str, Any] = {
        "row_count": row_count,
        "column_count": column_count,
        "row_group_count": row_group_count,
        "total_uncompressed_bytes": 0,
        "within_budget": False,
    }
    if (
        row_count > _PARQUET_ROW_LIMIT
        or column_count > _PARQUET_COLUMN_LIMIT
        or row_group_count > _PARQUET_ROW_GROUP_LIMIT
    ):
        return result
    total = 0
    observed_sizes = 0
    try:
        for raw_size in uncompressed_sizes:
            size = _metadata_int(raw_size)
            if size is None:
                return None
            observed_sizes += 1
            total += size
            if total > _PARQUET_UNCOMPRESSED_LIMIT:
                result["total_uncompressed_bytes"] = total
                return result
    except (AttributeError, TypeError):
        return None
    if observed_sizes != row_group_count * column_count:
        return None
    if row_count and total == 0:
        return None
    result["total_uncompressed_bytes"] = total
    result["within_budget"] = True
    return result


def _pyarrow_parquet_metadata(path: Path) -> dict[str, Any] | None:
    try:
        parquet = importlib.import_module("pyarrow.parquet")
    except ImportError:
        return None
    try:
        metadata = parquet.ParquetFile(path).metadata
        row_groups = _metadata_int(getattr(metadata, "num_row_groups", None))
        columns = _metadata_int(getattr(metadata, "num_columns", None))
        if row_groups is None or columns is None:
            return None

        def sizes() -> Iterator[Any]:
            for row_group_index in range(row_groups):
                row_group = metadata.row_group(row_group_index)
                for column_index in range(columns):
                    column = row_group.column(column_index)
                    yield getattr(column, "total_uncompressed_size", None)

        return _parquet_budget(
            rows=getattr(metadata, "num_rows", None),
            columns=columns,
            row_groups=row_groups,
            uncompressed_sizes=sizes(),
        )
    except Exception:  # noqa: BLE001 - malformed optional-engine metadata
        return None


def _fastparquet_metadata(path: Path) -> dict[str, Any] | None:
    try:
        fastparquet = importlib.import_module("fastparquet")
    except ImportError:
        return None
    try:
        parquet_file = fastparquet.ParquetFile(path)
        raw_rows = getattr(parquet_file, "count", None)
        rows = raw_rows() if callable(raw_rows) else raw_rows
        columns = list(getattr(parquet_file, "columns", ()))
        row_groups = list(getattr(parquet_file, "row_groups", ()))

        def sizes() -> Iterator[Any]:
            for row_group in row_groups:
                for column in getattr(row_group, "columns", ()):
                    metadata = getattr(column, "meta_data", None)
                    yield getattr(metadata, "total_uncompressed_size", None)

        return _parquet_budget(
            rows=rows,
            columns=len(columns),
            row_groups=len(row_groups),
            uncompressed_sizes=sizes(),
        )
    except Exception:  # noqa: BLE001 - malformed optional-engine metadata
        return None


def _load_parquet_metadata(path: Path) -> dict[str, Any] | None:
    """Load proof of a bounded decode without materializing any table data."""

    metadata = _pyarrow_parquet_metadata(path)
    if metadata is not None:
        return metadata
    return _fastparquet_metadata(path)


def adapt_table(path: Path, *, version_id: str, artifact_id: str) -> dict[str, Any]:
    suffix = path.suffix.lower()
    if suffix in {".parquet", ".pq"}:
        size_bytes = path.stat().st_size
        if size_bytes > _PARQUET_FILE_LIMIT:
            return _truncated(
                kind="table",
                version_id=version_id,
                artifact_id=artifact_id,
                summary={
                    "format": "parquet",
                    "bytes": size_bytes,
                    "input_budget_bytes": _PARQUET_FILE_LIMIT,
                },
            )
        metadata = _load_parquet_metadata(path)
        if metadata is None:
            return _base(
                kind="table",
                version_id=version_id,
                artifact_id=artifact_id,
                complete=False,
                summary={"format": "parquet", "bytes": size_bytes},
                omission_reason="parquet_metadata_unavailable",
            )
        if metadata.get("within_budget") is not True:
            return _truncated(
                kind="table",
                version_id=version_id,
                artifact_id=artifact_id,
                summary={
                    "format": "parquet",
                    "bytes": size_bytes,
                    **metadata,
                    "row_budget": _PARQUET_ROW_LIMIT,
                    "column_budget": _PARQUET_COLUMN_LIMIT,
                    "row_group_budget": _PARQUET_ROW_GROUP_LIMIT,
                    "uncompressed_budget_bytes": _PARQUET_UNCOMPRESSED_LIMIT,
                },
            )
        try:
            pd = importlib.import_module("pandas")
        except ImportError:
            return _base(
                kind="table",
                version_id=version_id,
                artifact_id=artifact_id,
                complete=False,
                summary={"format": "parquet"},
                omission_reason="table_adapter_unavailable",
            )
        frame = pd.read_parquet(path)
        if (
            len(frame) != metadata["row_count"]
            or len(frame.columns) != metadata["column_count"]
        ):
            return _base(
                kind="table",
                version_id=version_id,
                artifact_id=artifact_id,
                complete=False,
                summary={"format": "parquet"},
                omission_reason="parquet_metadata_mismatch",
            )
        columns = {}
        for name in list(frame.columns):
            series = frame[name]
            numeric = False
            try:
                numeric = bool(
                    getattr(series, "dtype", None) and series.dtype.kind in "iuf"
                )
            except Exception:  # noqa: BLE001
                numeric = False
            item: dict[str, Any] = {
                "null_count": (
                    int(series.isna().sum()) if hasattr(series, "isna") else 0
                ),
            }
            if numeric:
                _add_finite(
                    item,
                    min=float(series.min()),
                    max=float(series.max()),
                    mean=float(series.mean()),
                )
            columns[str(name)] = item
        return _base(
            kind="table",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=True,
            summary={
                "format": "parquet",
                "row_count": int(len(frame)),
                "column_count": int(len(frame.columns)),
                "columns": columns,
            },
        )
    raw, truncated = _read_prefix(path, _TABLE_READ_LIMIT)
    format_name = (
        "json" if suffix == ".json" else "tsv" if suffix in {".tsv", ".tab"} else "csv"
    )
    if truncated:
        return _truncated(
            kind="table",
            version_id=version_id,
            artifact_id=artifact_id,
            summary={
                "format": format_name,
                "sampled_bytes": len(raw),
                "input_budget_bytes": _TABLE_READ_LIMIT,
            },
        )
    text = raw.decode("utf-8-sig", errors="replace")
    if suffix == ".json":
        try:
            payload = json.loads(text)
        except ValueError:
            return _base(
                kind="table",
                version_id=version_id,
                artifact_id=artifact_id,
                complete=False,
                summary={"format": "json"},
                omission_reason="table_unreadable",
            )
        # `json.loads` returns whatever the file held: a scalar, a string, or
        # null are all valid JSON. Only a mapping has `.get`, and the caller
        # guards OSError alone, so an AttributeError here escapes all the way
        # out of evidence collection and disables the completion gate for the
        # whole turn.
        rows: Any
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, Mapping):
            rows = payload.get("rows")
        else:
            rows = None
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            if isinstance(payload, Mapping):
                summary = {
                    "format": "json",
                    "kind": "object",
                    "key_count": len(payload),
                    "keys": [str(key) for key in list(payload.keys())[:32]],
                }
            elif isinstance(payload, list):
                summary = {
                    "format": "json",
                    "kind": "array",
                    "item_count": len(payload),
                    "sample_types": sorted({type(item).__name__ for item in payload[:16]}),
                }
            else:
                summary = {"format": "json", "kind": type(payload).__name__}
            return _base(
                kind="table",
                version_id=version_id,
                artifact_id=artifact_id,
                complete=True,
                summary=summary,
            )
        fieldnames = list(rows[0].keys())
        values: dict[str, list[Any]] = {name: [] for name in fieldnames}
        for row in rows:
            if not isinstance(row, dict):
                continue
            for name in fieldnames:
                values[name].append(row.get(name))
        return _base(
            kind="table",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=True,
            summary=_column_stats(values, format_name="json", row_count=len(rows)),
        )
    delimiter = "\t" if suffix in {".tsv", ".tab"} else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    fieldnames = list(reader.fieldnames or [])
    if not fieldnames:
        return _base(
            kind="table",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={"format": "csv"},
            omission_reason="table_unreadable",
        )
    values = {name: [] for name in fieldnames[:64]}
    row_count = 0
    for row in reader:
        row_count += 1
        for name in values:
            values[name].append(row.get(name))
    summary = _column_stats(
        values,
        format_name="tsv" if delimiter == "\t" else "csv",
        row_count=row_count,
    )
    # Statistics stop at 64 columns; the count must describe the whole table.
    summary["column_count"] = len(fieldnames)
    return _base(
        kind="table",
        version_id=version_id,
        artifact_id=artifact_id,
        complete=True,
        summary=summary,
    )


# How R, pandas and numpy write a missing cell.
_MISSING_CELLS = frozenset({"", "na", "n/a", "nan", "null", "<na>"})


def _add_finite(item: dict[str, Any], **stats: float) -> None:
    """Add the statistics, or none of them if one is NaN or infinite.

    The snapshot digest refuses such numbers, so a single one would make the
    whole review unavailable.
    """

    if all(math.isfinite(value) for value in stats.values()):
        item.update(stats)


def _column_stats(
    values: dict[str, list[Any]], *, format_name: str, row_count: int
) -> dict[str, Any]:
    columns: dict[str, Any] = {}
    for name, cells in values.items():
        numeric: list[float] = []
        null_count = 0
        for cell in cells:
            if cell is None or str(cell).strip().lower() in _MISSING_CELLS:
                null_count += 1
                continue
            try:
                numeric.append(float(cell))
            except (TypeError, ValueError):
                continue
        item: dict[str, Any] = {"null_count": null_count}
        if numeric and len(numeric) == (len(cells) - null_count):
            _add_finite(
                item,
                min=min(numeric),
                max=max(numeric),
                mean=sum(numeric) / len(numeric),
                sum=sum(numeric),
            )
        columns[str(name)] = item
    return {
        "format": format_name,
        "row_count": row_count,
        "column_count": len(values),
        "columns": columns,
    }


def adapt_pdf(path: Path, *, version_id: str, artifact_id: str) -> dict[str, Any]:
    data, truncated = _read_prefix(path, _PDF_READ_LIMIT)
    if truncated:
        return _truncated(
            kind="pdf",
            version_id=version_id,
            artifact_id=artifact_id,
            summary={
                "sampled_bytes": len(data),
                "input_budget_bytes": _PDF_READ_LIMIT,
            },
        )
    if not data.startswith(b"%PDF"):
        return _base(
            kind="pdf",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={},
            omission_reason="pdf_unreadable",
        )
    page_count = len(re.findall(rb"/Type\s*/Page(?!s)", data))
    texts = [
        match.decode("latin-1", errors="replace")
        for match in re.findall(rb"\((?:\\.|[^\\)]){3,400}\)", data)
    ]
    excerpt = " ".join(texts)[:2_000].strip()
    if page_count <= 0 or not excerpt:
        return _base(
            kind="pdf",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={"page_count": page_count, "bytes": len(data)},
            omission_reason="pdf_text_unavailable",
        )
    return _base(
        kind="pdf",
        version_id=version_id,
        artifact_id=artifact_id,
        complete=True,
        summary={
            "page_count": page_count,
            "text_excerpt": excerpt,
            "bytes": len(data),
        },
    )


def adapt_image(path: Path, *, version_id: str, artifact_id: str) -> dict[str, Any]:
    # Image coverage needs only a bounded header. A large image may therefore
    # still be complete when its dimensions are present in that header.
    data, _truncated_input = _read_prefix(path, _IMAGE_HEADER_LIMIT)
    width = height = None
    fmt = None
    if path.suffix.lower() == ".svg" or b"<svg" in data[:4096].lower():
        decoded = data.decode("utf-8", errors="replace")
        svg_tag = re.search(r"<svg\b([^>]*)>", decoded, re.I | re.S)
        if svg_tag:
            attrs = svg_tag.group(1)
            vb_match = re.search(r"""viewBox\s*=\s*["']([^"']+)["']""", attrs, re.I)
            view_box = vb_match.group(1).strip() if vb_match else None
            w_match = re.search(r"""\bwidth\s*=\s*["']([0-9]+(?:\.[0-9]+)?)""", attrs, re.I)
            h_match = re.search(r"""\bheight\s*=\s*["']([0-9]+(?:\.[0-9]+)?)""", attrs, re.I)
            svg_w = float(w_match.group(1)) if w_match else None
            svg_h = float(h_match.group(1)) if h_match else None
            if (svg_w is None or svg_h is None) and view_box:
                parts = re.split(r"[\s,]+", view_box)
                if len(parts) == 4:
                    try:
                        svg_w = svg_w if svg_w is not None else float(parts[2])
                        svg_h = svg_h if svg_h is not None else float(parts[3])
                    except ValueError:
                        pass
            return _base(
                kind="image",
                version_id=version_id,
                artifact_id=artifact_id,
                complete=True,
                summary={
                    "format": "svg",
                    "width": int(round(svg_w)) if svg_w is not None else None,
                    "height": int(round(svg_h)) if svg_h is not None else None,
                    "view_box": view_box,
                    "bytes": path.stat().st_size,
                },
            )
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        width, height = struct.unpack(">II", data[16:24])
        fmt = "png"
    elif data.startswith(b"\xff\xd8"):
        fmt = "jpeg"
        offset = 2
        while offset + 9 < len(data):
            if data[offset] != 0xFF:
                break
            marker = data[offset + 1]
            length = struct.unpack(">H", data[offset + 2 : offset + 4])[0]
            if marker in {0xC0, 0xC1, 0xC2} and offset + 9 <= len(data):
                height, width = struct.unpack(">HH", data[offset + 5 : offset + 9])
                break
            offset += 2 + length
    if width is None or height is None:
        return _base(
            kind="image",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={"format": fmt, "bytes": path.stat().st_size},
            omission_reason="image_dimensions_unavailable",
        )
    return _base(
        kind="image",
        version_id=version_id,
        artifact_id=artifact_id,
        complete=True,
        summary={
            "format": fmt,
            "width": int(width),
            "height": int(height),
            "bytes": path.stat().st_size,
        },
    )


# One match per SMILES atom: a bracket atom, or an atom of the organic subset.
# Lower case is aromatic, so "Cc" is two carbons.
_ELEMENT = re.compile(r"\[[^\]]+\]|Cl|Br|[BCNOPSFIbcnops*]")


def _mol_counts(lines: list[str]) -> tuple[int, int] | None:
    """Atom and bond counts of the first MOL block, or None."""

    for line in lines[:8]:
        if line.rstrip().endswith("V3000"):
            # V3000 leaves zeros here and states the counts further down.
            for later in lines:
                parts = later.split()
                if parts[:3] == ["M", "V30", "COUNTS"] and len(parts) >= 5:
                    if parts[3].isdigit() and parts[4].isdigit():
                        return int(parts[3]), int(parts[4])
            return None
        if line.rstrip().endswith("V2000"):
            # Two three-character fields, which touch from 100 atoms or bonds.
            atoms, bonds = line[:3].strip(), line[3:6].strip()
            if atoms.isdigit() and bonds.isdigit():
                return int(atoms), int(bonds)
    for line in lines[:8]:
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]), int(parts[1])
    return None


def _molecules(format_name: str, count: int, first: dict[str, Any]) -> dict[str, Any]:
    """Counts describe the file only when it holds one molecule.

    For a library they used to be the first record's, so the Reviewer reported
    a correct atom count of any other molecule as a mismatch.
    """

    if count == 1:
        return {"format": format_name, **first}
    return {"format": format_name, "molecule_count": count, "first_molecule": first}


def adapt_structure(path: Path, *, version_id: str, artifact_id: str) -> dict[str, Any]:
    suffix = path.suffix.lower()
    data, truncated = _read_prefix(path, _STRUCTURE_READ_LIMIT)
    if truncated:
        return _truncated(
            kind="structure",
            version_id=version_id,
            artifact_id=artifact_id,
            summary={
                "format": suffix.lstrip(".") or "mol",
                "sampled_bytes": len(data),
                "input_budget_bytes": _STRUCTURE_READ_LIMIT,
            },
        )
    text = data.decode("utf-8", errors="replace")
    if suffix in {".smi", ".smiles"}:
        lines = [line.strip() for line in text.splitlines()]
        records = [line for line in lines if line and not line.startswith("#")]
        smiles = records[0] if records else ""
        # Anything after the first blank is the molecule's name.
        atoms = len(_ELEMENT.findall(smiles.split()[0])) if smiles else 0
        if atoms <= 0:
            return _base(
                kind="structure",
                version_id=version_id,
                artifact_id=artifact_id,
                complete=False,
                summary={"format": "smiles"},
                omission_reason="structure_unreadable",
            )
        return _base(
            kind="structure",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=True,
            summary=_molecules(
                "smiles", len(records), {"atom_count": atoms, "smiles": smiles[:400]}
            ),
        )
    records = [part for part in re.split(r"(?m)^\$\$\$\$.*$", text) if part.strip()]
    counts = _mol_counts(records[0].splitlines()) if records else None
    if counts is None:
        return _base(
            kind="structure",
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={"format": suffix.lstrip(".") or "mol"},
            omission_reason="structure_unreadable",
        )
    return _base(
        kind="structure",
        version_id=version_id,
        artifact_id=artifact_id,
        complete=True,
        summary=_molecules(
            suffix.lstrip(".") or "mol",
            len(records),
            {"atom_count": counts[0], "bond_count": counts[1]},
        ),
    )


def adapt_artifact(
    path: str | Path | None,
    *,
    filename: str,
    content_type: str = "",
    version_id: str,
    artifact_id: str,
) -> dict[str, Any] | None:
    """Run the required adapter, or None when the artifact needs none."""

    kind = classify_artifact(filename, content_type)
    if kind is None:
        return None
    if not path:
        return _base(
            kind=kind,
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={},
            omission_reason="artifact_bytes_missing",
        )
    resolved = Path(path)
    if not resolved.is_file():
        return _base(
            kind=kind,
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={},
            omission_reason="artifact_bytes_missing",
        )
    try:
        if kind == "table":
            return adapt_table(resolved, version_id=version_id, artifact_id=artifact_id)
        if kind == "pdf":
            return adapt_pdf(resolved, version_id=version_id, artifact_id=artifact_id)
        if kind == "image":
            return adapt_image(resolved, version_id=version_id, artifact_id=artifact_id)
        return adapt_structure(resolved, version_id=version_id, artifact_id=artifact_id)
    except Exception:  # noqa: BLE001
        # Deliberately broad. An adapter parses agent-authored files, so its
        # failure modes are open-ended: a CSV field over the 128 KiB csv module
        # limit raises `_csv.Error`, a .mol whose counts line starts with a
        # superscript digit raises `ValueError` from `int()`, and a scalar JSON
        # body used to raise `AttributeError`. `except OSError` caught none of
        # them, and `collect_turn_evidence` calls this unguarded, so ONE
        # malformed artifact propagated out through the completion gate --
        # where gateway.py swallows it into `gate = None` and the turn ships
        # with no review at all.
        #
        # An adapter that cannot read a file must say so, which is what this
        # record does: incomplete coverage forces `complete: False` on the
        # snapshot, which is what makes the turn honestly unverifiable rather
        # than silently unreviewed.
        return _base(
            kind=kind,
            version_id=version_id,
            artifact_id=artifact_id,
            complete=False,
            summary={},
            omission_reason="artifact_unreadable",
        )
