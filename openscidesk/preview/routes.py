"""Read-only preview endpoints for session workspaces and immutable artifacts.

Rendering is served through the shared ``preview_engine`` single-flight
executor: identical requests share one bounded build, immutable version
previews answer ``304`` on matching ``If-None-Match``, and every response
carries a stable ``ETag`` so clients can revalidate without re-parsing.
"""

from __future__ import annotations

import json
import os
import weakref
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from openscidesk.api.http_util import assert_resolved_not_sensitive
from openscidesk.api.security import ApiHttpError
from openscidesk.osd import compute_states as team_policy
from openscidesk.osd.errors import GatewayError, WorkbenchError
from openscidesk.osd.files import UnsafeWorkspaceCandidate, WorkspaceFileService
from openscidesk.osd.preview_engine import (
    PreviewCache,
    PreviewExecutor,
    PreviewKey,
    Saturated,
    TableMaterializationCache,
    file_identity,
    if_none_match,
)

from .budget import bounded_payload
from .chemistry import inspect_chemistry
from .data_health import (
    anonymize_tabular_file,
    deanonymize_table,
    find_unverified_text_columns,
    inspect_data_health,
)
from .figures import inspect_figure
from .matrix import inspect_matrix
from .references import inspect_references
from .tabular import inspect_table, table_meta
from .trees import inspect_tree

_ROUTES = {
    "/table-meta": (table_meta, ("sheet", "sheet_id")),
    "/table": (inspect_table, ("sheet", "sheet_id", "limit", "offset", "sort", "dir", "filters")),
    "/matrix": (inspect_matrix, ("embedding", "color", "max_points", "seed", "format")),
    "/chemistry": (inspect_chemistry, ("page", "page_size")),
    "/tree": (inspect_tree, ()),
    "/figure-preflight": (inspect_figure, ()),
    "/references": (inspect_references, ()),
    "/data-health": (inspect_data_health, ()),
}

#: Bounded LRU of rendered preview bodies, keyed by :class:`PreviewKey`.
PREVIEW_CACHE = PreviewCache(max_entries=512, max_bytes=64 << 20)
#: Single-flight builder: concurrent identical previews share one build.
PREVIEW_EXECUTOR = PreviewExecutor(PREVIEW_CACHE, workers=3, max_pending=32)
#: Shared worksheet parse cache for ``/table`` (see ``preview.tabular``).
TABLE_CACHE = TableMaterializationCache(
    max_entries=32, max_bytes=64 << 20, query_cache_entries=128
)

_PREVIEW_BUILD_TIMEOUT = 12.0


class _BuildSource:
    """A descriptor owned by one build, not by the request that asked for it.

    A build can outlive its request: the request gives up after
    ``_PREVIEW_BUILD_TIMEOUT`` and closes its own descriptor, and the kernel
    then gives that number to the next file anybody opens. A build that still
    read ``/proc/self/fd/<n>`` would render that other file, and cache it
    under this file's key. The duplicate is closed when the build ends, or
    when the build is dropped without having run.
    """

    def __init__(self, descriptor: int) -> None:
        root = next(
            (p for p in (Path("/proc/self/fd"), Path("/dev/fd")) if p.is_dir()), None
        )
        if root is None:
            raise GatewayError(503, "descriptor-backed preview is unavailable")
        own = os.dup(descriptor)
        self.path = root / str(own)
        self.close = weakref.finalize(self, os.close, own)


def _canonical_params(opts: dict) -> tuple:
    """Freeze request options into a deterministic, hashable key component."""

    def canon(value):
        if isinstance(value, dict):
            return ("d",) + tuple(
                sorted((str(k), canon(v)) for k, v in value.items())
            )
        if isinstance(value, (list, tuple)):
            return ("l",) + tuple(canon(v) for v in value)
        if isinstance(value, bool):
            return ("b", value)
        if isinstance(value, int):
            return ("i", int(value))
        return ("s", str(value))

    return tuple(sorted((str(k), canon(v)) for k, v in opts.items()))


def _assert_not_sensitive(root: Path, candidate: Path, raw_rel: str = "") -> None:
    try:
        assert_resolved_not_sensitive(str(root), candidate, raw_rel)
    except ApiHttpError as exc:
        raise GatewayError(exc.status_code, exc.message, exc.code) from None


