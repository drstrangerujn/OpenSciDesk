"""Bounded worksheet and assay previews. Source paths are resolved by the caller."""

from __future__ import annotations

import csv
import gzip
import io
import math
import os
import re
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from xml.parsers import expat
from zipfile import _ECD_ENTRIES_TOTAL, _ECD_SIZE, ZipFile, _EndRecData

from openai4s.server import artifact_workbench as wb
from openai4s.server.preview_engine import file_identity

from .budget import bounded_payload

_SAMPLE_ROWS = 10_000
_SAMPLE_CELLS = 250_000
_TEXT_BYTES = 16 * 1024 * 1024
_WELL = re.compile(r"([A-P])0*([1-9]|1[0-9]|2[0-4])$", re.I)


def _table_cache():
    """The shared bounded parse cache (owned by ``preview.routes``).

    Imported lazily so this module stays importable standalone; by the time
    any preview renders, ``openscidesk.preview.routes`` is fully loaded.
    """

    from . import routes

    return routes.TABLE_CACHE


def _stat_source_key(path) -> tuple[str, int, int] | None:
    """Stable identity for a parsed table, safe for descriptor paths.

    ``/proc/self/fd/<n>`` names a transient descriptor; ``stat`` resolves to
    the underlying file's ``(st_dev, st_ino)`` so the cache can never serve
    one file's rows under a recycled descriptor number.
    """

    try:
        with open(path, "rb") as handle:
            device = os.fstat(handle.fileno()).st_dev
            return file_identity("pstat:%x" % device, handle)
    except OSError:
        return None


def _entry_size(entry) -> int:
    """Rough resident size of one ``(meta, rows, plate)`` parse cache entry."""

    _meta, rows, _plate = entry
    size = 256
    if isinstance(rows, wb.PreparedTable):
        return size + rows.nbytes
    for row in rows:
        size += 56 + 8 * len(row)
        for cell in row:
            size += len(cell) + 41
    return size


def _read_entry(path, *, filename, sheet, sheet_id):
    meta, rows = read_table(path, filename=filename, sheet=sheet, sheet_id=sheet_id)
    return meta, rows, _plate(rows)


def _bad(message, status=400):
    return wb.WorkbenchError(status, message, "invalid_table")


def _sample(source):
    rows = []
    cells = 0
    size = 0
    for values in source:
        row = ["" if value is None else str(value) for value in values]
        if len(row) > wb.MAX_WORKBENCH_TABLE_COLUMNS:
            raise _bad("table exceeds the supported column count", 413)
        cells += max(len(row), len(rows[0]) if rows else 0)
        size += sum(len(v.encode("utf-8", "replace")) for v in row)
        if len(rows) > _SAMPLE_ROWS or cells > _SAMPLE_CELLS or size > _TEXT_BYTES:
            if not rows:
                raise _bad("table header exceeds preview budget", 413)
            return rows, False
        rows.append(row)
    return rows, True


def _sheet_index(names, selection):
    if not names:
        raise _bad("workbook has no worksheets")
    if selection is None or selection == "":
        return 0
    value = str(selection)
    if value.isascii() and value.isdecimal() and len(value) <= 6:
        index = int(value)
        if index < len(names):
            return index
    if value in names:
        return names.index(value)
    raise _bad("unknown worksheet")


def checked_zip(stream, max_entries):
    """Bound ZipFile's eager central-directory allocation (including ZIP64)."""
    directory = _EndRecData(stream)
    if (
        not directory
        or directory[_ECD_ENTRIES_TOTAL] > max_entries
        or directory[_ECD_SIZE] > max_entries * 1024
    ):
        raise ValueError("ZIP inventory exceeds preview budget")
    return ZipFile(stream)


def _xls_value(xlrd, cell, datemode):
    """The cell as the XLSX reader gives it.

    XLS keeps dates, booleans and errors as plain numbers next to a cell type.
    Without the type, a date reads 45356.0 and #N/A reads 42.
    """
    value = cell.value
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(value, "#ERROR!")
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return bool(value)
    # Excel's last day, 9999-12-31, is number 2958465.
    if cell.ctype == xlrd.XL_CELL_DATE and 0 <= value < 2_958_466:
        elapsed = timedelta(milliseconds=round(value * 86_400_000))
        if elapsed < timedelta(days=1):
            return (datetime.min + elapsed).time()
        # The first days of the calendar are durations such as 36:00, not
        # dates in January 1900.
        if elapsed < timedelta(days=60):
            return elapsed
        start = datetime(1904, 1, 1) if datemode else datetime(1899, 12, 30)
        # The 1904 calendar can pass the last year that datetime knows.
        return start + elapsed if elapsed <= datetime.max - start else value
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return int(value)
    return value


