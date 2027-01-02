"""openscidesk/api/http_util.py - shared decoding, lookup, path, and error-mapping helpers."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import msgspec
from starlette.requests import Request
from starlette.websockets import WebSocket

from openscidesk.api.context import ApiContext
from openscidesk.api.security import ApiHttpError, conflict_error
from openscidesk.control.auto_mode import TurnActiveConflictError
from openscidesk.control.events import Item
from openscidesk.control.turns import RestrictedProjectError, UnknownModelPriceError
from openscidesk.runtime.ports import CredentialStoreError
from openscidesk.store import ApprovalStateError, DbError, DbRow, StoreDB

SENSITIVE_PATH_NAMES: frozenset[str] = frozenset(
    {
        ".openscidesk",
        ".openai4s",
        ".env",
        ".ssh",
        ".aws",
        ".gnupg",
        ".netrc",
        ".npmrc",
        "id_rsa",
        "id_ed25519",
        ".git-credentials",
        ".pypirc",
        ".renviron",
        "credentials.json",
    }
)
_LOCAL_LLM_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


_HASH_CHUNK_BYTES = 1024 * 1024


def sha256_file(path: Path) -> tuple[str, int]:
    """Stream-hash a file in 1 MiB chunks, returning ``(hex_digest, byte_size)``."""
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(_HASH_CHUNK_BYTES):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def is_synthetic_uri_root(root_path: str) -> bool:
    """Return True for non-filesystem URI roots such as ``v063://project/...``."""
    raw = (root_path or "").strip()
    return not raw or bool(_URI_SCHEME_RE.match(raw))


def ensure_filesystem_root(root_path: str) -> Path:
    """Validate that a project root is a local filesystem path (not a synthetic URI)."""
    if is_synthetic_uri_root(root_path):
        raise ApiHttpError(
            409,
            "project_root_unset",
            f"Project workspace root is not set to a local directory ({root_path!r}).",
            detail={"root_path": root_path},
        )
    return Path(root_path).resolve()


def map_credential_store_error(exc: CredentialStoreError) -> ApiHttpError:
    """Map unsafe credential store state (e.g. 0644 permissions) to HTTP 400 with hint."""
    msg = str(exc)
    low = msg.lower()
    if "permission" in low or "0600" in low or "0700" in low:
        return ApiHttpError(
            400,
            "credential_store_permissions",
            f"{msg}. Run 'chmod 600 credentials.json' (and 'chmod 700' on its parent directory) to fix.",
        )
    return ApiHttpError(
        400,
        "credential_store_permissions",
        f"Credential store error: {msg}. Ensure credentials.json is a regular file with 0600 permissions.",
    )


def is_sensitive_name(name: str) -> bool:
    low = name.strip().casefold()
    return low in SENSITIVE_PATH_NAMES or low.startswith(".env.")


def is_sensitive_rel_path(rel_path: str) -> bool:
    for part in rel_path.replace("\\", "/").split("/"):
        if part and part not in (".", "..") and is_sensitive_name(part):
            return True
    return False


def assert_not_sensitive_path(rel_path: str) -> None:
    if is_sensitive_rel_path(rel_path):
        raise ApiHttpError(
            403,
            "sensitive_path_blocked",
            f"Access to sensitive path {rel_path!r} is forbidden.",
        )


def assert_resolved_not_sensitive(root_path: str, target: Path, raw_rel: str = "") -> None:
    root = Path(root_path).resolve()
    try:
        rel = target.relative_to(root)
    except ValueError as exc:
        raise ApiHttpError(400, "invalid_path", "Path escapes project root.") from exc
    for part in rel.parts:
        if is_sensitive_name(part):
            raise ApiHttpError(
                403,
                "sensitive_path_blocked",
                f"Access to sensitive path {raw_rel or rel.as_posix()!r} is forbidden.",
            )