def _artifact_matches_session(store, artifact: dict, session_id: str | None) -> bool:
    if session_id is None:
        return True
    art_project = artifact.get("project_id")
    if art_project is not None:
        frame = store.get_frame(session_id)
        return bool(frame and str(frame.get("project_id")) == str(art_project))
    return artifact.get("root_frame_id") == session_id


def _target(params, cfg, store, runner, identity):
    version_id = params.get("version_id")
    artifact_id = params.get("artifact_id")
    session_id = params.get("session_id")
    versioned = bool(artifact_id or version_id)
    version = None
    if versioned:
        version = store.version_meta(version_id) if version_id else None
        if version_id and (
            not version or artifact_id not in (None, version["artifact_id"])
        ):
            raise FileNotFoundError()
        artifact = store.get_artifact(artifact_id or version["artifact_id"])
        if not artifact or not _artifact_matches_session(store, artifact, session_id):
            raise FileNotFoundError()
        if session_id is None:
            session_id = artifact.get("root_frame_id")
        if session_id and not team_policy.may_use_session(store, identity, session_id):
            raise FileNotFoundError()
        version = version or store.version_meta(artifact["latest_version_id"])
        if not version or not version.get("snapshot_path"):
            raise FileNotFoundError()
        raw = version["snapshot_path"]
        roots = [
            Path(cfg.data_dir) / "osd-cache",
            Path(cfg.data_dir) / "artifact-versions",
        ]
        if session_id:
            try:
                roots.append(Path(runner.active_workspace_for(session_id)))
            except (FileNotFoundError, GatewayError):
                pass
        if getattr(cfg, "artifacts_dir", None):
            roots.append(Path(cfg.artifacts_dir))
        filename = Path(artifact["filename"]).name
    else:
        if session_id:
            frame = store.get_frame(session_id)
            if (
                not frame
                or frame.get("root_frame_id") not in (None, session_id)
                or not team_policy.may_use_session(store, identity, session_id)
            ):
                raise FileNotFoundError()
            roots = [Path(runner.active_workspace_for(session_id))]
        else:
            raise GatewayError(400, "session_id is required")
        raw = params.get("path")
        if not raw:
            raise ValueError("provide an artifact, version, or workspace path")
        filename = Path(raw).name
    path = Path(raw)
    if ".." in path.parts or "\x00" in str(path):
        raise ValueError("invalid preview path")
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        root = root.resolve()
        candidate = path if path.is_absolute() else root / path
        if candidate.is_relative_to(root) and candidate.exists():
            resolved_candidate = candidate.resolve()
            _assert_not_sensitive(
                root,
                resolved_candidate,
                str(raw),
            )
            service = WorkspaceFileService(
                data_dir=Path(cfg.data_dir),
                frame_id=lambda: session_id,
                workspace=lambda: root,
            )
            try:
                opened = service.open_verified_read(candidate.relative_to(root))
            except UnsafeWorkspaceCandidate as exc:
                raise GatewayError(403, str(exc), "sensitive_path_blocked") from None
            if versioned:
                # Immutable content-addressed snapshot: the version id is the
                # identity; the stored size avoids a descriptor stat.
                cache_source = "ver:%s" % version["version_id"]
                stamp = 0
                size = int(
                    version.get("size_bytes")
                    or os.fstat(opened.handle.fileno()).st_size
                )
                is_immutable = bool(version_id)
            else:
                # Mutable workspace file: an edit yields a new key and a
                # fresh render.
                cache_source, stamp, size = file_identity(
                    "path:%s" % os.path.realpath(candidate), opened.handle
                )
                is_immutable = False
            return opened, filename, (cache_source, stamp, size, is_immutable)
    raise FileNotFoundError()


def _free_anonymized_name(src: Path) -> str:
    """``data_anonymized.csv``, or ``data_anonymized_2.csv`` when that is taken.

    An earlier copy may have been edited since, and has its own mapping.
    """
    name = f"{src.stem}_anonymized{src.suffix}"
    number = 1
    while (src.parent / name).exists():
        number += 1
        name = f"{src.stem}_anonymized_{number}{src.suffix}"
    return name


