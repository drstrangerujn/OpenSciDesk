"""v1 Store, Runner, and Config adapters for `/osd` route handlers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import os
import re
import stat
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from openscidesk.api.context import ApiContext
from openscidesk.api.http_util import (
    assert_resolved_not_sensitive,
    ensure_filesystem_root,
    is_sensitive_name,
    is_sensitive_rel_path,
    row_dict,
)
from openscidesk.api.routes.artifacts import persist_project_artifact
from openscidesk.api.security import ApiHttpError
from openscidesk.control.ledger import now_ms
from openscidesk.osd.errors import OsdError
from openscidesk.osd.files import FILE_MODE, harden_dir
from openscidesk.osd.local_folders import SENSITIVE_DIR_NAMES
from openscidesk.osd.skills_versions import V1SkillVersionRepository
from openscidesk.runtime.ports import CredentialPort
from openscidesk.store import StoreDB

_MIME_TO_EXT: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/x-tex": ".tex",
    "text/x-tex": ".tex",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "application/json": ".json",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/html": ".html",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/zip": ".zip",
}

_SAFE_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,12}$")


def _safe_extension(path_str: str | None, mime: str | None) -> str:
    if path_str:
        suffix = Path(path_str).suffix.lower()
        if _SAFE_EXT_RE.fullmatch(suffix):
            return suffix
    base_mime = str(mime or "").split(";", 1)[0].strip().lower()
    if base_mime in _MIME_TO_EXT:
        return _MIME_TO_EXT[base_mime]
    guessed = mimetypes.guess_extension(base_mime) if base_mime else None
    if guessed and _SAFE_EXT_RE.fullmatch(guessed.lower()):
        return guessed.lower()
    return ".bin"


def _infer_kind_for_ext(ext: str) -> Literal["figure", "table", "document", "code", "data", "other"]:
    e = ext.lower()
    if e in {".png", ".jpg", ".jpeg", ".webp", ".svg", ".tif", ".tiff"}:
        return "figure"
    if e in {".csv", ".tsv", ".xlsx", ".xls", ".parquet"}:
        return "table"
    if e in {".pdf", ".docx", ".doc", ".tex", ".md", ".html", ".rtf"}:
        return "document"
    if e in {".py", ".r", ".sh", ".ipynb", ".qmd", ".js", ".ts"}:
        return "code"
    if e in {".json", ".yaml", ".yml", ".h5ad", ".rds", ".npz", ".sdf", ".pdb"}:
        return "data"
    return "other"


def _is_sensitive_dir_segment(name: str) -> bool:
    low = name.strip().casefold()
    return is_sensitive_name(name) or low in SENSITIVE_DIR_NAMES


@dataclass
class OsdConfig:
    """Minimal configuration surface consumed by `/osd` routes."""

    data_dir: Path
    artifacts_dir: Path | None = None
    team_mode: bool = False
    skills_dir: Path | None = None
    store: Any = None

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        if self.artifacts_dir is None:
            self.artifacts_dir = self.data_dir / "osd-cache"
        else:
            self.artifacts_dir = Path(self.artifacts_dir).expanduser().resolve()
        if self.skills_dir is not None:
            self.skills_dir = Path(self.skills_dir).expanduser().resolve()

    @property
    def osd_cache_dir(self) -> Path:
        return self.data_dir / "osd-cache"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "openscidesk.db"


class OsdStore:
    """v1 ``StoreDB`` + ``CredentialPort`` adapter implementing the `/osd` store surface."""

    def __init__(
        self,
        store: StoreDB,
        *,
        data_dir: Path | str,
        credentials: CredentialPort | None = None,
    ) -> None:
        self._store = store
        self._data_dir = Path(data_dir).expanduser().resolve()
        self._credentials = credentials
        self._skill_repo: V1SkillVersionRepository | None = None

    @property
    def db_path(self) -> Path:
        return self._store.path

    @property
    def osd_cache_dir(self) -> Path:
        return self._data_dir / "osd-cache"

    @property
    def raw_store(self) -> StoreDB:
        return self._store

    def skill_versions(self) -> V1SkillVersionRepository:
        if self._skill_repo is None:
            self._skill_repo = V1SkillVersionRepository(self._store)
        return self._skill_repo

    # -- Settings & secrets --------------------------------------------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._store.fetchone("SELECT value FROM setting WHERE key = ?", (str(key),))
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (TypeError, ValueError):
            return default

    def set_setting(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        stamp = now_ms()
        with self._store.tx() as db:
            db.execute(
                """INSERT INTO setting (key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
                (str(key), encoded, stamp),
            )

    def get_secret_setting(self, key: str, default: Any = None) -> Any:
        if self._credentials is None:
            return default
        try:
            val = self._credentials.get(str(key))
        except Exception:  # noqa: BLE001
            return default
        return default if val is None else val

    def set_secret_setting(self, key: str, value: str | None) -> None:
        if self._credentials is None:
            raise OsdError(
                503, "credential store is not configured", "credentials_unavailable"
            )
        if value is None or not str(value):
            self._credentials.delete(str(key))
        else:
            self._credentials.put(str(key), str(value))

    # -- Projects & sessions (frames) ----------------------------------------

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._store.fetchone(
            "SELECT * FROM project WHERE id = ?", (str(project_id),)
        )
        return row_dict(row) if row is not None else None

    def get_frame(self, session_id: str) -> dict[str, Any] | None:
        row = self._store.fetchone(
            "SELECT * FROM session WHERE id = ?", (str(session_id),)
        )
        if row is None:
            return None
        data = row_dict(row)
        data["frame_id"] = data["id"]
        data["root_frame_id"] = data["id"]
        return data

    def active_session_branch(self, session_id: str) -> list[str]:
        row = self._store.fetchone(
            "SELECT id FROM session WHERE id = ?", (str(session_id),)
        )
        return [str(row["id"])] if row is not None else []

    # -- Artifacts & version materialization ---------------------------------

    def _materialize_blob(self, sha256: str, ext: str) -> Path:
        cache_dir = self.osd_cache_dir
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        harden_dir(cache_dir)
        target = cache_dir / f"{sha256}{ext}"
        blob_row = self._store.fetchone("SELECT size FROM blob WHERE sha256 = ?", (sha256,))
        if blob_row is None:
            raise KeyError(sha256)
        expected_size = int(blob_row["size"])
        try:
            st = os.lstat(target)
        except OSError:
            st = None
        if st is not None and stat.S_ISREG(st.st_mode) and st.st_size == expected_size:
            return target
        raw = self._store.get_blob(sha256, verify=True)
        tmp = cache_dir / f".{sha256}.{uuid.uuid4().hex[:8]}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
        try:
            if os.name == "posix":
                with contextlib.suppress(OSError):
                    os.fchmod(fd, FILE_MODE)
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        return target

    def _format_artifact_row(self, row: Any) -> dict[str, Any]:
        data = row_dict(row)
        data["artifact_id"] = data["id"]
        data["filename"] = data["path"]
        return data

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        row = self._store.fetchone(
            """SELECT a.*,
                      av.id AS latest_version_id,
                      av.version_no AS latest_version_no,
                      av.sha256 AS latest_sha256,
                      av.mime AS latest_mime,
                      av.run_id AS latest_run_id,
                      r.session_id AS root_frame_id
               FROM artifact a
               LEFT JOIN artifact_version av ON av.artifact_id = a.id
                 AND av.version_no = (
                   SELECT MAX(version_no) FROM artifact_version WHERE artifact_id = a.id
                 )
               LEFT JOIN run r ON r.id = av.run_id
               WHERE a.id = ?""",
            (str(artifact_id),),
        )
        if row is None:
            return None
        return self._format_artifact_row(row)

    def version_meta(self, version_id: str) -> dict[str, Any] | None:
        row = self._store.fetchone(
            """SELECT av.*,
                      a.project_id AS project_id,
                      a.path AS artifact_path,
                      a.kind AS artifact_kind,
                      a.title AS artifact_title,
                      b.size AS size_bytes
               FROM artifact_version av
               JOIN artifact a ON a.id = av.artifact_id
               JOIN blob b ON b.sha256 = av.sha256
               WHERE av.id = ?""",
            (str(version_id),),
        )
        if row is None:
            return None
        sha = str(row["sha256"])
        art_path = str(row["artifact_path"])
        mime = str(row["mime"])
        ext = _safe_extension(art_path, mime)
        cached_path = self._materialize_blob(sha, ext)
        raw_meta = row["meta"]
        try:
            parsed_meta = json.loads(raw_meta) if isinstance(raw_meta, str) else {}
        except (TypeError, ValueError):
            parsed_meta = {}
        return {
            "id": str(row["id"]),
            "version_id": str(row["id"]),
            "artifact_id": str(row["artifact_id"]),
            "project_id": str(row["project_id"]),
            "version_no": int(row["version_no"]),
            "sha256": sha,
            "checksum": sha,
            "mime": mime,
            "run_id": row["run_id"],
            "producing_cell_id": row["run_id"],
            "size_bytes": int(row["size_bytes"]),
            "path": art_path,
            "filename": art_path,
            "snapshot_path": str(cached_path),
            "meta": parsed_meta,
            "created_at": int(row["created_at"]),
        }

    def resolve_artifact_path(self, artifact_or_version_id: str) -> str | None:
        ident = str(artifact_or_version_id or "")
        if not ident:
            return None
        ver = self.version_meta(ident)
        if ver is not None:
            return str(ver["snapshot_path"])
        art = self.get_artifact(ident)
        if art is not None and art.get("latest_version_id"):
            latest = self.version_meta(str(art["latest_version_id"]))
            if latest is not None:
                return str(latest["snapshot_path"])
        return None

    def list_artifacts(
        self, filters: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        flt = dict(filters or {})
        project_id = flt.get("project_id")
        if project_id is None and flt.get("root_frame_id"):
            sess = self.get_frame(str(flt["root_frame_id"]))
            if sess is not None:
                project_id = sess["project_id"]
        sql = """SELECT a.*,
                        av.id AS latest_version_id,
                        av.version_no AS latest_version_no,
                        av.sha256 AS latest_sha256,
                        av.mime AS latest_mime,
                        av.run_id AS latest_run_id
                 FROM artifact a
                 LEFT JOIN artifact_version av ON av.artifact_id = a.id
                   AND av.version_no = (
                     SELECT MAX(version_no) FROM artifact_version WHERE artifact_id = a.id
                   )
                 WHERE a.deleted_at IS NULL"""
        params: list[Any] = []
        if project_id is not None:
            sql += " AND a.project_id = ?"
            params.append(str(project_id))
        sql += " ORDER BY a.path ASC"
        rows = self._store.fetchall(sql, tuple(params))
        return [self._format_artifact_row(r) for r in rows]

    def list_versions(self, artifact_id: str) -> list[dict[str, Any]]:
        rows = self._store.fetchall(
            """SELECT av.*, b.size AS size_bytes
               FROM artifact_version av
               JOIN blob b ON b.sha256 = av.sha256
               WHERE av.artifact_id = ?
               ORDER BY av.version_no DESC""",
            (str(artifact_id),),
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            item = row_dict(r)
            item["version_id"] = item["id"]
            item["checksum"] = item["sha256"]
            item["producing_cell_id"] = item["run_id"]
            out.append(item)
        return out


class _OsdSessionEmitter:
    """Forwards `/osd` artifact/progress notices to v1 ``WsHub.notify``."""

    def __init__(self, notify: Callable[[str], None], session_id: str) -> None:
        self._notify = notify
        self._session_id = session_id

    def emit(self, *_args: Any, **_kwargs: Any) -> None:
        self._notify(self._session_id)

    def __call__(self, *_args: Any, **_kwargs: Any) -> None:
        self._notify(self._session_id)


class _OsdHubAdapter:
    def __init__(self, ctx: ApiContext) -> None:
        self._ctx = ctx

    def emitter(self, session_id: str) -> _OsdSessionEmitter:
        return _OsdSessionEmitter(self._ctx.ws_hub.notify, str(session_id))


class _OsdArtifactsAdapter:
    def __init__(self, ctx: ApiContext, runner: OsdRunner) -> None:
        self._ctx = ctx
        self._runner = runner

    def _resolve_target(self, target: Any) -> tuple[str, str | None]:
        project_id: str | None = None
        session_id: str | None = None
        if isinstance(target, Mapping):
            project_id = target.get("project_id")
            session_id = target.get("session_id") or target.get("root_frame_id")
        elif isinstance(target, str):
            session_id = target
        else:
            project_id = getattr(target, "project_id", None)
            session_id = getattr(target, "session_id", None) or getattr(
                target, "root_frame_id", None
            )
        if session_id and not project_id:
            row = self._ctx.store.fetchone(
                "SELECT project_id FROM session WHERE id = ?", (str(session_id),)
            )
            if row is not None:
                project_id = str(row["project_id"])
        if not project_id:
            raise OsdError(400, "target must resolve to a project_id", "invalid_target")
        return str(project_id), (str(session_id) if session_id else None)

    def register_file(
        self,
        target: Any,
        path: Path | str,
        mime: str | None = None,
        emitter: Any = None,
        *,
        expected_checksum: str | None = None,
        kind: Literal["figure", "table", "document", "code", "data", "other"] | None = None,
        title: str = "",
        run_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        project_id, session_id = self._resolve_target(target)
        file_path = Path(path).expanduser().resolve()
        if not file_path.is_file():
            raise FileNotFoundError(f"artifact file not found: {file_path}")

        proj = self._ctx.store.fetchone(
            "SELECT root_path FROM project WHERE id = ?", (project_id,)
        )
        if proj is None:
            raise OsdError(404, f"project {project_id!r} not found", "not_found")
        root_str = str(proj["root_path"])
        try:
            root = ensure_filesystem_root(root_str)
        except ApiHttpError:
            root = None

        if root is not None and file_path.is_relative_to(root):
            rel_path = file_path.relative_to(root).as_posix()
            try:
                assert_resolved_not_sensitive(str(root), file_path, rel_path)
            except ApiHttpError as exc:
                raise OsdError(exc.status_code, exc.message, exc.code) from None
        else:
            if is_sensitive_rel_path(file_path.name):
                raise OsdError(
                    403,
                    f"Access to sensitive path {file_path.name!r} is forbidden.",
                    "sensitive_path_blocked",
                )
            rel_path = file_path.name

        raw = file_path.read_bytes()
        if expected_checksum is not None:
            digest = hashlib.sha256(raw).hexdigest()
            if digest != str(expected_checksum).lower():
                raise ValueError(
                    f"checksum mismatch for {rel_path}: expected {expected_checksum}, got {digest}"
                )

        ext = file_path.suffix.lower()
        eff_mime = mime or mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        eff_kind = kind or _infer_kind_for_ext(ext)

        result = persist_project_artifact(
            self._ctx,
            project_id=project_id,
            rel_path=rel_path,
            raw=raw,
            kind=eff_kind,
            title=title or file_path.name,
            mime=eff_mime,
            run_id=run_id,
            session_id=session_id,
            meta=meta,
        )
        if callable(emitter):
            emitter()
        elif hasattr(emitter, "emit") and callable(emitter.emit):
            emitter.emit()
        version = result["version"]
        return {
            "artifact_id": result["id"],
            "version_id": version["id"],
            "version_no": version["version_no"],
            "sha256": version["sha256"],
            "checksum": version["sha256"],
            "path": result["path"],
            "project_id": project_id,
            "mime": version["mime"],
            "artifact": result,
            "version": version,
        }


class OsdRunner:
    """v1 ``ApiContext`` adapter implementing the `/osd` runner surface."""

    def __init__(
        self,
        ctx: ApiContext,
        *,
        data_dir: Path | str,
        default_workspace: Path | str | None = None,
    ) -> None:
        self._ctx = ctx
        self._data_dir = Path(data_dir).expanduser().resolve()
        self._default_workspace = (
            Path(default_workspace).expanduser().resolve()
            if default_workspace is not None
            else None
        )
        self.artifacts = _OsdArtifactsAdapter(ctx, self)
        self.hub = _OsdHubAdapter(ctx)
        self._sessions: dict[str, Any] = {}

    def _validate_workspace_root(self, root: Path) -> Path:
        resolved = root.resolve()
        if not resolved.is_dir():
            raise OsdError(
                409,
                f"project workspace root does not exist: {resolved}",
                "project_root_unset",
            )
        # O21 §2.2 #4: refuse project roots that contain (or equal, or lie inside) data_dir
        # so PII mappings, DBs, and credentials can never be exposed inside a workspace.
        if (
            resolved == self._data_dir
            or self._data_dir.is_relative_to(resolved)
            or resolved.is_relative_to(self._data_dir)
        ):
            raise OsdError(
                403,
                "project workspace root cannot contain or overlap the OpenSciDesk data directory",
                "unsafe_workspace_root",
            )
        for part in resolved.parts:
            if part and _is_sensitive_dir_segment(part):
                raise OsdError(
                    403,
                    f"project workspace root contains sensitive directory {part!r}",
                    "sensitive_path_blocked",
                )
        return resolved

    def active_workspace_for(self, session_id: str) -> str:
        row = self._ctx.store.fetchone(
            """SELECT p.root_path
               FROM session s
               JOIN project p ON p.id = s.project_id
               WHERE s.id = ?""",
            (str(session_id),),
        )
        if row is None:
            raise OsdError(404, f"session {session_id!r} not found", "not_found")
        try:
            root = ensure_filesystem_root(str(row["root_path"]))
        except ApiHttpError as exc:
            raise OsdError(exc.status_code, exc.message, exc.code) from None
        return str(self._validate_workspace_root(root))

    def resolve_safe_path(self, session_id: str, rel_path: str) -> Path:
        """Resolve *rel_path* inside *session_id*'s workspace, blocking sensitive paths."""
        root_str = self.active_workspace_for(session_id)
        root = Path(root_str)
        raw = str(rel_path or "")
        if not raw or "\x00" in raw:
            raise OsdError(400, "invalid relative path", "invalid_path")
        candidate = (root / raw).resolve()
        try:
            assert_resolved_not_sensitive(root_str, candidate, raw)
        except ApiHttpError as exc:
            raise OsdError(exc.status_code, exc.message, exc.code) from None
        return candidate


__all__ = [
    "OsdConfig",
    "OsdRunner",
    "OsdStore",
]