def _workbook(path, name, selection):
    raw = wb._bounded_snapshot_bytes(path)
    if name.endswith(".xls"):
        if raw.startswith(b"PK"):
            raise _bad("expected an OLE/BIFF workbook")
        try:
            import xlrd
        except ImportError as exc:
            raise _bad("XLS preview requires xlrd", 415) from exc
        book = xlrd.open_workbook(file_contents=raw, on_demand=True)
        try:
            names = book.sheet_names()
            index = _sheet_index(names, selection)
            sheet = book.sheet_by_index(index)
            if sheet.ncols > wb.MAX_WORKBENCH_TABLE_COLUMNS:
                raise _bad("worksheet is too wide", 413)
            rows, full = _sample(
                [_xls_value(xlrd, cell, book.datemode) for cell in sheet.row(i)]
                for i in range(sheet.nrows)
            )
            return names, index, rows, full, max(0, sheet.nrows - 1)
        finally:
            book.release_resources()

    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise _bad("XLSX preview requires openpyxl", 415) from exc
    with checked_zip(io.BytesIO(raw), 2048) as archive:
        parts = archive.infolist()
        if len(parts) > 2048 or sum(p.file_size for p in parts) > 64 * 1024**2:
            raise _bad("expanded workbook exceeds preview budget", 413)
        # Reject DTDs before the optional reader chooses its XML backend.
        wide_sheets = set()
        for part in parts:
            # A missing or false dimension hint must not silently clip columns
            # beyond the bounded openpyxl row. Record the affected sheet only.
            parser = None
            if part.filename.startswith("xl/worksheets/") and part.filename.endswith(
                ".xml"
            ):
                parser = expat.ParserCreate(namespace_separator=" ")

                def start(tag, attrs):
                    if tag.rsplit(" ", 1)[-1] != "c" or not attrs.get("r"):
                        return
                    address = re.fullmatch(r"([A-Z]{1,3})[0-9]{1,7}", attrs["r"])
                    if address is None:
                        raise _bad("invalid cell address")
                    letters = address[1]
                    col = 0
                    for letter in letters:
                        col = col * 26 + ord(letter) - 64
                    if col > wb.MAX_WORKBENCH_TABLE_COLUMNS:
                        wide_sheets.add(part.filename)

                parser.StartElementHandler = start
            if part.filename.lower().endswith((".xml", ".rels")):
                with archive.open(part) as stream:
                    tail = b""
                    while block := stream.read(64 * 1024):
                        text = tail + block.replace(b"\0", b"").upper()
                        if b"<!DOCTYPE" in text or b"<!ENTITY" in text:
                            raise _bad("XML declarations are unsupported")
                        if parser:
                            parser.Parse(block, False)
                        tail = text[-10:]
                    if parser:
                        parser.Parse(b"", True)
    book = load_workbook(
        io.BytesIO(raw), read_only=True, data_only=True, keep_links=False
    )
    try:
        sheets = book.worksheets
        names = [s.title for s in sheets]
        index = _sheet_index(names, selection)
        sheet = sheets[index]
        if (
            sheet._worksheet_path in wide_sheets
            or (sheet.max_column or 0) > wb.MAX_WORKBENCH_TABLE_COLUMNS
        ):
            raise _bad("worksheet is too wide", 413)
        # Sheet dimensions are producer hints, sometimes A1:A1 for an entire
        # export. Count actual rows; an exhausted sample has an unknown total.
        sheet.reset_dimensions()

        # Bound openpyxl's rectangular allocation even for invalid dimensions.
        # Drop artificial right padding before applying the real cell budget.
        def values():
            for row in sheet.iter_rows(
                max_col=wb.MAX_WORKBENCH_TABLE_COLUMNS + 1, values_only=True
            ):
                if row[-1] is not None:
                    raise _bad("worksheet is too wide", 413)
                end = len(row) - 1
                while end and row[end - 1] is None:
                    end -= 1
                yield row[:end]

        rows, full = _sample(values())
        return names, index, rows, full, max(0, len(rows) - 1) if full else None
    finally:
        book.close()


def _delimited(path, name):
    opener = gzip.open if name.endswith(".gz") else open
    delimiter = "\t" if name.endswith((".tsv", ".tsv.gz", ".tab")) else ","
    with opener(path, "rb") as stream:

        def lines():
            consumed = 0
            while True:
                raw = stream.readline(1_048_577)
                if not raw:
                    break
                if len(raw) > 1_048_576 or consumed + len(raw) > 32 * 1024**2:
                    raise _bad("delimited input exceeds preview read budget", 413)
                yield raw.decode("utf-8-sig" if consumed == 0 else "utf-8", "replace")
                consumed += len(raw)

        return _sample(csv.reader(lines(), delimiter=delimiter))