def _handle_anonymize(handler, cfg, store, runner) -> bool:
    import re as _re

    try:
        body = handler._body()
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        session_id = body.get("session_id")
        if not isinstance(session_id, str) or not _re.fullmatch(
            r"[A-Za-z0-9_-]+", session_id
        ):
            raise GatewayError(400, "session_id is required")
        identity = getattr(handler, "_team_identity", None)
        frame = store.get_frame(session_id)
        if (
            not frame
            or frame.get("root_frame_id") not in (None, session_id)
            or not team_policy.may_use_session(store, identity, session_id)
            or not team_policy.may_control_session(store, identity, session_id)
        ):
            raise FileNotFoundError()
        raw_path = body.get("path")
        if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
            raise ValueError("path is required")
        root = Path(runner.active_workspace_for(session_id)).resolve()
        src = (Path(raw_path) if Path(raw_path).is_absolute() else root / raw_path).resolve()
        if src == root or not src.is_relative_to(root) or not src.is_file():
            raise FileNotFoundError()
        _assert_not_sensitive(root, src, raw_path)
        overwrite = body.get("overwrite", False)
        if not isinstance(overwrite, bool):
            raise ValueError("overwrite must be a boolean")
        out_name = body.get("out_filename") or _free_anonymized_name(src)
        if (
            not isinstance(out_name, str)
            or "/" in out_name
            or "\\" in out_name
            or ".." in out_name
            or "\x00" in out_name
        ):
            raise ValueError("invalid out_filename")
        out_path = (src.parent / out_name).resolve()
        if not out_path.is_relative_to(root):
            raise ValueError("output path escapes workspace")
        _assert_not_sensitive(root, out_path, out_name)
        if out_path == src:
            raise ValueError("out_path must not overwrite the source file")
        if out_path.exists() and not overwrite:
            raise GatewayError(
                409, f"{out_name} already exists; choose another name or set overwrite"
            )
        # Strictly outside workspace so re-identification keys can never be uploaded.
        mapping_dir = (Path(cfg.data_dir) / "pii-mappings" / session_id).resolve()
        columns = body.get("columns")
        if columns is not None and (
            not isinstance(columns, list) or any(not isinstance(c, str) for c in columns)
        ):
            raise ValueError("columns must be a list of column names")
        result = anonymize_tabular_file(
            src, out_path, mapping_dir, columns=columns
        )
        mapping_path = Path(result["mapping_path"])
        excluded = set(result["anonymized_columns"]) | set(result["date_columns_kept"])
        unverified_text = find_unverified_text_columns(out_path, excluded=excluded)
        handler._json(
            {
                "ok": True,
                "out_path": str(out_path.relative_to(root)),
                "output_path": str(out_path),
                "mapping_filename": mapping_path.name,
                "mapping_sha256": result["mapping_sha256"],
                "anonymized_columns": result["anonymized_columns"],
                "remaining_pii_columns": result["remaining_pii_columns"],
                "unverified_text_columns": unverified_text,
                "date_columns_kept": result["date_columns_kept"],
                "skipped_sheets": result["skipped_sheets"],
                "row_count": result["row_count"],
                "unique_values_mapped": result["unique_values_mapped"],
            },
            200,
        )
    except GatewayError as error:
        payload = {"error": error.message}
        if error.error_code:
            payload["code"] = error.error_code
        handler._json(payload, error.code)
    except FileNotFoundError:
        handler._json({"error": "source file or session not found"}, 404)
    except (ValueError, OSError) as error:
        handler._json({"error": str(error) or "anonymization failed"}, 400)
    return True


def _free_restored_name(src: Path) -> str:
    stem = src.stem
    if stem.endswith("_anonymized") and len(stem) > len("_anonymized"):
        stem = stem[: -len("_anonymized")]
    name = f"{stem}_restored{src.suffix}"
    number = 1
    while (src.parent / name).exists():
        number += 1
        name = f"{stem}_restored_{number}{src.suffix}"
    return name


def _pii_mapping_dir(cfg, session_id: str) -> Path:
    return (Path(cfg.data_dir) / "pii-mappings" / session_id).resolve()


def _authorized_session_id(handler, store, raw_session_id: Any) -> str:
    import re as _re

    if not isinstance(raw_session_id, str) or not _re.fullmatch(
        r"[A-Za-z0-9_-]+", raw_session_id
    ):
        raise GatewayError(400, "session_id is required")
    identity = getattr(handler, "_team_identity", None)
    frame = store.get_frame(raw_session_id)
    if (
        not frame
        or frame.get("root_frame_id") not in (None, raw_session_id)
        or not team_policy.may_use_session(store, identity, raw_session_id)
        or not team_policy.may_control_session(store, identity, raw_session_id)
    ):
        raise FileNotFoundError()
    return raw_session_id