def content_disposition_attachment(filename: str) -> str:
    """Build RFC 6266 + RFC 5987 Content-Disposition safe for non-Latin filenames (P2-14)."""
    cleaned = (
        filename.replace('"', "_")
        .replace("\\", "_")
        .replace("\r", "")
        .replace("\n", "")
        .strip()
        or "download"
    )
    ascii_fallback = (
        "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in cleaned).strip()
        or "download"
    )
    if ascii_fallback == cleaned:
        return f'attachment; filename="{ascii_fallback}"'
    encoded = quote(cleaned, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def is_local_base_url(base_url: str) -> bool:
    if not base_url:
        return False
    try:
        host = (urlparse(base_url).hostname or "").strip().lower()
    except ValueError:
        return False
    return host in _LOCAL_LLM_HOSTS


def ensure_llm_allowed(
    ctx: ApiContext,
    *,
    project_id: str | None = None,
    model: str | None = None,
) -> str:
    """Validate provider availability (503) and restricted-project policy (403) before LLM calls."""
    eff_model = model or ctx.default_model or ctx.turn_loop.default_model
    if ctx.is_model_configured is not None:
        if not ctx.is_model_configured(eff_model):
            raise ApiHttpError(
                503,
                "provider_not_configured",
                f"No LLM provider is configured for model {eff_model!r}. "
                "Add a provider credential via PUT /v2/credentials/{name} or set an API key environment variable.",
                detail={"model": eff_model},
            )
    if project_id is not None:
        prow = ctx.store.fetchone(
            "SELECT data_class FROM project WHERE id = ?", (project_id,)
        )
        if prow is not None and str(prow["data_class"]) == "restricted":
            local_ok = False
            if ctx.is_model_local is not None:
                local_ok = bool(ctx.is_model_local(eff_model))
            elif ctx.llm is not None:
                if getattr(ctx.llm, "is_local", False):
                    local_ok = True
                else:
                    burl = getattr(ctx.llm, "base_url", "")
                    local_ok = is_local_base_url(str(burl)) if burl else False
            if not local_ok:
                raise ApiHttpError(
                    403,
                    "restricted_project",
                    "Outbound non-local LLM calls are blocked on restricted projects.",
                    detail={"project_id": project_id, "model": eff_model},
                )
    return eff_model


def get_ctx(request: Request | WebSocket) -> ApiContext:
    return request.app.state.ctx


def row_dict(row: DbRow) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


async def decode_body(
    request: Request, tp: type[Any], *, allow_empty: bool = False
) -> Any:
    raw = await request.body()
    if not raw or not raw.strip():
        if allow_empty:
            return tp()
        raise ApiHttpError(422, "validation_error", "Request body is required.")
    try:
        return msgspec.json.decode(raw, type=tp)
    except (msgspec.ValidationError, msgspec.DecodeError) as exc:
        raise ApiHttpError(422, "validation_error", str(exc)) from exc


async def decode_json_object(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        raise ApiHttpError(422, "validation_error", "JSON object body is required.")
    try:
        obj = msgspec.json.decode(raw)
    except msgspec.DecodeError as exc:
        raise ApiHttpError(422, "validation_error", str(exc)) from exc
    if not isinstance(obj, dict):
        raise ApiHttpError(422, "validation_error", "Request body must be a JSON object.")
    return obj


def get_project_or_404(store: StoreDB, pid: str) -> DbRow:
    row = store.fetchone("SELECT * FROM project WHERE id = ?", (pid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Project {pid!r} not found.")
    return row


def get_session_or_404(store: StoreDB, sid: str) -> DbRow:
    row = store.fetchone("SELECT * FROM session WHERE id = ?", (sid,))
    if row is None:
        raise ApiHttpError(404, "not_found", f"Session {sid!r} not found.")
    return row


def ensure_session_writable(sess: DbRow) -> None:
    if sess["deleted_at"] is not None:
        raise conflict_error(
            "session_deleted",
            "Cannot modify a trashed session; restore it first.",
        )
    if int(sess["readonly"]) == 1:
        raise conflict_error("read_only_chat", "Read-only chat: fork it to continue.")


def validate_rel_path(rel_path: str) -> str:
    if (
        not rel_path
        or not rel_path.strip()
        or rel_path.startswith("/")
        or "\\" in rel_path
        or "\x00" in rel_path
        or ":" in rel_path
    ):
        raise ApiHttpError(400, "invalid_path", f"Invalid relative path: {rel_path!r}")
    parts = rel_path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ApiHttpError(400, "invalid_path", f"Invalid relative path: {rel_path!r}")
    return "/".join(parts)


def resolve_workspace_path(root_path: str, rel_path: str) -> Path:
    safe_rel = validate_rel_path(rel_path)
    root = ensure_filesystem_root(root_path)
    target = (root / safe_rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ApiHttpError(400, "invalid_path", "Path escapes project root.") from exc
    return target


def parse_int_param(
    raw: str | None, default: int, *, lo: int, hi: int, name: str
) -> int:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ApiHttpError(422, "validation_error", f"Invalid integer for '{name}'.") from exc
    return max(lo, min(hi, val))


def item_to_dict(item: Item) -> dict[str, Any]:
    return msgspec.to_builtins(item)


def map_db_error(exc: DbError) -> ApiHttpError:
    msg = str(exc)
    if "read-only chat" in msg:
        return conflict_error("read_only_chat", msg)
    if "turn_one_active" in msg or "UNIQUE constraint failed: turn.session_id" in msg:
        return conflict_error("turn_active", "Another turn is already active in this session.")
    if "auto_run_one_open" in msg or "UNIQUE constraint failed: auto_run.session_id" in msg:
        return conflict_error("turn_active", "An open Auto Mode run already exists in this session.")
    if "UNIQUE constraint failed" in msg:
        return ApiHttpError(409, "conflict", msg)
    if "CHECK constraint failed" in msg or "FOREIGN KEY constraint failed" in msg:
        return ApiHttpError(422, "validation_error", msg)
    return ApiHttpError(400, "db_error", msg)


def map_control_error(exc: Exception) -> ApiHttpError:
    if isinstance(exc, ApiHttpError):
        return exc
    if isinstance(exc, TurnActiveConflictError):
        return conflict_error(
            "turn_active",
            "A turn is already active in this session.",
            detail={"active_turn_id": exc.active_turn_id},
        )
    if isinstance(exc, ApprovalStateError):
        return conflict_error("approval_already_decided", str(exc))
    if isinstance(exc, UnknownModelPriceError):
        return ApiHttpError(409, "unknown_model_price", str(exc))
    if isinstance(exc, RestrictedProjectError):
        return ApiHttpError(403, "restricted_project", str(exc))
    if isinstance(exc, CredentialStoreError):
        return map_credential_store_error(exc)
    if isinstance(exc, DbError):
        return map_db_error(exc)
    if isinstance(exc, LookupError):
        return ApiHttpError(404, "not_found", str(exc))
    if isinstance(exc, (ValueError, OverflowError)):
        return ApiHttpError(422, "validation_error", str(exc))
    return ApiHttpError(500, "internal_error", str(exc))