def _parquet_preview(path):
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise _bad("Parquet preview requires pyarrow", 415) from exc
    with path.open("rb") as stream:
        # Limit the footer before asking Arrow to allocate/decode its metadata.
        stream.seek(-8, 2)
        footer = stream.read(8)
        if footer[4:] != b"PAR1" or int.from_bytes(footer[:4], "little") > 8 * 1024**2:
            raise _bad("invalid or oversized parquet footer", 413)
        stream.seek(0)
        pf = pq.ParquetFile(
            stream,
            thrift_string_size_limit=8 * 1024**2,
            thrift_container_size_limit=250_000,
        )
        md = pf.metadata
        names = pf.schema_arrow.names
        if any(pa.types.is_nested(field.type) for field in pf.schema_arrow):
            raise _bad("nested parquet columns are unsupported", 415)
        if (
            not names
            or len(names) != md.num_columns
            or md.num_columns > wb.MAX_WORKBENCH_TABLE_COLUMNS
            or md.num_row_groups > 8192
        ):
            raise _bad("unsupported parquet shape", 413)

        def values():
            yield names
            read_bytes = 0
            for i in range(md.num_row_groups):
                group = md.row_group(i)
                group_bytes = 0
                for j in range(group.num_columns):
                    col = group.column(j)
                    if col.file_path:
                        raise _bad("external parquet columns are unsupported")
                    if col.total_uncompressed_size < 0:
                        raise _bad("invalid parquet column size")
                    group_bytes += col.total_uncompressed_size
                read_bytes += group_bytes
                if read_bytes > wb.MAX_WORKBENCH_PARQUET_DECODED_BYTES:
                    return
                # An encoded dictionary entry can be repeated in every row.
                # Bound the worst-case text expansion of a single Arrow batch.
                batch_size = max(1, min(128, _TEXT_BYTES // max(1, group_bytes)))
                for batch in pf.iter_batches(
                    batch_size=batch_size, row_groups=[i], use_threads=False
                ):
                    columns = batch.columns
                    for r in range(batch.num_rows):
                        yield [col[r].as_py() for col in columns]

        rows, full = _sample(values())
        return rows, full and len(rows) - 1 == md.num_rows, md.num_rows


def read_table(path, *, filename=None, sheet=None, sheet_id=None):
    """Return metadata and bounded string rows (including the header)."""
    path = Path(path)
    name = (filename or path.name).lower()
    selection = sheet_id if sheet_id not in (None, "") else sheet
    try:
        if name.endswith((".xlsx", ".xls")):
            names, index, rows, full, total = _workbook(path, name, selection)
        else:
            names = ["Table"]
            index = _sheet_index(names, selection)
            if name.endswith(".parquet"):
                rows, full, total = _parquet_preview(path)
            elif name.endswith((".csv", ".csv.gz", ".tsv", ".tsv.gz", ".tab")):
                rows, full = _delimited(path, name)
                total = max(0, len(rows) - 1) if full else None
            else:
                raise _bad("unsupported table format", 415)
    except wb.WorkbenchError:
        raise
    except Exception as exc:
        raise _bad("could not read table") from exc
    count = max(0, len(rows) - 1)
    meta = {
        "sheets": [{"sheet_id": str(i), "name": n} for i, n in enumerate(names)],
        "sheet_id": str(index),
        "sheet_name": names[index],
        "row_count": total if total is not None else count,
        "exact_count": total is not None,
        "sample_rows": count,
        "sample_scope": "full" if full else "sampled",
    }
    return meta, rows


def _number(value):
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def _plate(rows):
    if not rows:
        return None
    header = [v.strip().lower() for v in rows[0]]

    def column(*names):
        return next((header.index(k) for k in names if k in header), None)

    well_col = column("well", "well_id", "well position", "孔位", "孔号")
    signal = column(
        "od", "od450", "od 450", "absorbance", "signal", "value", "读数", "吸光度"
    )
    dose = column("conc", "concentration", "dose", "浓度", "标准浓度")
    sample = column("sample", "sample_id", "sample name", "样本", "样品")
    role = column("type", "sample type", "well type", "类型")
    wells = {}
    groups = defaultdict(list)
    curve = defaultdict(list)
    layout = None
    if signal is not None and (well_col is not None or dose is not None):
        for row in rows[1:]:

            def value(i):
                return row[i].strip() if i is not None and i < len(row) else ""

            y = _number(value(signal))
            x = _number(value(dose))
            group = (value(sample), x)
            if y is not None:
                if group[0] or group[1] is not None:
                    groups[group].append(y)
                if x is not None and (
                    role is None
                    or value(role).lower()
                    in {"standard", "std", "calibrator", "标准", "标准品"}
                ):
                    curve[x].append(y)
            match = _WELL.fullmatch(value(well_col))
            if match:
                wells[f"{match[1].upper()}{int(match[2])}"] = y
        if wells:
            layout = 384 if any(w[0] > "H" or int(w[1:]) > 12 for w in wells) else 96
    else:
        for n, letters in ((24, "ABCDEFGHIJKLMNOP"), (12, "ABCDEFGH")):
            if [_number(v) for v in header[1 : 1 + n]] != list(range(1, n + 1)):
                continue
            grid = {
                r[0].strip().upper(): r
                for r in rows[1:]
                if r and r[0].strip().upper() in set(letters)
            }
            if set(grid) != set(letters):
                continue
            layout = n * len(letters)
            for letter in letters:
                row = grid[letter]
                for i in range(1, n + 1):
                    wells[f"{letter}{i}"] = _number(row[i]) if i < len(row) else None
            break
    if not wells and not curve:
        return None
    replicates = []
    for key, values in groups.items():
        if len(values) > 1 and len(replicates) < 384:
            mean = statistics.mean(values)
            cv = statistics.stdev(values) / abs(mean) * 100 if mean else None
            replicates.append(
                {
                    "group": key[0] or str(key[1]),
                    "concentration": key[1],
                    "n": len(values),
                    "mean": mean,
                    "cv_percent": cv if cv is not None and math.isfinite(cv) else None,
                    "cv_above_20_percent": cv > 20 if cv is not None else None,
                }
            )
    points = [
        {"concentration": x, "mean": statistics.mean(ys), "n": len(ys)}
        for x, ys in sorted(curve.items())
    ]
    ys = [p["mean"] for p in points]
    direction = "insufficient"
    if len(ys) >= 2:
        if max(ys) == min(ys):
            direction = "constant"
        elif all(a <= b for a, b in zip(ys, ys[1:])):
            direction = "increasing"
        elif all(a >= b for a, b in zip(ys, ys[1:])):
            direction = "decreasing"
        else:
            direction = "nonmonotonic"
    return {
        "plate_size": layout,
        "layout_inferred": well_col is not None and layout is not None,
        "wells": wells,
        "replicates": replicates,
        "standard_curve": {
            "points": points[:384],
            "dose_count": len(points),
            "source": "standard rows" if role is not None else "all observed doses",
            "monotonicity": direction,
        },
    }


def table_meta(path, **kwargs):
    meta, rows = read_table(
        path,
        filename=kwargs.get("filename"),
        sheet=kwargs.get("sheet"),
        sheet_id=kwargs.get("sheet_id"),
    )
    return bounded_payload({**meta, "columns": rows[0] if rows else []})


def inspect_table(path, **kwargs):
    # ``_cache_key`` arrives from the preview routes (verified artifact/path
    # identity); direct callers fall back to the file's stat identity. The
    # parse is cached per (source, sheet); every JSON key below is unchanged.
    cache_key = kwargs.pop("_cache_key", None)
    if cache_key is None:
        cache_key = _stat_source_key(path)
    sheet = kwargs.get("sheet")
    sheet_id = kwargs.get("sheet_id")

    def loader():
        meta, rows, plate = _read_entry(
            path, filename=kwargs.get("filename"), sheet=sheet, sheet_id=sheet_id
        )
        return meta, wb.PreparedTable(rows), plate

    if cache_key is None:
        # An identity the cache cannot trust (unstat-able path): parse once.
        meta, table, plate = loader()
    else:
        selection = sheet_id if sheet_id not in (None, "") else sheet
        meta, table, plate = _table_cache().parsed_entry(
            (
                str(cache_key[0]),
                "" if selection is None else str(selection),
                cache_key[1],
                cache_key[2] if len(cache_key) > 2 else 0,
            ),
            loader,
            measure=_entry_size,
            largest=wb.MAX_CACHED_TABLE_BYTES,
        )
    page = table.query(
        sort=str(kwargs.get("sort") or ""),
        descending=str(kwargs.get("dir", "")).lower() == "desc"
        or kwargs.get("descending") in (True, "true", "1"),
        filters=kwargs.get("filters"),
        offset=int(kwargs.get("offset", 0)),
        limit=int(kwargs.get("limit", 50)),
    )
    return bounded_payload({**meta, **page, "plate": plate})