def _iter_valid_pii_mappings(mapping_dir: Path) -> list[tuple[Path, bytes, dict[str, Any]]]:
    entries: list[tuple[Path, bytes, dict[str, Any]]] = []
    if not mapping_dir.is_dir() or mapping_dir.is_symlink():
        return entries
    for entry in sorted(mapping_dir.iterdir(), key=lambda p: p.name):
        if (
            entry.is_symlink()
            or not entry.is_file()
            or not entry.name.endswith(".mapping.json")
        ):
            continue
        if not entry.resolve().is_relative_to(mapping_dir):
            continue
        try:
            raw = entry.read_bytes()
            payload = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError):
            continue
        if (
            not isinstance(payload, dict)
            or payload.get("mapping_kind") != "openscidesk_anonymization"
        ):
            continue
        entries.append((entry, raw, payload))
    return entries


def _handle_list_pii_mappings(handler, cfg, store, query) -> bool:
    try:
        raw_sid = query.get("session_id")
        if isinstance(raw_sid, list):
            raw_sid = raw_sid[0] if raw_sid else None
        session_id = _authorized_session_id(handler, store, raw_sid)
        mapping_dir = _pii_mapping_dir(cfg, session_id)
        mappings: list[dict[str, Any]] = []
        import hashlib as _hashlib

        for entry, raw, payload in _iter_valid_pii_mappings(mapping_dir):
            cols = [
                str(item.get("column"))
                for item in payload.get("columns", [])
                if isinstance(item, dict) and item.get("column")
            ]
            item: dict[str, Any] = {
                "mapping_filename": entry.name,
                "source_name": str(payload.get("source_name") or ""),
                "output_path": str(payload.get("output_path") or ""),
                "columns": cols,
                "mapping_sha256": _hashlib.sha256(raw).hexdigest(),
            }
            if payload.get("output_sha256"):
                item["output_sha256"] = str(payload["output_sha256"])
            mappings.append(item)
        handler._json({"ok": True, "mappings": mappings}, 200)
    except GatewayError as error:
        payload = {"error": error.message}
        if error.error_code:
            payload["code"] = error.error_code
        handler._json(payload, error.code)
    except FileNotFoundError:
        handler._json({"error": "source file or session not found"}, 404)
    except (ValueError, OSError) as error:
        handler._json({"error": str(error) or "failed to list mappings"}, 400)
    return True


def _file_sha256(path: Path) -> str:
    import hashlib as _hashlib

    digest = _hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_mapping_for_source(
    mapping_dir: Path, src: Path, explicit_name: Any
) -> tuple[Path, dict[str, Any]]:
    if explicit_name is not None and explicit_name != "":
        if (
            not isinstance(explicit_name, str)
            or "/" in explicit_name
            or "\\" in explicit_name
            or ".." in explicit_name
            or "\x00" in explicit_name
            or not explicit_name.endswith(".mapping.json")
        ):
            raise ValueError("invalid mapping_filename")
        mapping_path_raw = mapping_dir / explicit_name
        if mapping_path_raw.is_symlink():
            raise ValueError("invalid mapping_filename")
        mapping_path = mapping_path_raw.resolve()
        if not mapping_path.is_relative_to(mapping_dir) or not mapping_path.is_file():
            raise FileNotFoundError()
        payload = json.loads(mapping_path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("mapping_kind") != "openscidesk_anonymization"
        ):
            raise ValueError("Invalid anonymization mapping file")
        return mapping_path, payload

    matches: list[tuple[Path, dict[str, Any]]] = []
    for entry, _raw, payload in _iter_valid_pii_mappings(mapping_dir):
        recorded = payload.get("output_path")
        if not isinstance(recorded, str) or not recorded:
            continue
        try:
            recorded_resolved = Path(recorded).expanduser().resolve()
        except (OSError, ValueError):
            continue
        if recorded_resolved == src:
            matches.append((entry, payload))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(entry.name for entry, _ in matches)
        raise GatewayError(
            409,
            f"Multiple anonymization mappings match {src.name} ({names}); "
            "specify mapping_filename explicitly",
        )
    raise GatewayError(
        409,
        f"No anonymization mapping matches output_path for {src.name}; "
        "specify mapping_filename explicitly",
    )


