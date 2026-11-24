"""Deterministic RO-Crate 1.1 handoffs with Python and R execution history."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from openai4s.server.notebook_export import NotebookExportService

_SPEC = "https://w3id.org/ro/crate/1.1"
_CHUNK_SIZE = 1024 * 1024


def _json(document: dict) -> bytes:
    return (
        json.dumps(
            document, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False
        )
        + "\n"
    ).encode("utf-8")


def _notebook(cells: list[dict]) -> dict:
    rendered = []
    languages = []
    for index, cell in enumerate(cells, start=1):
        if not isinstance(cell, dict):
            raise ValueError("cells must contain execution records")
        language = str(cell.get("language") or "python").lower()
        if language not in {"python", "r"}:
            raise ValueError("execution cell language must be python or r")
        if language not in languages:
            languages.append(language)
        if "code" not in cell and isinstance(cell.get("source"), str):
            cell = {**cell, "code": cell["source"]}
        revision = NotebookExportService._state_revision(cell, fallback=index)
        item = NotebookExportService._cell(cell, revision=revision)
        item["id"] = f"cell-{index}"
        item["metadata"]["language"] = language
        rendered.append(item)
    metadata: dict = {"openscidesk": {"languages": languages}}
    if len(languages) == 1:
        language = languages[0]
        metadata["kernelspec"] = {
            "display_name": "R" if language == "r" else "Python 3",
            "language": language,
            "name": "ir" if language == "r" else "python3",
        }
        metadata["language_info"] = {"name": language}
    return {"nbformat": 4, "nbformat_minor": 5, "metadata": metadata, "cells": rendered}


def _artifact_name(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("artifact name must be a string")
    path = PurePosixPath(raw)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in raw
        or "\0" in raw
        or any(":" in part for part in path.parts)
    ):
        raise ValueError("invalid artifact archive path")
    return f"artifacts/{path.as_posix()}"


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    return info


def _digest(data: bytes) -> dict:
    return {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def _publication_date(project: dict, session: dict) -> tuple[str, str]:
    for metadata in (session, project):
        for key in ("datePublished", "date_published", "created_at"):
            value = metadata.get(key)
            if isinstance(value, str) and value:
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                except ValueError as exc:
                    raise ValueError(
                        f"{key} must be an ISO 8601 date or timestamp"
                    ) from exc
                return parsed.date().isoformat(), key
            if key == "created_at" and type(value) in (int, float):
                seconds = value / 1000 if abs(value) >= 100_000_000_000 else value
                return datetime.fromtimestamp(
                    seconds, timezone.utc
                ).date().isoformat(), key
    # Keep undated exports reproducible and identify the placeholder in the
    # provenance. The default is the ZIP epoch, never the machine clock.
    return "1980-01-01", "undated"


def export_rocrate_package(
    project_meta: dict,
    session_meta: dict,
    cells: list[dict],
    artifacts: list[dict],
    review_receipt: dict | None = None,
    frozen_plan: dict | None = None,
    out_zip_path: Path | None = None,
    *,
    include: dict[str, bool] | None = None,
    include_aside: bool = False,
    store=None,
    aside_store=None,
) -> dict:
    """Write the archive atomically and return its content digest."""
    if out_zip_path is None:
        raise ValueError("handoff output path is required")
    target = Path(out_zip_path)
    metadata = (project_meta, session_meta, review_receipt, frozen_plan)
    if not all(isinstance(item, dict) for item in metadata[:2]) or not all(
        item is None or isinstance(item, dict) for item in metadata[2:]
    ):
        raise ValueError("invalid project, session, review, or plan metadata")
    if not isinstance(cells, list) or not isinstance(artifacts, list):
        raise ValueError("cells and artifacts must be lists")

    selected = dict.fromkeys(
        ("notebook", "artifacts", "provenance", "frozen_plan", "review_receipt"), True
    )
    selected["aside"] = include_aside
    if type(include_aside) is not bool or (
        include is not None
        and (
            not isinstance(include, dict)
            or include.keys() - selected.keys()
            or any(type(value) is not bool for value in include.values())
        )
    ):
        raise ValueError("invalid handoff include options")
    selected.update(include or {})
    project_id = project_meta.get("project_id")
    session_id = session_meta.get("frame_id") or session_meta.get("session_id")
    if store is not None and session_id:
        session = store.get_frame(session_id)
        if not session or session.get("project_id") not in (None, project_id):
            raise ValueError("session does not belong to this project")
        if selected["review_receipt"] and review_receipt is None:
            from openscidesk.review.bridge import latest_review

            latest = latest_review(store, session_id)
            if latest.get("status") != "not_reviewed":
                review_receipt = latest
                if not isinstance(review_receipt, dict) or review_receipt.get(
                    "session_id"
                ) not in (None, session_id):
                    raise ValueError("invalid stored review receipt")
        if selected["frozen_plan"] and frozen_plan is None and project_id:
            from openscidesk.review.plan_freeze import (
                list_analysis_plans,
                verify_plan_chain,
            )

            plans = list_analysis_plans(store, project_id, session_id)
            if not verify_plan_chain(
                plans, project_id=project_id, session_id=session_id
            ):
                raise ValueError("stored analysis plan chain failed verification")
            frozen_plan = plans[-1] if plans else None
    if not selected["review_receipt"]:
        review_receipt = None
    if not selected["frozen_plan"]:
        frozen_plan = None
    name = str(
        session_meta.get("title")
        or session_meta.get("name")
        or project_meta.get("name")
        or project_meta.get("title")
        or "OpenSciDesk handoff"
    )
    description = str(
        session_meta.get("description")
        or project_meta.get("description")
        or "Execution notebook, artifacts, and review provenance."
    )
    review_status = (review_receipt or {}).get("status", "unreviewed")
    published, date_source = _publication_date(project_meta, session_meta)
    report = session_meta.get("report_md")
    if not isinstance(report, str):
        report = f"# {name}\n\n{description}\n\nReview status: {review_status}\n"
    generated = {"REPORT.md": report.encode("utf-8")}
    if selected["notebook"]:
        generated["notebook.ipynb"] = _json(_notebook(cells))
    if include is not None:
        for filename, doc in (
            ("FROZEN_PLAN.json", frozen_plan),
            ("REVIEW_RECEIPT.json", review_receipt),
        ):
            if doc is not None:
                generated[filename] = _json(doc)
    if selected["aside"]:
        if not session_id:
            raise ValueError("session_id is required to export Aside")
        if aside_store is None:
            if store is None:
                raise ValueError("Aside export requires a store")
            from openscidesk.aside.store import AsideStore

            aside_store = AsideStore(Path(store.db_path).parent / "osd_aside.db")
        threads = aside_store.list_threads(session_id)
        generated["ASIDE.json"] = _json(
            {
                "threads": [
                    {**thread, "messages": aside_store.messages(thread["aside_id"])}
                    for thread in threads
                ]
            }
        )
    files = {filename: _digest(data) for filename, data in generated.items()}
    sources: dict[str, tuple[Path, str | None]] = {}
    retained_remote = []
    for artifact in artifacts if selected["artifacts"] else ():
        if not isinstance(artifact, dict):
            raise ValueError("artifacts must contain file records")
        raw_path = artifact.get("path")
        if not raw_path and isinstance(artifact.get("remote_uri"), str):
            retained_remote.append(
                {"remote_uri": artifact["remote_uri"], "sha256": artifact.get("sha256")}
            )
            continue
        if not isinstance(raw_path, (str, Path)) or not raw_path:
            raise ValueError("artifact path is required")
        source = Path(raw_path)
        if not source.is_file():
            raise FileNotFoundError(source)
        if source.resolve() == target.resolve():
            raise ValueError("output archive cannot be an input artifact")
        member = _artifact_name(artifact.get("name", source.name))
        if member in sources:
            raise ValueError(f"duplicate artifact path: {member}")
        sources[member] = (source, artifact.get("sha256"))

    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
        staged = Path(temporary.name)
    try:
        with zipfile.ZipFile(staged, "w") as archive:
            for filename, data in sorted(generated.items()):
                archive.writestr(_zip_info(filename), data)
            for filename, (path, expected) in sorted(sources.items()):
                digest = hashlib.sha256()
                size = 0
                with (
                    path.open("rb") as reader,
                    archive.open(
                        _zip_info(filename),
                        "w",
                        force_zip64=True,
                    ) as writer,
                ):
                    for block in iter(lambda: reader.read(_CHUNK_SIZE), b""):
                        digest.update(block)
                        size += len(block)
                        writer.write(block)
                sha256 = digest.hexdigest()
                if expected is not None and expected != sha256:
                    raise ValueError(f"artifact SHA-256 mismatch: {filename}")
                files[filename] = {"sha256": sha256, "size_bytes": size}

            provenance = {
                "project": project_meta,
                "session": session_meta,
                "frozen_plan": frozen_plan,
                "review_receipt": review_receipt,
                "review_status": review_status,
                "publication_date_source": date_source,
                "remote_artifacts": sorted(
                    retained_remote, key=lambda item: item["remote_uri"]
                ),
                "files": files,
            }
            parts = list(files)
            if selected["provenance"]:
                if not selected["frozen_plan"]:
                    provenance.pop("frozen_plan")
                if not selected["review_receipt"]:
                    provenance.pop("review_receipt")
                    provenance.pop("review_status")
                archive.writestr(_zip_info("PROVENANCE.json"), _json(provenance))
                parts.append("PROVENANCE.json")
            parts.sort()
            root = {
                "@id": "./",
                "@type": "Dataset",
                "name": name,
                "description": description,
                "datePublished": published,
                "license": session_meta.get("license")
                or project_meta.get("license")
                or "Usage terms have not been specified.",
                "hasPart": [{"@id": quote(part)} for part in parts],
            }
            crate = {
                "@context": f"{_SPEC}/context",
                "@graph": [
                    {
                        "@id": "ro-crate-metadata.json",
                        "@type": "CreativeWork",
                        "about": {"@id": "./"},
                        "conformsTo": {"@id": _SPEC},
                    },
                    root,
                    *({"@id": quote(part), "@type": "File"} for part in parts),
                ],
            }
            archive.writestr(_zip_info("ro-crate-metadata.json"), _json(crate))
        with staged.open("rb") as reader:
            digest = hashlib.sha256()
            for block in iter(lambda: reader.read(_CHUNK_SIZE), b""):
                digest.update(block)
        size = staged.stat().st_size
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    return {
        "path": str(target),
        "sha256": digest.hexdigest(),
        "size_bytes": size,
        "files": parts,
    }
