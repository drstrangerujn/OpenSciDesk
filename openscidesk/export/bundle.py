"""RO-Crate 1.2 minimal deterministic ZIP share bundle exporter."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from openscidesk.export.redact import PreflightReport, preflight, redact_text, redaction_summary
from openscidesk.export.report_html import render_report_html
from openscidesk.export.repro import (
    ArtifactRec,
    ExportData,
    FindingRec,
    ReportedVal,
    RunRec,
    expected_json,
    export_formats_for,
    render_ipynb,
    render_osd_py,
    render_osd_r,
    render_python,
    render_qmd,
    render_r,
    render_verify_py,
    select,
)

_FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
_FIXED_ZIP_MODE = 0o100644 << 16
_TEXT_MIMES = (
    "text/",
    "application/json",
    "application/x-ipynb+json",
    "application/xml",
    "application/yaml",
    "application/x-yaml",
    "image/svg+xml",
)
_TEXT_EXTS = (
    ".csv",
    ".tsv",
    ".txt",
    ".json",
    ".ipynb",
    ".yaml",
    ".yml",
    ".md",
    ".py",
    ".r",
    ".qmd",
    ".sh",
    ".toml",
    ".ini",
    ".cfg",
    ".env",
    ".log",
    ".tex",
    ".bib",
    ".xml",
    ".html",
    ".svg",
)


class PreflightStaleError(ValueError):
    """Raised when the export payload changed after preflight confirmation."""


@dataclass(frozen=True)
class BundleResult:
    """Exported ZIP archive bytes and audit metadata."""

    archive_bytes: bytes
    root_dir: str
    file_sha256: str
    size: int
    manifest: list[dict[str, Any]]
    redaction: dict[str, Any]
    preflight: PreflightReport


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", name).strip("-").lower()
    return slug[:48] or "export"


def _validate_rel_path(path: str) -> str:
    if not path or path.startswith("/") or "\\" in path or "\x00" in path or ":" in path:
        raise ValueError(f"Unsafe export path: {path!r}")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"Unsafe export path: {path!r}")
    return path


def _sanitize_input_rel_path(path: str) -> tuple[str, bool]:
    """Map an arbitrary (possibly absolute) input path to a safe deterministic relative path."""
    if not path or "\x00" in path:
        raise ValueError(f"Unsafe export path: {path!r}")
    try:
        return _validate_rel_path(path), False
    except ValueError:
        norm = path.replace("\\", "/")
        if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
            norm = norm[2:]
        parts = [p for p in norm.split("/") if p not in ("", ".", "..") and ":" not in p]
        base = parts[-1] if parts else "input"
        digest = hashlib.sha256(path.encode("utf-8", "replace")).hexdigest()[:8]
        return f"external/{digest}-{base}", True


def _pct_id(path: str) -> str:
    return quote(path, safe="/-_.~")


def _is_text_artifact(art: ArtifactRec) -> bool:
    return art.mime.startswith(_TEXT_MIMES) or art.path.lower().endswith(_TEXT_EXTS)


def _decode_for_scan(raw: bytes) -> tuple[str, str]:
    """Decode bytes for scanning without corrupting non-UTF-8 files (lossless latin-1 fallback)."""
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return raw.decode("latin-1"), "latin-1"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _date_published(data: ExportData) -> str:
    stamps = [r.ended_at or r.created_at for r in data.runs if r.ended_at or r.created_at]
    if not stamps:
        return "1970-01-01"
    return datetime.fromtimestamp(max(stamps) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _iso_utc(ms: int | None) -> str | None:
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def redact_export_data(
    data: ExportData,
    keep: Collection[tuple[str, int]] = (),
) -> tuple[ExportData, list[tuple[str, bytes]], dict[str, str]]:
    """Apply linear redaction to every text field in ExportData before writing bytes."""

    def clean(text: str, key: str) -> str:
        return redact_text(text, file=key, keep=keep).text

    new_runs: list[RunRec] = []
    for r in data.runs:
        new_reported: list[ReportedVal] = []
        for rv in r.reported:
            res_raw = redact_text(rv.raw, file=f"run:{r.ledger_no}:reported:{rv.name}", keep=keep)
            res_unit = (
                redact_text(rv.unit, file=f"run:{r.ledger_no}:reported:{rv.name}:unit", keep=keep).text
                if rv.unit
                else rv.unit
            )
            new_reported.append(
                ReportedVal(
                    name=rv.name,
                    raw=res_raw.text,
                    value=None if res_raw.replaced > 0 else rv.value,
                    unit=res_unit,
                    n=rv.n,
                )
            )
        new_runs.append(
            RunRec(
                **{
                    **r.__dict__,
                    "title": clean(r.title, f"run:{r.ledger_no}:title"),
                    "code": clean(r.code, f"run:{r.ledger_no}:code"),
                    "output": clean(r.output, f"run:{r.ledger_no}:output"),
                    "env_lock": clean(r.env_lock, f"env:{r.env_sha256}") if r.env_lock else None,
                    "reported": tuple(new_reported),
                }
            )
        )

    new_arts: list[ArtifactRec] = []
    binary_entries: list[tuple[str, bytes]] = []
    for art in data.artifacts:
        safe_path = _validate_rel_path(art.path)
        if _is_text_artifact(art):
            text_val, enc = _decode_for_scan(art.data)
            res = redact_text(text_val, file=f"artifacts/{safe_path}", keep=keep)
            # Keep original bytes intact unless a hit was actually replaced (preserves Latin-1 etc.).
            raw = res.text.encode(enc) if res.replaced > 0 else art.data
        else:
            raw = art.data
            binary_entries.append((f"artifacts/{safe_path}", raw))
        new_arts.append(
            ArtifactRec(
                **{
                    **art.__dict__,
                    "path": safe_path,
                    "title": clean(art.title, f"artifact:{safe_path}:title"),
                    "data": raw,
                    "size": len(raw),
                    "sha256": _sha256(raw),
                }
            )
        )

    new_findings = tuple(
        FindingRec(
            **{
                **f.__dict__,
                "quote": clean(f.quote, f"finding:{f.id}:quote"),
                "problem": clean(f.problem, f"finding:{f.id}:problem"),
                "fix": clean(f.fix, f"finding:{f.id}:fix"),
            }
        )
        for f in data.findings
    )
    cleaned_body = clean(data.body_markdown, "report:body")
    cleaned_title = clean(data.title, "report:title")
    cleaned_proj = clean(data.project_name, "report:project")
    new_data = ExportData(
        project_id=data.project_id,
        project_name=cleaned_proj,
        title=cleaned_title,
        runs=tuple(new_runs),
        artifacts=tuple(new_arts),
        body_markdown=cleaned_body,
        badge=data.badge,
        badge_note=clean(data.badge_note, "report:badge_note"),
        checked_at=data.checked_at,
        findings=new_findings,
        citations=data.citations,
        app_version=data.app_version,
    )
    meta_notes = {"title": cleaned_title, "project": cleaned_proj}
    return new_data, binary_entries, meta_notes


# Legacy internal alias kept for backwards compatibility.
_redact_export_data = redact_export_data


def collect_preflight_inputs(
    data: ExportData,
    inputs: Mapping[str, bytes] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Collect unified text/binary preflight payloads shared across HTML, script, and ZIP exports."""
    texts: dict[str, str] = {
        "report:title": data.title,
        "report:project": data.project_name,
        "report:body": data.body_markdown,
        "report:badge_note": data.badge_note,
    }
    binaries: list[str] = []
    for r in data.runs:
        texts[f"run:{r.ledger_no}:title"] = r.title
        texts[f"run:{r.ledger_no}:code"] = r.code
        texts[f"run:{r.ledger_no}:output"] = r.output
        if r.env_lock:
            texts[f"env:{r.env_sha256}"] = r.env_lock
        for rv in r.reported:
            texts[f"run:{r.ledger_no}:reported:{rv.name}"] = rv.raw
            if rv.unit:
                texts[f"run:{r.ledger_no}:reported:{rv.name}:unit"] = rv.unit
    for art in data.artifacts:
        safe_path = _validate_rel_path(art.path)
        texts[f"artifact:{safe_path}:title"] = art.title
        if _is_text_artifact(art):
            text_val, _enc = _decode_for_scan(art.data)
            texts[f"artifacts/{safe_path}"] = text_val
        else:
            binaries.append(f"artifacts/{safe_path}")
    for f in data.findings:
        texts[f"finding:{f.id}:quote"] = f.quote
        texts[f"finding:{f.id}:problem"] = f.problem
        texts[f"finding:{f.id}:fix"] = f.fix
    # Scan generated expected.json as well so reported values/paths cannot smuggle secrets.
    texts["code/expected.json"] = expected_json(data)
    for rel, raw in sorted((inputs or {}).items()):
        safe_rel, _renamed = _sanitize_input_rel_path(rel)
        if b"\x00" in raw[:4096]:
            binaries.append(f"work/{safe_rel}")
        else:
            text_val, _enc = _decode_for_scan(raw)
            texts[f"work/{safe_rel}"] = text_val
    return texts, binaries