def _handle_deanonymize(handler, cfg, store, runner) -> bool:
    try:
        body = handler._body()
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        session_id = _authorized_session_id(handler, store, body.get("session_id"))
        raw_path = body.get("path")
        if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path:
            raise ValueError("path is required")
        root = Path(runner.active_workspace_for(session_id)).resolve()
        src = (
            Path(raw_path) if Path(raw_path).is_absolute() else root / raw_path
        ).resolve()
        if src == root or not src.is_relative_to(root) or not src.is_file():
            raise FileNotFoundError()
        _assert_not_sensitive(root, src, raw_path)
        mapping_dir = _pii_mapping_dir(cfg, session_id)
        mapping_path, mapping_payload = _resolve_mapping_for_source(
            mapping_dir, src, body.get("mapping_filename")
        )
        warnings: list[str] = []
        recorded_sha = mapping_payload.get("output_sha256")
        if isinstance(recorded_sha, str) and recorded_sha:
            if _file_sha256(src) != recorded_sha:
                warnings.append(
                    "Source file SHA-256 differs from the recorded anonymized output; "
                    "verify that this is the matching mapping."
                )
        overwrite = body.get("overwrite", False)
        if not isinstance(overwrite, bool):
            raise ValueError("overwrite must be a boolean")
        out_name = body.get("out_filename") or _free_restored_name(src)
        if (
            not isinstance(out_name, str)
            or "/" in out_name
            or "\\" in out_name
            or ".." in out_name
            or "\x00" in out_name
        ):
            raise ValueError("invalid out_filename")
        out_path = (src.parent / out_name).resolve()
        if not out_path.is_relative_to(root):
            raise ValueError("output path escapes workspace")
        _assert_not_sensitive(root, out_path, out_name)
        if out_path == src:
            raise ValueError("out_path must not overwrite the source file")
        if out_path.exists() and not overwrite:
            raise GatewayError(
                409, f"{out_name} already exists; choose another name or set overwrite"
            )
        result = deanonymize_table(src, mapping_path, out_path)
        response: dict[str, Any] = {
            "ok": True,
            "out_path": str(out_path.relative_to(root)),
            "output_path": str(out_path),
            "mapping_filename": mapping_path.name,
            "row_count": result["row_count"],
            "restored_values": result["restored_values"],
            "restored_columns": result["restored_columns"],
        }
        if warnings:
            response["warnings"] = warnings
        handler._json(response, 200)
    except GatewayError as error:
        payload = {"error": error.message}
        if error.error_code:
            payload["code"] = error.error_code
        handler._json(payload, error.code)
    except FileNotFoundError:
        handler._json({"error": "source file or session not found"}, 404)
    except (ValueError, OSError) as error:
        handler._json({"error": str(error) or "deanonymization failed"}, 400)
    return True


