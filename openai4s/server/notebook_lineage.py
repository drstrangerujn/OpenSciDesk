"""Stage 8 host-side Notebook reads and cross-language lineage.

File reads are mapped to Artifact versions on the host after a Cell returns.
A later write in the same Cell becomes an input→output lineage edge.  This is
deliberately independent of in-kernel provenance so Python and R share one
rule.  The official live REPL is the Stage 8 flag; the older developer
``notebook_repl`` switch remains an independent override.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_SKIP_PREFIXES = ("http://", "https://", "s3://", "ftp://")
NOTEBOOK_OWNERS = ("agent", "user_repl", "repair", "review_scratch")


def official_notebook_enabled(config: Any) -> bool:
    """Whether the live Notebook is a first-class execution path."""

    flags = getattr(config, "roadmap_features", None)
    if flags is not None and bool(
        getattr(flags, "stage8_live_notebook_lineage", False)
    ):
        return True
    return bool(getattr(config, "notebook_repl", False))


def _artifacts_by_name(store: Any, root_frame_id: str) -> dict[str, str]:
    """The newest Artifact id recorded under each filename of the session."""

    by_name: dict[str, str] = {}
    for item in store.list_artifacts({"root_frame_id": root_frame_id}) or []:
        by_name.setdefault(
            str(item.get("filename") or ""), str(item.get("artifact_id") or "")
        )
    return by_name


def _version_before(
    store: Any, artifact_id: str, output_version_ids: set[str]
) -> str | None:
    versions = store.list_versions(artifact_id) or []
    # ``Store.list_versions`` is newest-first.  When a Cell reads and then
    # overwrites the same Artifact, the freshly captured output version is
    # excluded above and the next row is the exact input head.  Reversing this
    # list linked a third overwrite back to the oldest version instead.
    for item in versions:
        version_id = str(item.get("version_id") or "")
        if version_id and version_id not in output_version_ids:
            return version_id
    return None


def bind_cell_lineage(
    store: Any,
    *,
    workspace: Path | str,
    artifacts: Sequence[Mapping[str, Any]],
    root_frame_id: str,
    project_id: str,
    producing_cell_id: str | None,
    observed_reads: Sequence[str],
    frame_id: str | None = None,
) -> list[str]:
    """Map worker-observed reads to versions and attach Cell lineage edges."""

    root = Path(workspace)
    reads = []
    resolved_root = root.resolve()
    for raw in observed_reads:
        text = str(raw or "").replace("\\", "/").strip()
        if (
            not text
            or text.startswith(_SKIP_PREFIXES)
            or text.startswith("/")
            or ".." in Path(text).parts
        ):
            continue
        try:
            relative = str((resolved_root / text).resolve().relative_to(resolved_root))
        except (OSError, ValueError):
            continue
        if relative and relative not in reads:
            reads.append(relative)
    output_ids = {
        str(item.get("version_id") or item.get("latest_version_id") or "")
        for item in artifacts
        if isinstance(item, Mapping)
    }
    output_ids.discard("")
    if not reads or not output_ids:
        return reads
    # The session is read once per Cell, not once per file the Cell opened.
    absolute = {relative: str((root / relative).resolve()) for relative in reads}
    current = store.versions_for_paths(
        list(absolute.values()), root_frame_id=root_frame_id, project_id=project_id
    )
    by_name: dict[str, str] | None = None
    input_ids: list[str] = []
    for relative in reads:
        version_id = current.get(absolute[relative])
        if not version_id or version_id in output_ids:
            if by_name is None:
                by_name = _artifacts_by_name(store, root_frame_id)
            artifact_id = by_name.get(relative)
            version_id = (
                _version_before(store, artifact_id, output_ids) if artifact_id else None
            )
        if version_id and version_id not in input_ids:
            input_ids.append(version_id)
    # Every output id was excluded above, so no edge joins a version to itself.
    store.add_lineage_edges(
        [
            (input_id, output_id)
            for output_id in sorted(output_ids)
            for input_id in input_ids
        ],
        producing_cell_id=producing_cell_id,
        frame_id=frame_id or root_frame_id,
    )
    return reads