# Legacy internal alias kept for backwards compatibility.
_collect_preflight_inputs = collect_preflight_inputs


def _disambiguate_case_collisions(
    entries: dict[str, bytes],
    art_map: dict[str, ArtifactRec],
) -> dict[str, str]:
    """Deterministically rename case-colliding archive paths; returns {new_path: original_path}."""
    seen: dict[str, str] = {}
    renames: dict[str, str] = {}
    for rel in sorted(list(entries.keys())):
        key = rel.casefold()
        if key not in seen:
            seen[key] = rel
            continue
        p = Path(rel)
        parent = p.parent.as_posix()
        stem = p.stem
        suffix = p.suffix
        counter = 2
        while True:
            cand_name = f"{stem}-{counter}{suffix}"
            cand = f"{parent}/{cand_name}" if parent and parent != "." else cand_name
            if cand.casefold() not in seen and cand not in entries:
                break
            counter += 1
        entries[cand] = entries.pop(rel)
        if rel in art_map:
            art_map[cand] = art_map.pop(rel)
        seen[cand.casefold()] = cand
        renames[cand] = rel
    return renames


def _build_rocrate(
    data: ExportData,
    selected: list[RunRec],
    entries: dict[str, bytes],
    art_map: dict[str, ArtifactRec],
    license_text: str | None,
    orig_to_archived: Mapping[str, str] = (),
) -> dict[str, Any]:
    date_pub = _date_published(data)
    has_part: list[dict[str, str]] = []
    mentions: list[dict[str, str]] = []
    graph: list[dict[str, Any]] = [
        {
            "@id": "ro-crate-metadata.json",
            "@type": "CreativeWork",
            "conformsTo": {"@id": "https://w3id.org/ro/crate/1.2"},
            "about": {"@id": "./"},
        }
    ]
    root_node: dict[str, Any] = {
        "@id": "./",
        "@type": "Dataset",
        "name": data.title,
        "description": f"OpenSciDesk reproducible share bundle for {data.project_name}",
        "datePublished": date_pub,
        "license": {"@id": "#license"},
        "hasPart": has_part,
        "mentions": mentions,
    }
    graph.append(root_node)
    graph.append(
        {
            "@id": "#license",
            "@type": "CreativeWork",
            "name": license_text or "No license stated",
            "description": "Ask the authors before reuse." if not license_text else license_text,
        }
    )

    for rel in sorted(entries):
        if rel == "ro-crate-metadata.json":
            continue
        raw = entries[rel]
        pct = _pct_id(rel)
        has_part.append({"@id": pct})
        art = art_map.get(rel)
        mime = art.mime if art else ("text/html" if rel.endswith(".html") else "application/octet-stream")
        graph.append(
            {
                "@id": pct,
                "@type": "File",
                "name": Path(rel).name,
                "encodingFormat": mime,
                "contentSize": str(len(raw)),
                "sha256": _sha256(raw),
            }
        )

    for r in selected:
        action_id = f"#run-{r.ledger_no}"
        mentions.append({"@id": action_id})
        instrument = "code/run.R" if r.lang == "r" else "code/run.py"
        if instrument not in entries and "code/analysis.qmd" in entries:
            instrument = "code/analysis.qmd"
        obj_refs: list[dict[str, str]] = []
        for inp in r.inputs:
            raw_path = inp.get("path")
            if not raw_path:
                continue
            safe_in, _ = _sanitize_input_rel_path(str(raw_path))
            arch_in = orig_to_archived.get(f"work/{safe_in}", f"work/{safe_in}")
            obj_refs.append({"@id": _pct_id(arch_in)})
        res_refs: list[dict[str, str]] = []
        for a in r.artifacts:
            orig_art = f"artifacts/{_validate_rel_path(a.path)}"
            arch_art = orig_to_archived.get(orig_art, orig_art)
            res_refs.append({"@id": _pct_id(arch_art)})
        node: dict[str, Any] = {
            "@id": action_id,
            "@type": "CreateAction",
            "name": r.title,
            "instrument": {"@id": _pct_id(instrument)},
            "object": obj_refs,
            "result": res_refs,
            "actionStatus": {
                "@id": "http://schema.org/CompletedActionStatus"
                if r.status == "ok"
                else "http://schema.org/FailedActionStatus"
            },
        }
        end_iso = _iso_utc(r.ended_at or r.created_at)
        if end_iso:
            node["endTime"] = end_iso
        graph.append(node)

    return {"@context": "https://w3id.org/ro/crate/1.2/context", "@graph": graph}


