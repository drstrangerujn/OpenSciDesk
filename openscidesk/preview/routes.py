"""Read-only preview endpoints for session workspaces and immutable artifacts."""

from __future__ import annotations

from pathlib import Path
from zipfile import BadZipFile

from openai4s.host.files import WorkspaceFileService
from openai4s.server import team_policy
from openai4s.server.artifact_workbench import WorkbenchError
from openai4s.server.errors import GatewayError

from .budget import bounded_payload
from .chemistry import inspect_chemistry
from .figures import inspect_figure
from .matrix import inspect_matrix
from .references import inspect_references
from .tabular import inspect_table, table_meta
from .trees import inspect_tree

_ROUTES = {
    "/table-meta": (table_meta, ("sheet", "sheet_id")),
    "/table": (inspect_table, ("sheet", "sheet_id", "limit", "offset")),
    "/matrix": (inspect_matrix, ("embedding", "color", "max_points", "seed")),
    "/chemistry": (inspect_chemistry, ("page", "page_size")),
    "/tree": (inspect_tree, ()),
    "/figure-preflight": (inspect_figure, ()),
    "/references": (inspect_references, ()),
}


def _target(params, cfg, store, runner, identity):
    version_id = params.get("version_id")
    artifact_id = params.get("artifact_id")
    session_id = params.get("session_id")
    if artifact_id or version_id:
        version = store.version_meta(version_id) if version_id else None
        if version_id and (
            not version or artifact_id not in (None, version["artifact_id"])
        ):
            raise FileNotFoundError()
        artifact = store.get_artifact(artifact_id or version["artifact_id"])
        if not artifact or session_id not in (None, artifact.get("root_frame_id")):
            raise FileNotFoundError()
        session_id = artifact.get("root_frame_id")
        if not team_policy.may_use_session(store, identity, session_id):
            raise FileNotFoundError()
        version = version or store.version_meta(artifact["latest_version_id"])
        if not version or not version.get("snapshot_path"):
            raise FileNotFoundError()
        raw = version["snapshot_path"]
        roots = [Path(cfg.data_dir) / "artifact-versions"]
        if session_id:
            roots.append(Path(runner.active_workspace_for(session_id)))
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
        elif identity is None:
            roots = [Path(cfg.artifacts_dir), Path(cfg.data_dir) / "agent-workspaces"]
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
            service = WorkspaceFileService(
                data_dir=Path(cfg.data_dir),
                frame_id=lambda: session_id,
                workspace=lambda: root,
            )
            return service.open_verified_read(candidate.relative_to(root)), filename
    raise FileNotFoundError()


def handle(handler, method, rest, query, cfg, store, runner) -> bool:
    if method != "GET" or rest not in _ROUTES:
        return False
    inspect, accepted = _ROUTES[rest]
    try:
        params = {k: v[0] if isinstance(v, list) and v else v for k, v in query.items()}
        opts = {k: params[k] for k in accepted if k in params}
        for key in ("page", "page_size", "offset", "limit", "seed", "max_points"):
            if key in opts:
                opts[key] = int(opts[key])
        opened, filename = _target(
            params, cfg, store, runner, getattr(handler, "_team_identity", None)
        )
        with opened:
            descriptor = str(opened.handle.fileno())
            fdpath = next(
                (
                    p / descriptor
                    for p in (Path("/proc/self/fd"), Path("/dev/fd"))
                    if p.is_dir()
                ),
                None,
            )
            if fdpath is None:
                raise GatewayError(503, "descriptor-backed preview is unavailable")
            result = bounded_payload(
                {"ok": True, **inspect(fdpath, filename=filename, **opts)}
            )
    except WorkbenchError as error:
        handler._json(
            {"error": "preview unavailable", "code": error.code}, error.status
        )
    except GatewayError as error:
        handler._json({"error": error.message}, error.code)
    except FileNotFoundError:
        handler._json({"error": "preview source not found"}, 404)
    except ImportError:
        handler._json({"error": "optional preview dependency unavailable"}, 503)
    except (OSError, ValueError, OverflowError, TypeError, EOFError, BadZipFile):
        handler._json({"error": "invalid, unsupported or oversized preview"}, 400)
    else:
        handler._json(result, 200)
    return True
