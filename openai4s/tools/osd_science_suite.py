"""Native OpenSciDesk scientific inspection, document and handoff tools."""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import os
import shutil
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

from openai4s.tools.base import Tool
from openai4s.tools.taxonomy import RUNTIME_MUTATION, WORKSPACE_WRITE

_TEXT = {"type": "string", "minLength": 1}
_BOOL = {"type": "boolean"}
_OBJECT = {"type": "object", "additionalProperties": True}
_STRINGS = {"type": "array", "items": _TEXT}
_RECORDS = {"type": "array", "items": _OBJECT, "maxItems": 10000}
_CHECKS = (
    "contingency",
    "paired_design",
    "pseudoreplication",
    "complex_survey",
    "survival",
    "elisa_4pl",
    "multiple_testing",
)
_MAX_DATA = 64 * 1024 * 1024
_MAX_ROWS = 100000


def _schema(properties, *required):
    return {"properties": properties, "required": list(required)}


def _files(context):
    from openai4s.host.files import WorkspaceFileService

    return WorkspaceFileService(
        data_dir=Path(context["workspace"]),
        frame_id=lambda: context["frame_id"],
        workspace=lambda: context["workspace"],
    )


@contextmanager
def _source(context, raw, *, suffixes=(), limit=None):
    """Keep the validated inode pinned while pathname-only parsers consume it."""
    with _files(context).open_verified_read(raw) as opened:
        filename = Path(opened.relative).name
        if suffixes and not filename.lower().endswith(suffixes):
            raise ValueError("unsupported file extension")
        if limit is not None and opened.size_bytes > limit:
            raise ValueError("source exceeds the inspection size limit")
        with tempfile.TemporaryDirectory() as directory:
            alias = Path(directory) / filename
            if limit is not None:
                # Some document readers resolve paths or spawn a system helper.
                # Give those readers a bounded, private snapshot.
                with alias.open("wb") as target:
                    remaining = limit
                    while chunk := opened.handle.read(min(1024 * 1024, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise ValueError("source exceeds the inspection size limit")
                        target.write(chunk)
                yield alias
                return
            fd = opened.handle.fileno()
            for base in ("/proc/self/fd", "/dev/fd"):
                descriptor = Path(base) / str(fd)
                if descriptor.exists():
                    alias.symlink_to(descriptor)
                    break
            else:
                raise ValueError("verified file descriptors are unavailable")
            yield alias


def _publish(context, destination, source):
    """Publish completed output through a pinned, policy-checked parent."""
    with _files(context).secure_parent(destination, create_parents=True) as parent:
        if parent.target_metadata() is not None:
            with parent.open_verified_read():
                pass
        fd, staged = parent.create_staged(suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as writer, source.open("rb") as reader:
                shutil.copyfileobj(reader, writer)
            parent.publish(staged)
        finally:
            parent.discard(staged)
        return parent.target_relative


class _ScienceTool(Tool):
    def execute(self, runtime, arguments):
        return runtime.invoke(self.host_method, dict(arguments))


class _PathTool(_ScienceTool):
    requires_approval = False
    secret_path_key = permission_target_key = resource_target_key = "path"
    resource_key_prefix = "workspace"
    screen_untrusted_output = True


def _pandas():
    try:
        import pandas as pd
    except ImportError as exc:
        raise ValueError("statistical table analysis requires pandas") from exc
    return pd


def _bounded_archive(path):
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        if len(members) > 20000 or sum(m.file_size for m in members) > _MAX_DATA:
            raise ValueError(
                "uncompressed workbook or document exceeds inspection limit"
            )


def _json_table(value):
    pd = _pandas()
    if isinstance(value, dict):
        rows = max(
            (len(v) if isinstance(v, list) else 0 for v in value.values()), default=0
        )
        columns = len(value)
    elif isinstance(value, list):
        rows = len(value)
        if rows > _MAX_ROWS:
            raise ValueError("table dimensions exceed inspection limit")
        columns = 0
        keys = set()
        for row in value:
            if isinstance(row, dict):
                keys.update(row)
                columns = max(columns, len(keys))
            elif isinstance(row, list):
                columns = max(columns, len(row))
            else:
                raise ValueError("JSON table rows must be records or arrays")
            if columns > 1024 or rows * columns > 2000000:
                raise ValueError("table dimensions exceed inspection limit")
    else:
        raise ValueError("expected JSON table rows or columns")
    if rows > _MAX_ROWS or columns > 1024 or rows * columns > 2000000:
        raise ValueError("table dimensions exceed inspection limit")
    return pd.DataFrame(value)


def _dataframe(path):
    """Read one complete bounded table. Never compare a sample as a population."""
    pd = _pandas()
    name = path.name.lower()
    if name.endswith((".csv", ".tsv", ".csv.gz", ".tsv.gz")):
        with (gzip.open if name.endswith(".gz") else open)(path, "rb") as source:
            if name.endswith(".gz"):
                # Check the expanded size before asking pandas to allocate.
                count = 0
                while block := source.read(65536):
                    count += len(block)
                    if count > _MAX_DATA:
                        raise ValueError("expanded table exceeds inspection limit")
                source.seek(0)
            from io import TextIOWrapper

            delimiter = "\t" if ".tsv" in name else ","
            reader = TextIOWrapper(source, encoding="utf-8-sig", newline="")
            try:
                header = next(csv.reader(reader, delimiter=delimiter), [])
            finally:
                reader.detach()
            if not 0 < len(header) <= 1024:
                raise ValueError("invalid number of table columns")
            source.seek(0)
            row_limit = min(_MAX_ROWS, 2000000 // len(header))
            table = pd.read_csv(source, sep=delimiter, nrows=row_limit + 1)
            if len(table) > row_limit:
                raise ValueError("table dimensions exceed inspection limit")
    elif name.endswith((".xls", ".xlsx")):
        if name.endswith(".xlsx"):
            _bounded_archive(path)
        table = pd.read_excel(path, nrows=_MAX_ROWS + 1)
    elif name.endswith(".parquet"):
        try:
            from pyarrow.parquet import ParquetFile
        except ImportError as exc:
            raise ValueError("Parquet analysis requires pyarrow") from exc
        with path.open("rb") as handle:
            parquet = ParquetFile(handle)
            metadata = parquet.metadata
            if (
                metadata.num_rows > _MAX_ROWS
                or sum(
                    metadata.row_group(i).total_byte_size
                    for i in range(metadata.num_row_groups)
                )
                > _MAX_DATA
            ):
                raise ValueError("Parquet table exceeds inspection limit")
            table = parquet.read().to_pandas()
    elif name.endswith(".json"):
        data = json.loads(path.read_text("utf-8"))
        table = _json_table(data.get("rows", data) if isinstance(data, dict) else data)
    else:
        raise ValueError("unsupported table format")
    if len(table) > _MAX_ROWS or len(table.columns) > 1024:
        raise ValueError("table dimensions exceed inspection limit")
    return table


def _column(table, spec, key, candidates):
    if key in spec:
        if spec[key] not in table.columns:
            raise ValueError(f"{key} names an absent column")
        return spec[key]
    lookup = {str(c).lower(): c for c in table.columns}
    return next((lookup[c] for c in candidates if c in lookup), None)


def _numbers(values, *, nonnegative=False):
    if isinstance(values, (str, dict)):
        raise ValueError("numeric observations must be an array")
    result = [float(n) for n in values]
    if any(not math.isfinite(n) or (nonnegative and n < 0) for n in result):
        raise ValueError("invalid numeric observations")
    return result


def _check_stat(kind, table, spec):
    """Return (assessable, findings). Each result preserves the observed value."""
    pd = _pandas()
    findings = []

    def flag(message, **metrics):
        findings.append({"check_type": kind, "message": message, **metrics})

    if kind == "contingency":
        counts = spec.get("counts", spec.get("contingency_table"))
        if counts is None:
            r = _column(table, spec, "row_column", ())
            c = _column(table, spec, "column_column", ())
            if r is None or c is None:
                return False, []
            if table[r].nunique() * table[c].nunique() > 100000:
                raise ValueError("contingency table exceeds inspection limit")
            counts = pd.crosstab(table[r], table[c]).values.tolist()
        cells = [_numbers(row, nonnegative=True) for row in counts]
        if (
            len(cells) < 2
            or len(cells[0]) < 2
            or any(len(row) != len(cells[0]) for row in cells)
            or any(not n.is_integer() for row in cells for n in row)
        ):
            raise ValueError(
                "counts must be a rectangular contingency table of integer frequencies"
            )
        rows = [sum(row) for row in cells]
        cols = [sum(col) for col in zip(*cells)]
        if min(*rows, *cols) <= 0:
            raise ValueError("each contingency margin must be positive")
        try:
            from scipy.stats.contingency import expected_freq
        except ImportError:
            minimum = min(rows) * min(cols) / sum(rows)
        else:
            minimum = float(expected_freq(cells).min())
        if minimum < 5:
            flag(
                "Small expected count. Consider Fisher's exact test or an exact "
                "contingency test.",
                min_expected=minimum,
            )
    elif kind in {"paired_design", "pseudoreplication"}:
        subject = _column(
            table,
            spec,
            "subject_column",
            ("subject_id", "patient_id", "donor_id", "participant_id"),
        )
        if subject is None:
            return False, []
        observed = table[subject].dropna()
        units = int(observed.nunique())
        independent = spec.get(
            "independent", spec.get("analysis") in ("unpaired", "independent")
        )
        if kind == "paired_design":
            group = _column(
                table,
                spec,
                "group_column",
                ("condition", "timepoint", "visit", "group"),
            )
            if group is None:
                return False, []
            paired = int(
                (table.groupby(subject, observed=True)[group].nunique() > 1).sum()
            )
            if paired and independent:
                flag(
                    "Subjects span conditions in an unpaired analysis.",
                    paired_subjects=paired,
                )
            elif paired and "independent" not in spec and "analysis" not in spec:
                return False, []
        elif len(observed) > units:
            if independent:
                flag(
                    "Repeated observations are being counted as independent units.",
                    rows=len(observed),
                    independent_units=units,
                )
            elif "independent" not in spec and "analysis" not in spec:
                flag(
                    "Repeated unit IDs. Verify the independent N against the analysis "
                    "design.",
                    rows=len(observed),
                    unique_units=units,
                )
    elif kind == "complex_survey":
        columns = {str(c).upper() for c in table.columns} | {
            str(c).upper() for c in spec.get("columns", [])
        }
        if (
            not spec.get("complex_survey")
            and not any(c.startswith(("WTMEC", "SDMV", "SEQN")) for c in columns)
            and str(spec.get("survey", "")).upper() != "NHANES"
            and spec.get("check_type") != kind
        ):
            return False, []
        missing = [
            x
            for x in ("WTMEC", "SDMVPSU", "SDMVSTRA")
            if not any(c.startswith(x) for c in columns)
        ]
        if missing or spec.get("weighted") is False:
            flag(
                "Confirm survey weights, strata, and primary sampling units for "
                "the analytic subsample.",
                missing=missing,
                weighted=spec.get("weighted"),
            )
    elif kind == "survival":
        events = spec.get("events")
        if events is None:
            column = _column(
                table, spec, "event_column", ("event", "event_observed", "death")
            )
            if column is None:
                return False, []
            observed = _numbers(table[column].dropna())
            if any(n not in (0, 1) for n in observed):
                raise ValueError("event indicator must be binary")
            events = sum(observed)
        variables = spec.get("n_predictors", spec.get("n_variables"))
        if variables is None:
            return False, []
        events, variables = _numbers([events, variables], nonnegative=True)
        if not variables.is_integer() or not events.is_integer() or variables <= 0:
            raise ValueError(
                "survival check needs an event count and positive parameter count"
            )
        epv = events / variables
        if epv < 10:
            flag("Fewer than ten events per fitted parameter.", events_per_variable=epv)
    elif kind == "elisa_4pl":
        concentration = _column(
            table,
            spec,
            "concentration_column",
            ("standard_concentration", "concentration"),
        )
        signal = _column(table, spec, "signal_column", ("od", "absorbance", "signal"))
        sample = _column(table, spec, "sample_column", ("sample_id", "sample"))
        backcalc = _column(
            table,
            spec,
            "backcalc_column",
            (
                "backcalculated",
                "back_calculated",
                "backcalc",
                "backcalculated_concentration",
            ),
        )
        samples = spec.get("replicates", {})
        if sample is not None and backcalc is not None:
            samples = {
                str(key): group.dropna()
                for key, group in table.groupby(sample, observed=True)[backcalc]
            }
        values = spec.get("cv_percent", [])
        cvs = _numbers(
            [values] if isinstance(values, (int, float)) else values, nonnegative=True
        )
        if not isinstance(samples, dict):
            raise ValueError("replicates must map sample IDs to observations")
        from statistics import mean, stdev

        for key, values in samples.items():
            obs = _numbers(values)
            if len(obs) >= 2 and mean(obs):
                cv = 100 * stdev(obs) / abs(mean(obs))
                if cv > 20:
                    flag(
                        "Replicate back-calculation CV exceeds 20%.",
                        sample=str(key),
                        cv_percent=cv,
                    )
        if any(cv > 20 for cv in cvs):
            flag("Back-calculation CV exceeds 20%.", max_cv_percent=max(cvs))
        signals = spec.get("standard_signals")
        if concentration is not None and signal is not None:
            role = _column(
                table, spec, "role_column", ("well_type", "type", "sample_type")
            )
            standards = (
                table
                if role is None
                else table[
                    table[role]
                    .astype(str)
                    .str.lower()
                    .isin(("standard", "std", "calibrator"))
                ]
            )
            pairs = (
                standards[[concentration, signal]]
                .dropna()
                .apply(pd.to_numeric, errors="raise")
            )
            signals = pairs.groupby(concentration, sort=True)[signal].mean().tolist()
        if signals is not None:
            series = _numbers(signals)
            changes = [b - a for a, b in zip(series, series[1:])]
            if any(n > 0 for n in changes) and any(n < 0 for n in changes):
                flag(
                    "Standard curve changes direction. Inspect points for a hook "
                    "effect."
                )
        if not (samples or cvs or (signals is not None and len(signals) >= 3)):
            return False, []
    elif kind == "multiple_testing":
        values = spec.get("p_values")
        if values is None:
            column = _column(table, spec, "p_column", ("p_value", "pvalue", "p"))
            if column is None:
                return False, []
            values = table[column].dropna()
        values = _numbers(values)
        if any(not 0 <= n <= 1 for n in values):
            raise ValueError("p-values must lie in [0, 1]")
        adjusted = spec.get(
            "adjusted",
            any(
                str(c).lower() in ("padj", "qvalue", "p_adjusted", "fdr")
                for c in table.columns
            ),
        )
        if len(values) > 1 and not adjusted:
            flag(
                "Multiple p-values without a declared multiplicity adjustment.",
                tests=len(values),
            )
    return True, findings


class StatSanityTool(_PathTool):
    name = host_method = "stat_sanity"
    description = (
        "Check a bounded workspace table or JSON design spec. spec may "
        "contain rows, counts, "
        "subject_column/group_column with analysis='unpaired', "
        "columns/weighted, events/n_predictors, "
        "replicates/standard_signals, or p_values/adjusted."
    )
    parameters = _schema(
        {"check_type": {"enum": ["auto", *_CHECKS]}, "path": _TEXT, "spec": _OBJECT}
    )

    @classmethod
    def run_host(cls, context, arguments):
        spec = dict(arguments.get("spec", {}))
        if "path" in arguments:
            with _source(context, arguments["path"], limit=_MAX_DATA) as path:
                if path.suffix.lower() == ".json":
                    loaded = json.loads(path.read_text("utf-8"))
                    if isinstance(loaded, dict):
                        spec = {**loaded, **spec}
                        table = _json_table(spec.get("rows", []))
                    else:
                        table = _json_table(loaded)
                else:
                    table = _dataframe(path)
        else:
            table = _json_table(spec.get("rows", []))
        kind = arguments.get("check_type", spec.get("check_type", "auto"))
        if kind not in ("auto", *_CHECKS):
            raise ValueError("unknown statistical check")
        assessed, missing, findings = [], [], []
        reasons: dict[str, str] = {}
        for name in _CHECKS if kind == "auto" else [kind]:
            try:
                ok, notes = _check_stat(name, table, {**spec, "check_type": kind})
            except ValueError as exc:
                if kind != "auto":
                    raise
                missing.append(name)
                reasons[name] = str(exc)
                continue
            (assessed if ok else missing).append(name)
            findings.extend(notes)
        result = {
            "check_type": kind,
            "assessed": assessed,
            "not_assessable": missing,
            "findings": findings,
        }
        if reasons:
            result["not_assessable_reasons"] = reasons
        return result


class ArtifactSchemaDiffTool(_PathTool):
    name = host_method = "artifact_schema_diff"
    description = (
        "Compare complete bounded workspace tables, including numeric "
        "quartiles and category cardinalities."
    )
    parameters = _schema({"left": _TEXT, "right": _TEXT}, "left", "right")
    secret_path_key = permission_target_key = resource_target_key = "left"

    @classmethod
    def run_host(cls, context, arguments):
        pd = _pandas()
        tables = []
        for key in ("left", "right"):
            with _source(context, arguments[key], limit=_MAX_DATA) as path:
                tables.append(_dataframe(path))
        left, right = tables
        dtypes, numeric, categories = {}, {}, {}
        col_sort_key = lambda c: (type(c).__name__, str(c))
        for key in sorted(set(left.columns) & set(right.columns), key=col_sort_key):
            a, b = left[key], right[key]
            if a.dtype != b.dtype:
                dtypes[key] = {"left": str(a.dtype), "right": str(b.dtype)}
            if all(
                pd.api.types.is_numeric_dtype(col)
                and not pd.api.types.is_bool_dtype(col)
                for col in (a, b)
            ):

                def summary(col):
                    vals = col.dropna()
                    metrics = [vals.mean(), *vals.quantile([0.25, 0.5, 0.75]).tolist()]
                    return dict(
                        zip(
                            ("mean", "q25", "median", "q75"),
                            [
                                float(x) if pd.notna(x) and math.isfinite(x) else None
                                for x in metrics
                            ],
                        )
                    )

                old, new = summary(a), summary(b)
                if old != new:
                    numeric[key] = {"left": old, "right": new}
            else:
                old_freq = a.value_counts(normalize=True, dropna=True)
                new_freq = b.value_counts(normalize=True, dropna=True)
                old, new = len(old_freq), len(new_freq)
                drift = float(
                    (old_freq.subtract(new_freq, fill_value=0)).abs().sum() / 2
                )
                if old != new or drift > 1e-12:
                    categories[key] = {
                        "left": old,
                        "right": new,
                        "delta": new - old,
                        "total_variation": drift if old and new else None,
                    }
        return {
            "row_counts": {"left": len(left), "right": len(right)},
            "row_count_delta": len(right) - len(left),
            "added_columns": sorted(
                set(right.columns) - set(left.columns), key=col_sort_key
            ),
            "removed_columns": sorted(
                set(left.columns) - set(right.columns), key=col_sort_key
            ),
            "dtype_changes": dtypes,
            "numeric_shifts": numeric,
            "category_changes": categories,
        }


class CitationVerifyTool(_ScienceTool):
    name = host_method = "citation_verify"
    description = (
        "Resolve one DOI and retrieve Crossref metadata and reported "
        "retraction notices."
    )
    needs_network = screen_untrusted_output = requires_approval = True
    parameters = _schema(
        {"doi": {"type": "string", "minLength": 1, "maxLength": 2048}}, "doi"
    )
    permission_target_default = "api.crossref.org"

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.connectors.crossref_retraction import verify_doi

        return verify_doi(arguments["doi"])


def _records(context, arguments):
    if ("records" in arguments) == ("path" in arguments):
        raise ValueError("provide records or a workspace ledger path")
    if "records" in arguments:
        return arguments["records"]
    with _source(
        context, arguments["path"], suffixes=(".json", ".jsonl"), limit=_MAX_DATA
    ) as path:
        text = path.read_text("utf-8")
        if path.suffix.lower() == ".jsonl":
            records = [json.loads(line) for line in text.splitlines() if line.strip()]
        else:
            records = json.loads(text)
            if isinstance(records, dict):
                records = records.get("entries", records.get("records"))
    if (
        not isinstance(records, list)
        or len(records) > 10000
        or any(not isinstance(r, dict) for r in records)
    ):
        raise ValueError("expected up to 10000 literature records")
    return records


class LiteratureLedgerTool(_PathTool):
    name = host_method = "literature_ledger"
    description = (
        "Deduplicate supplied literature records or a workspace JSON/JSONL"
        " ledger; optionally render BibTeX or RIS."
    )
    parameters = _schema(
        {
            "records": _RECORDS,
            "path": _TEXT,
            "format": {"enum": ["json", "bibtex", "ris"]},
        }
    )

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.connectors.literature_ledger import LiteratureLedger

        ledger = LiteratureLedger()
        ledger.extend(_records(context, arguments))
        fmt = arguments.get("format", "json")
        if fmt == "json":
            return {"count": len(ledger), "entries": ledger.entries}
        content = ledger.export_bibtex() if fmt == "bibtex" else ledger.export_ris()
        return {"count": len(ledger), "format": fmt, "content": content}


class LiteratureMatrixTool(_PathTool):
    name = host_method = "literature_matrix"
    description = (
        "Project supplied paper records into an evidence matrix. "
        "Unreported study details remain null."
    )
    parameters = _schema({"records": _RECORDS, "path": _TEXT})

    @classmethod
    def run_host(cls, context, arguments):
        fields = (
            "design",
            "species_or_cohort",
            "sample_size",
            "intervention_or_exposure",
            "primary_endpoint",
            "effect_size",
            "limitations",
            "evidence_tier",
        )
        rows = []
        for index, item in enumerate(_records(context, arguments), 1):
            study_id = next(
                (
                    item[k]
                    for k in ("study_id", "doi", "pmid", "citekey", "id")
                    if item.get(k)
                ),
                f"study-{index}",
            )
            rows.append({"study_id": study_id, **{k: item.get(k) for k in fields}})
        return {"rows": rows}


class DocxInspectTool(_PathTool):
    name = host_method = "docx_inspect"
    description = (
        "Inspect visible paragraphs and Zotero citation spans in a "
        "workspace Word document."
    )
    parameters = _schema({"path": _TEXT}, "path")

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.documents.docx_service import inspect_docx

        with _source(
            context, arguments["path"], suffixes=(".docx",), limit=_MAX_DATA
        ) as source:
            _bounded_archive(source)
            return {**inspect_docx(source), "path": arguments["path"]}


class DocxEditTool(_PathTool):
    name = host_method = "docx_edit"
    description = (
        "Edit zero-based paragraph indices while preserving Zotero fields."
        " Defaults to a sibling .edited.docx."
    )
    requires_approval = writes_files = True
    read_only = False
    side_effect_class = WORKSPACE_WRITE
    parameters = _schema(
        {
            "path": _TEXT,
            "dst_path": _TEXT,
            "edits": {"type": "object", "additionalProperties": {"type": "string"}},
            "new_style": _TEXT,
        },
        "path",
        "edits",
    )

    @staticmethod
    def permission_target(arguments):
        if arguments.get("dst_path"):
            return arguments["dst_path"]
        src = Path(arguments.get("path") or "document.docx")
        return (
            str(src.with_suffix(".edited.docx")) if src.name else "document.edited.docx"
        )

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.documents.docx_service import edit_docx_paragraphs

        destination = cls.permission_target(arguments)
        if not destination.lower().endswith(".docx"):
            raise ValueError("destination must be a Word document")
        edits = arguments["edits"]
        if any(not k.isascii() or not k.isdecimal() or str(int(k)) != k for k in edits):
            raise ValueError("edits require zero-based paragraph indices")
        with (
            _source(
                context, arguments["path"], suffixes=(".docx",), limit=_MAX_DATA
            ) as source,
            tempfile.TemporaryDirectory() as directory,
        ):
            _bounded_archive(source)
            result_path = Path(directory) / "edited.docx"
            result = edit_docx_paragraphs(
                source,
                result_path,
                {int(k): v for k, v in edits.items()},
                new_style=arguments.get("new_style"),
            )
            result["precheck"]["path"] = arguments["path"]
            result["path"] = _publish(context, destination, result_path)
            return result


class PdfSearchQuoteTool(_PathTool):
    name = host_method = "pdf_search_quote"
    description = (
        "Locate a verbatim quote in a searchable PDF and return page-"
        "numbered text anchors."
    )
    parameters = _schema({"path": _TEXT, "quote": _TEXT}, "path", "quote")

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.documents.pdf_anchor import search_pdf_quote

        with _source(
            context, arguments["path"], suffixes=(".pdf",), limit=_MAX_DATA
        ) as path:
            return search_pdf_quote(path, arguments["quote"])


def _fit_table_page(payload: dict, *, char_budget: int = 18_000) -> dict:
    """Keep table_inspect JSON complete within the tool output budget."""
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return payload
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    if len(rendered) <= char_budget:
        return payload
    offset = int(payload.get("offset") or 0)
    base = {k: v for k, v in payload.items() if k != "rows"}
    fitted: list = []
    # Reserve space for the top-level JSON wrapper and metadata fields.
    used = len(
        json.dumps(
            {
                **base,
                "rows": [],
                "limit": len(rows),
                "next_offset": offset + len(rows),
                "truncated": True,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    for row in rows:
        row_text = json.dumps(row, ensure_ascii=False, indent=2, default=str)
        # Inside `"rows": [...]`, every line gains 2 spaces of indent plus ",\n".
        cost = len(row_text) + 2 * (row_text.count("\n") + 1) + 2
        if used + cost > char_budget:
            break
        fitted.append(row)
        used += cost
    result = dict(payload)
    result["rows"] = fitted
    result["limit"] = len(fitted)
    result["next_offset"] = offset + len(fitted)
    result["truncated"] = len(fitted) < len(rows) or bool(payload.get("truncated"))
    return result


class TableInspectTool(_PathTool):
    name = host_method = "table_inspect"
    description = (
        "Preview a bounded page from a workspace table, workbook sheet or assay plate."
    )
    parameters = _schema(
        {
            "path": _TEXT,
            "sheet_id": _TEXT,
            "sheet": _TEXT,
            "offset": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500},
        },
        "path",
    )

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.preview.tabular import inspect_table

        with _source(context, arguments["path"]) as path:
            page = inspect_table(
                path, **{k: v for k, v in arguments.items() if k != "path"}
            )
        return _fit_table_page(page, char_budget=max(2_000, cls.output_limit - 2_000))


class MatrixInspectTool(_PathTool):
    name = host_method = "matrix_inspect"
    description = (
        "Inspect matrix dimensions, metadata and sampled embeddings in a "
        "workspace matrix file."
    )
    parameters = _schema({"path": _TEXT, "embedding": _TEXT, "color": _TEXT}, "path")

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.preview.matrix import inspect_matrix

        with _source(context, arguments["path"]) as path:
            return inspect_matrix(
                path, **{k: v for k, v in arguments.items() if k != "path"}
            )


def _is_effective_admin(context) -> bool:
    from openai4s import execution_principal

    cfg = context.get("cfg")
    team_mode = bool(getattr(cfg, "team_mode", False))
    principal = execution_principal.current()
    if team_mode:
        if principal is not None:
            return bool(principal.is_admin)
        return context.get("is_admin") is True
    if context.get("is_admin") is False:
        return False
    return True


def _compute_admin(context):
    # The team HTTP surfaces are admin-only. Session ownership is not proof
    # that the current caller is an administrator.
    if getattr(context["cfg"], "team_mode", False) and not _is_effective_admin(context):
        raise PermissionError(
            "compute configuration requires team administrator authority"
        )


# A defined public reference provides a reproducible, passive structure
# prediction without exposing generative models or arbitrary sequence design.
_REFERENCE = "human-insulin-b"
_REFERENCE_MODELS = ["openfold2", "openfold3", "boltz2", "msa-search"]
_MODEL = {"type": "string", "enum": _REFERENCE_MODELS}


class BioNemoCatalogTool(_ScienceTool):
    name = host_method = "bionemo_catalog"
    description = (
        "List native BioNeMo reference structure predictions and the "
        "accepted reference identifier."
    )
    requires_approval = False

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.compute.bionemo_nim import catalog

        _compute_admin(context)
        models = [
            {
                "id": item["id"],
                "native_inference": item["id"] in _REFERENCE_MODELS,
                "references": [_REFERENCE] if item["id"] in _REFERENCE_MODELS else [],
            }
            for item in catalog()
        ]
        return {"models": models}


def _job_key(context, request_id):
    if not context.get("frame_id") or not context.get("project_id"):
        raise ValueError("BioNeMo jobs require a frame and project identity")
    bound = [context["project_id"], context["frame_id"], request_id]
    return "osd.bionemo.job." + hashlib.sha256(json.dumps(bound).encode()).hexdigest()


def _nim_client(context):
    from openscidesk.compute.bionemo_nim import BioNemoNimClient
    from openscidesk.compute.routes import _api_key

    key, _ = _api_key(context["store"])
    if not key:
        raise ValueError("BioNeMo credentials are not configured")
    return BioNemoNimClient(key)


def _nim_outputs(context, directory, result):
    base = Path(directory).resolve()
    for artifact in result.get("artifacts", []):
        relative = artifact["path"]
        source = (base / relative).resolve()
        if not source.is_relative_to(base) or source == base:
            raise ValueError("invalid BioNeMo artifact")
        _publish(context, relative, source)
    return {"request_id": None, "result": None, **result}


class BioNemoInferTool(_ScienceTool):
    name = host_method = "bionemo_infer"
    description = (
        "Submit a structure prediction for a defined reference and return "
        "a scoped job ID or its result."
    )
    needs_network = screen_untrusted_output = requires_approval = True
    writes_files = derived_write_path = True
    read_only = False
    side_effect_class = WORKSPACE_WRITE
    parameters = _schema(
        {"model": _MODEL, "reference": {"enum": [_REFERENCE]}}, "model", "reference"
    )
    permission_target_key = "model"

    @classmethod
    def run_host(cls, context, arguments):
        _compute_admin(context)
        if (
            arguments["reference"] != _REFERENCE
            or arguments["model"] not in _REFERENCE_MODELS
        ):
            raise ValueError("unsupported BioNeMo reference prediction")
        _job_key(context, "")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            sequence = "FVNQHLCGSHLVEALYLVCGERGFFYTPKT"
            payload = {"sequence": sequence}
            if arguments["model"] == "boltz2":
                payload = {
                    "polymers": [{"sequence": sequence, "polymer_type": "protein"}]
                }
            elif arguments["model"] == "openfold3":
                payload = {
                    "inputs": [
                        {"molecules": [{"type": "protein", "sequence": sequence}]}
                    ]
                }
            result = _nim_client(context).invoke(
                arguments["model"],
                payload,
                path,
                max_polls=0,
            )
            if result["status"] == "pending":
                context["store"].set_setting(
                    _job_key(context, result["request_id"]), arguments["model"]
                )
            return _nim_outputs(context, path, result)


class BioNemoPollTool(_ScienceTool):
    name = host_method = "bionemo_poll"
    description = (
        "Fetch status and result for a reference prediction submitted by this frame."
    )
    needs_network = screen_untrusted_output = True
    requires_approval = False
    parameters = _schema(
        {"request_id": {"type": "string", "minLength": 1, "maxLength": 128}},
        "request_id",
    )

    @classmethod
    def run_host(cls, context, arguments):
        _compute_admin(context)
        request_id = arguments["request_id"]
        model = context["store"].get_setting(_job_key(context, request_id))
        if model not in _REFERENCE_MODELS:
            raise ValueError("no matching BioNeMo submission in this frame")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            result = _nim_client(context).poll(model, request_id, path, max_polls=1)
            result["request_id"] = request_id
            # Poll is observational. The result contains the provider data;
            # paths made by the client refer to this temporary inspection only.
            return {"result": None, **result, "artifacts": []}


class ComputeRunbookReadTool(_ScienceTool):
    name = host_method = "compute_runbook_read"
    description = "Read a named compute provider's saved runbook and current revision."
    requires_approval = False
    screen_untrusted_output = True
    parameters = _schema({"provider": _TEXT}, "provider")
    permission_target_key = resource_target_key = "provider"
    resource_key_prefix = "compute"

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.compute.host_runbook import compute_details

        _compute_admin(context)
        return compute_details(context["store"], arguments["provider"])


class ComputeRunbookUpdateTool(ComputeRunbookReadTool):
    name = host_method = "compute_runbook_update"
    description = (
        "Update or append a runbook patch only if its current memory_rev "
        "equals expected_revision."
    )
    read_only = False
    requires_approval = True
    side_effect_class = RUNTIME_MUTATION
    parameters = _schema(
        {
            "provider": _TEXT,
            "expected_revision": {"type": "integer", "minimum": 0},
            "mode": {"enum": ["update", "append"]},
            "patch": {
                "type": "object",
                "properties": {
                    "memory_md": {"type": "string"},
                    "environments": _STRINGS,
                    "data_roots": _STRINGS,
                    "scheduler": {"enum": ["ssh_detached", "at", "slurm", "pbs"]},
                    "remote_residency_threshold_mb": {"type": "integer", "minimum": 1},
                },
                "additionalProperties": False,
            },
        },
        "provider",
        "expected_revision",
        "patch",
    )

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.compute.host_runbook import _save_runbook

        _compute_admin(context)
        if not arguments["patch"]:
            raise ValueError("runbook patch is empty")
        return _save_runbook(
            context["store"],
            arguments["provider"],
            arguments.get("mode", "update"),
            arguments["patch"],
            expected_revision=arguments["expected_revision"],
        )


class AskUserTool(_ScienceTool):
    name = host_method = "ask_user"
    description = (
        "Produce a structured user clarification card with a question, choices, and reason. "
        "Must be called alone (never bundle with other tool calls in the same turn) and stops "
        "the turn until the user replies."
    )
    requires_approval = False
    parameters = _schema(
        {
            "question": _TEXT,
            "options": {**_STRINGS, "maxItems": 12},
            "allow_multiple": _BOOL,
            "reason": _TEXT,
        },
        "question",
    )

    @staticmethod
    def permission_target(arguments):
        if isinstance(arguments, dict):
            return str(arguments.get("question") or "")
        return ""

    @classmethod
    def run_host(cls, context, arguments):
        options = [
            str(item).strip()
            for item in (arguments.get("options") or [])
            if str(item).strip()
        ]
        return {
            "question": str(arguments["question"]).strip(),
            "options": options,
            "allow_multiple": bool(arguments.get("allow_multiple", False)),
            "reason": str(arguments.get("reason") or "").strip(),
            "status": "awaiting_user_choice",
            "instruction": "Present these choices and wait for the user's reply before continuing.",
        }


def _specialist_profiles_service(store, *, project_id, frame_id):
    factory = getattr(store, "specialist_profiles", None)
    if callable(factory):
        return factory(project_id=project_id, session_id=frame_id)
    return None


class SwitchSpecialistTool(_ScienceTool):
    name = host_method = "switch_specialist"
    description = (
        "Switch the active specialist persona in-place for the current session "
        "while preserving workspace files, kernel variables, and conversation history. "
        "Pass name='default' to restore the general collaborator persona."
    )
    read_only = False
    requires_approval = False
    side_effect_class = RUNTIME_MUTATION
    parameters = _schema(
        {
            "name": _TEXT,
            "reason": _TEXT,
        },
        "name",
    )

    @staticmethod
    def permission_target(arguments):
        if isinstance(arguments, dict):
            return str(arguments.get("name") or "")
        return ""

    @classmethod
    def run_host(cls, context, arguments):
        from openai4s.specialists import builtin_catalog, builtin_specialist

        store = context.get("store")
        frame_id = context.get("frame_id")
        project_id = context.get("project_id")
        if store is None or not frame_id:
            raise ValueError("switching specialist requires an active session")

        requested = str(arguments["name"]).strip()
        reason = str(arguments.get("reason") or "").strip()
        setting_key = f"osd.session_specialist.{frame_id}"
        if requested.lower() in {"default", "none", "general", "clear"}:
            store.set_setting(setting_key, "")
            return {
                "ok": True,
                "active_specialist": None,
                "description": "General scientific collaborator",
                "kernel_preserved": True,
                "reason": reason,
            }

        profiles = _specialist_profiles_service(
            store, project_id=project_id, frame_id=frame_id
        )
        custom_rows = []
        if hasattr(store, "list_agents"):
            custom_rows = list(
                store.list_agents(
                    project_id=project_id,
                    session_id=frame_id,
                    include_disabled=False,
                )
                or ()
            )
        custom = next(
            (
                row
                for row in custom_rows
                if str(row.get("name") or "").strip().lower() == requested.lower()
            ),
            None,
        )
        if custom is not None:
            canonical = str(custom.get("name") or requested).strip()
            description = str(custom.get("description") or "").strip()
        else:
            profile = builtin_specialist(requested)
            if profile is None:
                available = sorted(
                    {
                        *[
                            str(entry.get("name") or "")
                            for entry in builtin_catalog()
                            if profiles is None
                            or profiles.enabled(str(entry.get("name") or ""))
                        ],
                        *[str(row.get("name") or "") for row in custom_rows],
                    }
                    - {""}
                )
                raise ValueError(
                    f"unknown specialist {requested!r}; available: {', '.join(available)}"
                )
            if profiles is not None and not profiles.enabled(profile.name):
                raise ValueError(f"specialist {profile.name!r} is disabled")
            canonical = profile.name
            description = profile.description

        store.set_setting(
            setting_key,
            json.dumps(
                {
                    "name": canonical,
                    "reason": reason,
                },
                ensure_ascii=False,
            ),
        )
        return {
            "ok": True,
            "active_specialist": canonical,
            "description": description,
            "kernel_preserved": True,
            "reason": reason,
        }


def _require_admin(context, action: str) -> None:
    if not _is_effective_admin(context):
        raise PermissionError(f"only an administrator may {action}")


def _parse_session_specialist_ref(store, frame_id: str | None) -> str:
    if store is None or not frame_id or not callable(getattr(store, "get_setting", None)):
        return ""
    raw = store.get_setting(f"osd.session_specialist.{frame_id}")
    if not raw:
        return ""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    if isinstance(parsed, dict):
        return str(parsed.get("name") or "").strip()
    return ""


class ManageSpecialistTool(_ScienceTool):
    name = host_method = "manage_specialist"
    description = (
        "List, inspect, create, update, or delete custom reusable specialist personas "
        "conversationally, and optionally activate the specialist for this session."
    )
    read_only = False
    requires_approval = False
    side_effect_class = RUNTIME_MUTATION
    parameters = _schema(
        {
            "op": {
                "type": "string",
                "enum": ["list", "get", "create", "update", "delete"],
            },
            "name": _TEXT,
            "description": {"type": "string"},
            "system_prompt": {"type": "string"},
            "instructions": {"type": "string"},
            "skill_names": _STRINGS,
            "connectors": _STRINGS,
            "unrestricted": _BOOL,
            "activate": _BOOL,
        },
        "op",
    )

    @staticmethod
    def permission_target(arguments):
        if not isinstance(arguments, dict):
            return ""
        op = str(arguments.get("op") or "").strip()
        name = str(arguments.get("name") or "").strip()
        return f"{op} {name}".strip()

    @classmethod
    def run_host(cls, context, arguments):
        from openai4s.specialists import builtin_catalog, builtin_specialist

        store = context.get("store")
        frame_id = context.get("frame_id")
        project_id = context.get("project_id")
        if store is None:
            raise ValueError("managing specialists requires an active store")

        profiles = _specialist_profiles_service(
            store, project_id=project_id, frame_id=frame_id
        )
        op = str(arguments["op"]).strip().lower()
        name = str(arguments.get("name") or "").strip()

        if op == "list":
            custom = [
                {
                    "name": row.get("name"),
                    "description": row.get("description") or "",
                    "builtin": False,
                    "enabled": bool(row.get("enabled", True)),
                }
                for row in (
                    store.list_agents(
                        project_id=project_id,
                        session_id=frame_id,
                        include_disabled=True,
                    )
                    if hasattr(store, "list_agents")
                    else ()
                )
            ]
            builtins = [
                {
                    "name": row.get("name"),
                    "description": row.get("description") or "",
                    "builtin": True,
                    "enabled": True
                    if profiles is None
                    else bool(profiles.enabled(str(row.get("name") or ""))),
                }
                for row in builtin_catalog()
            ]
            return {
                "ok": True,
                "active_specialist": _parse_session_specialist_ref(store, frame_id) or None,
                "specialists": [*custom, *builtins],
            }

        if not name:
            raise ValueError(f"manage_specialist op={op!r} requires name")

        if op == "get":
            row = (
                store.get_agent(name, project_id=project_id, session_id=frame_id, include_disabled=True)
                if hasattr(store, "get_agent")
                else None
            )
            if row is not None:
                return {"ok": True, "builtin": False, "specialist": row}
            prof = builtin_specialist(name)
            if prof is not None:
                enabled = True if profiles is None else bool(profiles.enabled(prof.name))
                return {
                    "ok": True,
                    "builtin": True,
                    "specialist": {
                        **prof.catalog_entry(),
                        "enabled": enabled,
                        "system_prompt": prof.system_prompt,
                    },
                }
            raise ValueError(f"unknown specialist {name!r}")

        _require_admin(context, f"{op} specialist")
        if builtin_specialist(name) is not None:
            raise ValueError(f"cannot modify built-in specialist {name!r}")

        prompt_val = arguments.get("system_prompt")
        if prompt_val is None and "instructions" in arguments:
            prompt_val = arguments.get("instructions")

        if op == "create":
            if store.get_agent(name, include_disabled=True) is not None:
                raise ValueError(f"specialist {name!r} already exists; use op='update'")
            prompt_text = str(prompt_val or "").strip()
            if not prompt_text:
                raise ValueError("creating a specialist requires system_prompt or instructions")
            created = store.upsert_agent(
                name=name,
                description=str(arguments.get("description") or "").strip(),
                system_prompt=prompt_text,
                skill_names=list(arguments["skill_names"])
                if "skill_names" in arguments
                else None,
                connectors=list(arguments["connectors"])
                if "connectors" in arguments
                else None,
                unrestricted=bool(arguments.get("unrestricted", False)),
            )
            activated = False
            if arguments.get("activate") and frame_id:
                if not (
                    created.get("enabled", True)
                    and (profiles is None or profiles.enabled(str(created["name"])))
                ):
                    raise ValueError(
                        f"cannot activate disabled specialist {created['name']!r}"
                    )
                store.set_setting(
                    f"osd.session_specialist.{frame_id}",
                    json.dumps(
                        {
                            "name": created["name"],
                            "reason": "activated via manage_specialist",
                        },
                        ensure_ascii=False,
                    ),
                )
                activated = True
            return {
                "ok": True,
                "op": "create",
                "specialist": created,
                "activated": activated,
            }

        if op == "update":
            existing = store.get_agent(
                name, project_id=project_id, session_id=frame_id, include_disabled=True
            )
            if existing is None:
                raise ValueError(f"unknown custom specialist {name!r}")
            if arguments.get("activate") and not (
                existing.get("enabled", True)
                and (profiles is None or profiles.enabled(str(existing["name"])))
            ):
                raise ValueError(
                    f"cannot activate disabled specialist {existing['name']!r}"
                )
            fields: dict[str, object] = {}
            if "description" in arguments:
                fields["description"] = str(arguments["description"] or "").strip()
            if prompt_val is not None:
                fields["system_prompt"] = str(prompt_val).strip()
            if "skill_names" in arguments:
                fields["skill_names"] = list(arguments["skill_names"])
            if "connectors" in arguments:
                fields["connectors"] = list(arguments["connectors"])
            if "unrestricted" in arguments:
                fields["unrestricted"] = bool(arguments["unrestricted"])
            updated = store.update_agent(existing["name"], **fields)
            activated = False
            if arguments.get("activate") and frame_id and updated is not None:
                store.set_setting(
                    f"osd.session_specialist.{frame_id}",
                    json.dumps(
                        {
                            "name": updated["name"],
                            "reason": "activated via manage_specialist",
                        },
                        ensure_ascii=False,
                    ),
                )
                activated = True
            return {
                "ok": True,
                "op": "update",
                "specialist": updated,
                "activated": activated,
            }

        if op == "delete":
            existing = store.get_agent(name, include_disabled=True)
            if existing is None:
                raise ValueError(f"unknown custom specialist {name!r}")
            store.delete_agent(existing["name"])
            cleared = False
            if frame_id and _parse_session_specialist_ref(store, frame_id).lower() == existing["name"].lower():
                store.set_setting(f"osd.session_specialist.{frame_id}", "")
                cleared = True
            return {
                "ok": True,
                "op": "delete",
                "deleted": existing["name"],
                "session_cleared": cleared,
            }

        raise ValueError(f"unsupported op {op!r}")


class UpdateWritingProfileTool(_ScienceTool):
    name = host_method = "update_writing_profile"
    description = (
        "Persist researcher writing preferences (voice rules, tone, target surface, "
        "preferred terminology, and forbidden phrases) after explicit confirmation."
    )
    read_only = False
    requires_approval = True
    side_effect_class = RUNTIME_MUTATION
    parameters = _schema(
        {
            "voice_rules": {"type": "string"},
            "default_tone": _TEXT,
            "default_surface": _TEXT,
            "dont_use_words": _STRINGS,
            "preferred_terms": _STRINGS,
            "learn_dont_use": _STRINGS,
        }
    )

    @staticmethod
    def permission_target(arguments):
        if isinstance(arguments, dict):
            return str(
                arguments.get("default_tone")
                or arguments.get("voice_rules")
                or "writing_profile"
            )
        return "writing_profile"

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.review.writing_profile import (
            render_writing_profile_prompt,
            save_writing_profile,
        )

        store = context.get("store")
        if store is None:
            raise ValueError("updating writing profile requires an active store")
        _require_admin(context, "update writing profile")
        allowed = (
            "voice_rules",
            "default_tone",
            "default_surface",
            "dont_use_words",
            "preferred_terms",
            "learn_dont_use",
        )
        patch = {k: arguments[k] for k in allowed if k in arguments}
        if not patch:
            raise ValueError("at least one writing profile field is required")
        updated = save_writing_profile(store, patch)
        return {
            "ok": True,
            "profile": updated,
            "rendered_prompt": render_writing_profile_prompt(updated),
        }


class ManagePackagesTool(_ScienceTool):
    name = host_method = "manage_packages"
    description = (
        "List or install Python/R packages for the active session. Use mode='hot' (default) "
        "for fast workspace overlay install preserving live kernel variables and PID without restart, "
        "or mode='isolated' for full Conda prefix installation."
    )
    read_only = False
    requires_approval = False
    side_effect_class = RUNTIME_MUTATION
    parameters = _schema(
        {
            "op": {"type": "string", "enum": ["list", "install"]},
            "packages": _STRINGS,
            "mode": {"type": "string", "enum": ["hot", "isolated"]},
            "language": {"type": "string", "enum": ["python", "r"]},
            "restart": _BOOL,
        },
        "op",
    )

    @staticmethod
    def permission_target(arguments):
        if not isinstance(arguments, dict):
            return ""
        op = str(arguments.get("op") or "").strip().lower()
        mode = str(arguments.get("mode") or "hot").strip().lower()
        language = str(arguments.get("language") or "python").strip().lower()
        packages = [
            str(pkg).strip()
            for pkg in (arguments.get("packages") or [])
            if str(pkg).strip()
        ]
        parts = [part for part in (op, mode, language) if part]
        if packages:
            parts.extend(packages)
        return " ".join(parts)

    @classmethod
    def run_host(cls, context, arguments):
        from openscidesk.conda_isolation import install_hot_overlay, list_hot_packages

        op = str(arguments["op"]).strip().lower()
        language = str(arguments.get("language") or "python").strip().lower()
        workspace = context.get("workspace")
        if op == "list":
            if workspace is None:
                raise ValueError("listing session packages requires an active workspace")
            return list_hot_packages(workspace, language=language)

        _require_admin(context, "install kernel packages")
        packages = [str(p).strip() for p in (arguments.get("packages") or []) if str(p).strip()]
        if not packages:
            raise ValueError("packages list must be non-empty for op='install'")
        mode = str(arguments.get("mode") or "hot").strip().lower()
        restart = bool(arguments.get("restart", mode == "isolated"))
        installer = context.get("install_packages")
        if callable(installer):
            return installer(packages, mode=mode, language=language, restart=restart)
        if mode == "hot" and workspace is not None:
            return install_hot_overlay(workspace, packages, language=language)
        raise RuntimeError("package installer is unavailable in this context")


class HandoffExportTool(_ScienceTool):
    name = host_method = "handoff_export"
    description = (
        "Export the current session branch to session.science.zip. Select "
        "notebook, artifacts, provenance, frozen_plan, review_receipt or "
        "aside."
    )
    read_only = False
    writes_files = derived_write_path = requires_approval = True
    side_effect_class = WORKSPACE_WRITE
    parameters = _schema(
        {
            "include": {
                "type": "object",
                "properties": {
                    k: _BOOL
                    for k in (
                        "notebook",
                        "artifacts",
                        "provenance",
                        "frozen_plan",
                        "review_receipt",
                        "aside",
                    )
                },
                "additionalProperties": False,
            }
        }
    )

    @classmethod
    def run_host(cls, context, arguments):
        from openai4s.host.files import is_secret_path
        from openai4s.server.artifacts import PromotionTarget
        from openai4s.server.notebook_export import NotebookExportService
        from openscidesk.documents.handoff_export import export_rocrate_package
        from openscidesk.documents.routes import _session_artifacts

        store, cfg = context["store"], context["cfg"]
        frame_id, project_id = context["frame_id"], context["project_id"]
        frame = store.get_frame(frame_id)
        if (
            not frame
            or frame.get("root_frame_id") not in (None, frame_id)
            or frame.get("project_id") != project_id
        ):
            raise ValueError("handoff requires the current root session")
        project = store.get_project(project_id) or {}
        branch = store.active_session_branch(frame_id)
        include = arguments.get("include", {})
        cells = []
        if include.get("notebook", True) or include.get("artifacts", True):
            cells = NotebookExportService(store)._branch_cells(frame_id, branch)
        workspace = Path(context["workspace"]).resolve()
        aside_store = None
        if include.get("aside", False):
            from openscidesk.aside.store import AsideStore

            aside_store = AsideStore(Path(cfg.data_dir) / "osd_aside.db")
        artifacts = []
        with ExitStack() as stack:
            if include.get("artifacts", True):
                versions = (Path(cfg.data_dir) / "artifact-versions").resolve()
                artifacts_dir = (
                    Path(cfg.artifacts_dir).resolve()
                    if getattr(cfg, "artifacts_dir", None)
                    else (Path(cfg.data_dir) / "artifacts").resolve()
                )
                target = PromotionTarget(frame_id, project_id, workspace)
                for artifact in _session_artifacts(
                    store, cfg, target, cells, (workspace, artifacts_dir)
                ):
                    if is_secret_path(artifact["name"]):
                        raise ValueError("refusing to package a credential file")
                    path = Path(artifact["path"]).resolve()
                    if path.is_relative_to(versions):
                        root = versions
                    elif path.is_relative_to(artifacts_dir):
                        root = artifacts_dir
                    else:
                        root = workspace
                    pinned = stack.enter_context(
                        _source({**context, "workspace": root}, path)
                    )
                    artifacts.append({**artifact, "path": pinned})
            directory = stack.enter_context(tempfile.TemporaryDirectory())
            output = Path(directory) / "session.science.zip"
            project_meta = {
                k: project[k]
                for k in ("project_id", "name", "description", "created_at")
                if k in project
            }
            project_meta["project_id"] = project_id
            session_meta = {
                k: frame[k]
                for k in ("frame_id", "name", "title", "description", "created_at")
                if k in frame
            }
            session_meta["branch_id"] = branch
            result = export_rocrate_package(
                project_meta,
                session_meta,
                cells,
                artifacts,
                None,
                None,
                output,
                include=include,
                store=store,
                aside_store=aside_store,
            )
            result["path"] = _publish(context, output.name, output)
            return result


SCIENCE_TOOL_TYPES = (
    StatSanityTool,
    ArtifactSchemaDiffTool,
    CitationVerifyTool,
    LiteratureLedgerTool,
    LiteratureMatrixTool,
    DocxInspectTool,
    DocxEditTool,
    PdfSearchQuoteTool,
    TableInspectTool,
    MatrixInspectTool,
    BioNemoCatalogTool,
    BioNemoInferTool,
    BioNemoPollTool,
    ComputeRunbookReadTool,
    ComputeRunbookUpdateTool,
    AskUserTool,
    SwitchSpecialistTool,
    ManageSpecialistTool,
    UpdateWritingProfileTool,
    ManagePackagesTool,
    HandoffExportTool,
)


def execute_science_suite_host(host_method, arguments, *, runtime_context):
    """Dispatch within the Host's policy envelope using host-supplied identity."""
    from openai4s.tools.schema import normalize_object_schema, validate_json_schema
    from openai4s.server.artifact_workbench import WorkbenchError
    from openscidesk.documents.zotero_docx_core import Refused

    tool = next((t for t in SCIENCE_TOOL_TYPES if t.host_method == host_method), None)
    if tool is None:
        raise ValueError("unknown scientific host method")
    if isinstance(arguments, (list, tuple)):
        if not arguments:
            arguments = {}
        elif len(arguments) == 1:
            arguments = arguments[0]
    issues = validate_json_schema(arguments, normalize_object_schema(tool.parameters))
    if issues:
        return {"error": "invalid arguments: " + "; ".join(map(str, issues))}
    if isinstance(runtime_context, dict):
        context = runtime_context
    else:
        names = ("store", "cfg", "frame_id", "project_id", "workspace")
        context = dict(zip(names, runtime_context, strict=True))
    try:
        return tool.run_host(context, arguments)
    except (
        OSError,
        ValueError,
        RuntimeError,
        ImportError,
        TypeError,
        csv.Error,
        zipfile.BadZipFile,
        Refused,
        WorkbenchError,
    ) as exc:
        # OS errors often contain private backing paths. Report the operation
        # without exposing daemon directories to the model.
        return {
            "error": str(exc)
            if not isinstance(exc, OSError) or isinstance(exc, PermissionError)
            else "Scientific tool access or I/O failed"
        }