def _build_data_manifest(
    data: ExportData,
    included_inputs: set[str],
    input_path_map: Mapping[str, str] = (),
) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["path", "sha256", "size", "included"])
    seen: set[str] = set()
    for r in data.runs:
        for inp in r.inputs:
            path = str(inp.get("path", ""))
            if not path or path in seen:
                continue
            seen.add(path)
            safe_path = input_path_map.get(path)
            if safe_path is None:
                safe_path, _ = _sanitize_input_rel_path(path)
            writer.writerow(
                [
                    safe_path,
                    inp.get("sha256", ""),
                    inp.get("size", ""),
                    "true" if safe_path in included_inputs else "false",
                ]
            )
    return buf.getvalue()


def _build_readme(
    data: ExportData,
    missing: list[str],
    not_scanned: tuple[str, ...],
    formats: tuple[str, ...],
    renames: Mapping[str, str] = (),
) -> str:
    lines = [
        f"# {data.title}",
        "",
        f"Exported from OpenSciDesk `{data.app_version}` (RO-Crate 1.2).",
        "",
        "## How to run",
        "",
    ]
    if "py" in formats:
        lines.append("- Python: `python code/run.py && python code/verify.py`")
    if "r" in formats:
        lines.append("- R: `Rscript code/run.R`")
    if "qmd" in formats:
        lines.append("- Quarto: `quarto render code/analysis.qmd`")
    lines.append("- Checksums: `sha256sum -c checksums.sha256`")
    if missing:
        lines.extend(["", "## Missing names", ""])
        lines.extend(f"- {m}" for m in missing)
    if renames:
        lines.extend(["", "## Renamed archive paths", ""])
        for new_p, orig_p in sorted(renames.items()):
            lines.append(f"- `{orig_p}` -> `{new_p}`")
    if not_scanned:
        lines.extend(["", "## Binary files not scanned by redaction gate", ""])
        lines.extend(f"- `{b}`" for b in not_scanned)
    lines.append("")
    return "\n".join(lines)