def handle(handler, method, rest, query, cfg, store, runner) -> bool:
    if method == "POST" and rest == "/anonymize":
        return _handle_anonymize(handler, cfg, store, runner)
    if method == "GET" and rest == "/pii-mappings":
        return _handle_list_pii_mappings(handler, cfg, store, query)
    if method == "POST" and rest == "/deanonymize":
        return _handle_deanonymize(handler, cfg, store, runner)
    if method != "GET" or rest not in _ROUTES:
        return False
    inspect, accepted = _ROUTES[rest]
    # Minimal test doubles expose only ``_body``/``_json``; only a real HTTP
    # handler can carry conditional headers or write raw bytes.
    send = getattr(handler, "_send", None)
    send = send if callable(send) else None
    request_etag = None
    headers = getattr(handler, "headers", None)
    if headers is not None:
        get_header = getattr(headers, "get", None)
        if callable(get_header):
            request_etag = get_header("If-None-Match")
    # Defaults the Saturated/Timeout replies can reference if a failure
    # happens before the key is derived; the real values overwrite them.
    etag = ""
    cache_control = "private, no-cache"
    try:
        params = {k: v[0] if isinstance(v, list) and v else v for k, v in query.items()}
        opts = {k: params[k] for k in accepted if k in params}
        for key in ("page", "page_size", "offset", "limit", "seed", "max_points"):
            if key in opts:
                opts[key] = int(opts[key])
        if rest == "/table":
            if "dir" in opts:
                direction = str(opts["dir"] or "").strip().lower()
                if direction not in ("", "asc", "desc"):
                    raise ValueError("invalid sort dir")
                opts["dir"] = direction
            parsed_filters: dict[str, str] = {}
            if "filters" in opts:
                raw_filters = opts["filters"]
                if isinstance(raw_filters, str):
                    raw_filters = json.loads(raw_filters) if raw_filters.strip() else {}
                if not isinstance(raw_filters, dict):
                    raise ValueError("filters must be a JSON object")
                parsed_filters.update(
                    {
                        str(k): str(v)
                        for k, v in raw_filters.items()
                        if str(k) and v is not None and str(v) != ""
                    }
                )
            for key, value in params.items():
                if key.startswith("q_") and key[2:] and value is not None and str(value) != "":
                    parsed_filters[key[2:]] = str(value)
            if parsed_filters:
                opts["filters"] = parsed_filters
            else:
                opts.pop("filters", None)
        opened, filename, (cache_source, stamp, size, is_immutable) = _target(
            params, cfg, store, runner, getattr(handler, "_team_identity", None)
        )
        key = PreviewKey(rest, cache_source, stamp, size, _canonical_params(opts))
        etag = key.etag()
        # Immutable versions never change, so a matching client revalidation
        # answers 304 for a year; mutable paths must always be re-checked.
        cache_control = (
            "private, max-age=31536000, immutable"
            if is_immutable
            else "private, no-cache"
        )
        with opened:
            if send is not None and if_none_match(request_etag, etag):
                send(
                    304,
                    b"",
                    "application/json",
                    extra={"ETag": etag, "Cache-Control": cache_control},
                )
                return True
            source = _BuildSource(opened.handle.fileno())

            def build():
                # Only /table understands the parse-cache identity; every other
                # inspector has a keyword-only signature of its own.
                identity = (
                    {"_cache_key": (cache_source, stamp, size)}
                    if rest == "/table"
                    else {}
                )
                try:
                    inspected = inspect(
                        source.path, filename=filename, **identity, **opts
                    )
                finally:
                    source.close()
                payload = bounded_payload({"ok": True, **inspected})
                return (
                    json.dumps(
                        payload, ensure_ascii=False, allow_nan=False
                    ).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            result = PREVIEW_EXECUTOR.get_or_build(
                key, build, timeout=_PREVIEW_BUILD_TIMEOUT
            )
    except WorkbenchError as error:
        handler._json(
            {"error": "preview unavailable", "code": error.code}, error.status
        )
    except Saturated:
        # Admission control: shed load rather than queue unboundedly. The
        # client's cache is still valid, so a short retry usually hits.
        if send is not None:
            send(
                503,
                b'{"error": "preview queue is busy; retry shortly"}',
                "application/json; charset=utf-8",
                extra={"Retry-After": "2", "ETag": etag},
            )
        else:
            handler._json({"error": "preview queue is busy; retry shortly"}, 503)
    except TimeoutError:
        # Note: TimeoutError is an OSError; this clause must stay above the
        # generic OSError arm so a slow build is a 504, not a 400.
        if send is not None:
            send(
                504,
                b'{"error": "preview build timed out"}',
                "application/json; charset=utf-8",
                extra={"ETag": etag},
            )
        else:
            handler._json({"error": "preview build timed out"}, 504)
    except GatewayError as error:
        payload = {"error": error.message}
        if error.error_code:
            payload["code"] = error.error_code
        handler._json(payload, error.code)
    except FileNotFoundError:
        handler._json({"error": "preview source not found"}, 404)
    except ImportError:
        handler._json({"error": "optional preview dependency unavailable"}, 503)
    except (OSError, ValueError, OverflowError, TypeError, EOFError, BadZipFile):
        handler._json({"error": "invalid, unsupported or oversized preview"}, 400)
    else:
        if send is not None:
            send(
                200,
                result.body,
                result.content_type,
                extra={"ETag": result.etag, "Cache-Control": cache_control},
            )
        else:
            # Test doubles without _json byte transport still see the exact
            # payload the wire carries.
            handler._json(json.loads(result.body.decode("utf-8")), 200)
    return True