def _render_requirements(env_lock: str) -> str | None:
    try:
        parsed = json.loads(env_lock)
    except json.JSONDecodeError:
        return None
    pkgs = parsed.get("packages") if isinstance(parsed, dict) else None
    if not isinstance(pkgs, list):
        return None
    lines = [
        f"{item[0]}=={item[1]}"
        for item in pkgs
        if isinstance(item, list) and len(item) >= 2 and item[0] and item[1]
    ]
    return ("\n".join(sorted(lines)) + "\n") if lines else None


def build_bundle(
    data: ExportData,
    *,
    include_inputs: bool = False,
    inputs: Mapping[str, bytes] | None = None,
    keep: Collection[tuple[str, int]] = (),
    expected_preflight_sha256: str | None = None,
    license_text: str | None = None,
    formats: tuple[str, ...] | None = None,
) -> BundleResult:
    """Build a deterministic RO-Crate 1.2 ZIP share bundle after pre-flight redaction."""
    input_map: dict[str, bytes] = dict(inputs) if inputs else {}
    texts, binaries = collect_preflight_inputs(data, input_map if include_inputs else {})
    report = preflight(texts, binary_files=binaries)
    if expected_preflight_sha256 is not None and report.preflight_sha256 != expected_preflight_sha256:
        raise PreflightStaleError("preflight_stale")

    clean_data, _bin_arts, _meta = redact_export_data(data, keep=keep)
    selected, missing = select(clean_data.runs)
    chosen_formats = formats if formats is not None else export_formats_for(clean_data.runs)

    date_compact = _date_published(clean_data).replace("-", "")
    root_dir = f"{_slugify(clean_data.project_name)}-{date_compact}"

    entries: dict[str, bytes] = {}
    art_map: dict[str, ArtifactRec] = {}
    renames: dict[str, str] = {}
    for art in clean_data.artifacts:
        rel = f"artifacts/{_validate_rel_path(art.path)}"
        entries[rel] = art.data
        art_map[rel] = art

    if "py" in chosen_formats:
        entries["code/run.py"] = render_python(clean_data, selected=selected).encode("utf-8")
    if "r" in chosen_formats:
        entries["code/run.R"] = render_r(clean_data, selected=selected).encode("utf-8")
    if "ipynb" in chosen_formats:
        entries["code/analysis.ipynb"] = render_ipynb(clean_data, selected=selected).encode("utf-8")
    if "qmd" in chosen_formats:
        entries["code/analysis.qmd"] = render_qmd(clean_data, selected=selected).encode("utf-8")
    entries["code/osd.py"] = render_osd_py().encode("utf-8")
    entries["code/osd.R"] = render_osd_r().encode("utf-8")
    entries["code/verify.py"] = render_verify_py().encode("utf-8")
    exp_text = expected_json(clean_data, selected=selected)
    exp_res = redact_text(exp_text, file="code/expected.json", keep=keep)
    entries["code/expected.json"] = exp_res.text.encode("utf-8")

    for r in clean_data.runs:
        if r.target != "local":
            ext = "R" if r.lang == "r" else "sh" if r.lang == "bash" else "py"
            entries[f"code/jobs/run-{r.ledger_no}.{ext}"] = r.code.encode("utf-8")
        if r.env_sha256 and r.env_lock:
            entries[f"env/lock-{r.env_sha256[:12]}.json"] = r.env_lock.encode("utf-8")
            if r.lang == "python" and "env/requirements.txt" not in entries:
                req_txt = _render_requirements(r.env_lock)
                if req_txt:
                    entries["env/requirements.txt"] = req_txt.encode("utf-8")

    included_inputs: set[str] = set()
    input_path_map: dict[str, str] = {}
    if include_inputs:
        for rel_in, raw_in in sorted(input_map.items()):
            safe_in, was_renamed = _sanitize_input_rel_path(rel_in)
            input_path_map[rel_in] = safe_in
            if b"\x00" not in raw_in[:4096]:
                text_in, enc_in = _decode_for_scan(raw_in)
                res_in = redact_text(text_in, file=f"work/{safe_in}", keep=keep)
                if res_in.replaced > 0:
                    raw_in = res_in.text.encode(enc_in)
            dest = f"work/{safe_in}"
            entries[dest] = raw_in
            if was_renamed:
                renames[dest] = redact_text(rel_in, file="manifest:input_path", keep=keep).text
            included_inputs.add(safe_in)

    entries["data-manifest.csv"] = _build_data_manifest(
        clean_data, included_inputs, input_path_map
    ).encode("utf-8")
    entries["report.html"] = render_report_html(clean_data).encode("utf-8")

    # Deterministically disambiguate any case-colliding paths (e.g. Fig.csv vs fig.csv) instead of aborting.
    case_renames = _disambiguate_case_collisions(entries, art_map)
    for new_p, orig_p in case_renames.items():
        # Preserve original rename root if an input was renamed twice.
        renames[new_p] = renames.pop(orig_p, orig_p)

    entries["README.md"] = _build_readme(
        clean_data, missing, report.not_scanned, chosen_formats, renames=renames
    ).encode("utf-8")

    # Build RO-Crate metadata before checksumming so it is included in checksums.sha256.
    orig_to_archived = {orig_p: new_p for new_p, orig_p in case_renames.items()}
    crate = _build_rocrate(
        clean_data, selected, entries, art_map, license_text, orig_to_archived=orig_to_archived
    )
    entries["ro-crate-metadata.json"] = (json.dumps(crate, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    checksum_lines = [
        f"{_sha256(entries[rel])}  {rel}"
        for rel in sorted(entries)
    ]
    entries["checksums.sha256"] = ("\n".join(checksum_lines) + "\n").encode("utf-8")

    ordered_rels = ["ro-crate-metadata.json"] + sorted(k for k in entries if k != "ro-crate-metadata.json")
    buf = io.BytesIO()
    manifest: list[dict[str, Any]] = []
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in ordered_rels:
            payload = entries[rel]
            arcname = f"{root_dir}/{rel}"
            zi = zipfile.ZipInfo(filename=arcname, date_time=_FIXED_ZIP_TIME)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = _FIXED_ZIP_MODE
            zf.writestr(zi, payload)
            entry_meta: dict[str, Any] = {
                "path": rel,
                "sha256": _sha256(payload),
                "size": len(payload),
                "ref": arcname,
            }
            if rel in renames:
                entry_meta["renamed_from"] = renames[rel]
            manifest.append(entry_meta)

    archive_bytes = buf.getvalue()
    return BundleResult(
        archive_bytes=archive_bytes,
        root_dir=root_dir,
        file_sha256=_sha256(archive_bytes),
        size=len(archive_bytes),
        manifest=manifest,
        redaction=redaction_summary(report, keep=keep),
        preflight=report,
    )
