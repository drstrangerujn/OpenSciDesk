"""Standalone OpenSciDesk v1.0 SQLite 3.45+ store (single-writer, pure stdlib).

Implements O16 §1.2:
- WAL + synchronous=FULL by default, refusing network/WSL Windows mounts unless
  rollback-journal fallback (journal_mode="DELETE" / rollback_journal=True /
  journal_mode="auto") is selected.
- Single-writer RLock thread safety with atomic BEGIN IMMEDIATE transactions.
- Content-addressed blob store: inline <= 64 KB (65536 B; satisfies schema.sql's
  `inline IS NOT NULL OR size > 16384` CHECK), disk file `blobs/ab/cd/<sha256>`
  above threshold with fsync+rename and SHA-256 verification on read.
- FTS5 trigram (`detail=none`) search helper for >= 3-char queries, falling back
  to parameterized ESCAPE LIKE for 1–2-char queries (including 2-char Chinese).
- Application-enforced invariants: ledger_no allocation, fork-at-seq (turn_id
  NULL), redaction across text/data/blobs/linked runs + FTS5 optimize + WAL
  truncate, project-wide approval grant session_id=NULL, and orphan blob GC.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import pathlib
import sqlite3
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from typing import Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

DDL = pathlib.Path(__file__).with_name("schema.sql")

DEFAULT_DB_FILENAME = "openscidesk.db"
APPLICATION_ID = 0x4F534431  # 'OSD1'
SCHEMA_VERSION = 1
MIN_SQLITE_VERSION = (3, 45, 0)
SCHEMA_MIN_INLINE_BYTES = 16384
INLINE_BLOB_LIMIT = 65536  # 64 KB default; >= schema.sql's 16384 floor

# Public DB-API type aliases so upper layers avoid importing sqlite3 directly.
DbConnection = sqlite3.Connection
DbRow = sqlite3.Row
DbError = sqlite3.Error

NETWORK_FS_TYPES: frozenset[str] = frozenset(
    {
        "9p",
        "afpfs",
        "ceph",
        "cifs",
        "drvfs",
        "fuse.rclone",
        "fuse.sshfs",
        "glusterfs",
        "lustre",
        "ncpfs",
        "nfs",
        "nfs4",
        "smb",
        "smb2",
        "smb3",
        "smbfs",
    }
)

JournalMode = Literal["WAL", "DELETE", "auto"]


class StoreError(Exception):
    """Base error raised by the OpenSciDesk v1.0 store."""


class UnsupportedFilesystemError(StoreError, ValueError):
    """Raised when WAL mode is requested on an unsafe network or WSL mount."""


class BlobIntegrityError(StoreError, ValueError):
    """Raised when a blob's bytes fail size or SHA-256 verification."""


class SchemaVersionError(StoreError, RuntimeError):
    """Raised when an existing database has an unexpected application_id or version."""


class InstanceLockedError(StoreError, RuntimeError):
    """Raised when another live OpenSciDesk instance holds the data_dir lock."""


class ApprovalStateError(StoreError, ValueError):
    """Raised when attempting an illegal transition on a non-pending approval."""


def now_ms() -> int:
    return int(time.time() * 1000)


def _chmod_private(path: pathlib.Path, mode: int) -> None:
    if os.name != "posix":
        return
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _mkdir_private(directory: pathlib.Path) -> None:
    existed = directory.exists()
    directory.mkdir(parents=True, exist_ok=True)
    if not existed:
        _chmod_private(directory, 0o700)


class DataDirLock:
    """Advisory POSIX flock on ``data_dir/.lock`` preventing dual-instance corruption."""

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        filename: str = ".lock",
    ) -> None:
        self.data_dir = pathlib.Path(os.fspath(data_dir))
        self.lock_path = self.data_dir / filename
        self._fd: int | None = None

    @property
    def locked(self) -> bool:
        return self._fd is not None

    def acquire(self) -> DataDirLock:
        if self._fd is not None:
            return self
        _mkdir_private(self.data_dir)
        fd = os.open(str(self.lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if isinstance(exc, BlockingIOError) or exc.errno in (
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EWOULDBLOCK,
                ):
                    holder = ""
                    with contextlib.suppress(OSError):
                        os.lseek(fd, 0, os.SEEK_SET)
                        holder = os.read(fd, 256).decode("utf-8", "replace").strip()
                    os.close(fd)
                    detail = f" ({holder})" if holder else ""
                    raise InstanceLockedError(
                        f"data directory is already locked by another instance: "
                        f"{self.data_dir}{detail}"
                    ) from exc
                os.close(fd)
                raise
        try:
            payload = f"pid={os.getpid()} ts={now_ms()}\n".encode("ascii")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            with contextlib.suppress(OSError):
                os.fsync(fd)
        except BaseException:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        self._fd = fd
        return self

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)

    def __enter__(self) -> DataDirLock:
        return self.acquire()

    def __exit__(self, *exc: Any) -> None:
        self.release()


_AFTER_COMMIT_LOCK = threading.Lock()
_AFTER_COMMIT_HOOKS: dict[int, list[Callable[[], Any]]] = {}
_AFTER_COMMIT_FINALIZERS: dict[int, weakref.finalize] = {}


def _cleanup_after_commit_key(conn_id: int) -> None:
    with _AFTER_COMMIT_LOCK:
        _AFTER_COMMIT_HOOKS.pop(conn_id, None)
        _AFTER_COMMIT_FINALIZERS.pop(conn_id, None)


def _clear_after_commit(conn: sqlite3.Connection) -> None:
    with _AFTER_COMMIT_LOCK:
        _AFTER_COMMIT_HOOKS.pop(id(conn), None)


def _pop_after_commit(conn: sqlite3.Connection) -> list[Callable[[], Any]]:
    with _AFTER_COMMIT_LOCK:
        return _AFTER_COMMIT_HOOKS.pop(id(conn), [])


def _register_conn_finalizer(conn: sqlite3.Connection) -> None:
    cid = id(conn)
    if cid in _AFTER_COMMIT_FINALIZERS:
        return
    with contextlib.suppress(TypeError):
        _AFTER_COMMIT_FINALIZERS[cid] = weakref.finalize(
            conn, _cleanup_after_commit_key, cid
        )


def after_commit(
    db: sqlite3.Connection | StoreDB,
    fn: Callable[[], Any],
) -> None:
    """Schedule ``fn()`` to run immediately after the outermost ``tx()`` commits.

    If ``db`` is not currently inside a transaction, ``fn()`` is invoked immediately.
    If the enclosing transaction or savepoint rolls back, ``fn`` is discarded.
    """
    conn = db.conn if isinstance(db, StoreDB) else db
    if not conn.in_transaction:
        fn()
        return
    with _AFTER_COMMIT_LOCK:
        _register_conn_finalizer(conn)
        _AFTER_COMMIT_HOOKS.setdefault(id(conn), []).append(fn)


def _fsync_dir(directory: pathlib.Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _detect_mount_fstype(
    path: pathlib.Path, proc_mounts: pathlib.Path | None = None
) -> str | None:
    mounts_file = proc_mounts or pathlib.Path("/proc/mounts")
    if not mounts_file.exists():
        return None
    try:
        resolved = path.resolve(strict=False).as_posix()
        raw = mounts_file.read_text("utf-8", errors="replace")
    except OSError:
        return None
    best_len = -1
    best_fstype: str | None = None
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mount_point = parts[1].replace("\\040", " ")
        fstype = parts[2].lower()
        if resolved == mount_point or (
            mount_point == "/"
            or resolved.startswith(mount_point.rstrip("/") + "/")
        ):
            if len(mount_point) > best_len:
                best_len = len(mount_point)
                best_fstype = fstype
    return best_fstype


def is_network_or_wsl_windows_path(
    path: str | os.PathLike[str],
    *,
    proc_mounts: pathlib.Path | None = None,
) -> tuple[bool, str | None]:
    """Return (is_unsafe_for_wal, reason) for network or WSL Windows mounts."""
    raw = os.fspath(path)
    if raw == ":memory:" or raw.startswith("file::memory:"):
        return False, None
    p = pathlib.Path(raw)
    norm = p.as_posix().lower()
    if norm == "/mnt/c" or norm.startswith("/mnt/c/"):
        return True, "WSL Windows mount (/mnt/c)"
    if norm.startswith("//") or norm.startswith("\\\\"):
        return True, "UNC network share"
    fstype = _detect_mount_fstype(p, proc_mounts=proc_mounts)
    if fstype and fstype in NETWORK_FS_TYPES:
        return True, f"network/remote filesystem ({fstype})"
    return False, None


def _require_sqlite_version() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        raise RuntimeError(
            f"OpenSciDesk v1.0 requires SQLite >= {'.'.join(map(str, MIN_SQLITE_VERSION))}, "
            f"found {sqlite3.sqlite_version}"
        )


_ADDITIVE_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "artifact_project_live",
        "CREATE INDEX IF NOT EXISTS artifact_project_live "
        "ON artifact(project_id) WHERE deleted_at IS NULL",
    ),
    (
        "artifact_version_blob_created",
        "CREATE INDEX IF NOT EXISTS artifact_version_blob_created "
        "ON artifact_version(sha256, created_at DESC)",
    ),
    (
        "review_session_created",
        "CREATE INDEX IF NOT EXISTS review_session_created "
        "ON review(session_id, created_at DESC)",
    ),
    (
        "share_export_project_created",
        "CREATE INDEX IF NOT EXISTS share_export_project_created "
        "ON share_export(project_id, created_at DESC)",
    ),
)


def _apply_schema(db: sqlite3.Connection) -> None:
    ddl_sql = DDL.read_text("utf-8")
    db.executescript(f"BEGIN IMMEDIATE;\n{ddl_sql}\nCOMMIT;")


def _ensure_additive_indexes(db: sqlite3.Connection) -> None:
    """Create non-breaking additive indexes on existing v1 databases idempotently."""
    existing = {
        str(row[0])
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }
    missing = [sql for name, sql in _ADDITIVE_INDEXES if name not in existing]
    if not missing:
        return
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            for sql in missing:
                db.execute(sql)
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    db.execute("ROLLBACK")
            raise
    except sqlite3.OperationalError as exc:
        if "readonly" not in str(exc).lower():
            raise


def connect(
    path: str | os.PathLike[str],
    *,
    journal_mode: JournalMode = "WAL",
    rollback_journal: bool = False,
    check_same_thread: bool = False,
    proc_mounts: pathlib.Path | None = None,
) -> sqlite3.Connection:
    """Open and initialize the single-writer SQLite connection (O16 §1.2)."""
    _require_sqlite_version()
    raw = os.fspath(path)
    is_memory = raw == ":memory:" or raw.startswith("file::memory:")

    requested_mode = "DELETE" if rollback_journal else journal_mode
    if requested_mode not in ("WAL", "DELETE", "auto"):
        raise ValueError(f"unsupported journal_mode: {journal_mode!r}")

    if is_memory:
        effective_mode = "MEMORY"
        db_path_obj: pathlib.Path | None = None
        db_existed = True
    else:
        unsafe, reason = is_network_or_wsl_windows_path(
            raw, proc_mounts=proc_mounts
        )
        if unsafe:
            if requested_mode == "WAL":
                raise UnsupportedFilesystemError(
                    f"WAL mode is refused on {reason} ({raw}); "
                    "pass rollback_journal=True or journal_mode='DELETE' (or 'auto')"
                )
            effective_mode = "DELETE"
        else:
            effective_mode = "WAL" if requested_mode in ("WAL", "auto") else "DELETE"
        db_path_obj = pathlib.Path(raw)
        db_existed = db_path_obj.exists()
        _mkdir_private(db_path_obj.parent)

    db = sqlite3.connect(
        raw,
        isolation_level=None,
        check_same_thread=check_same_thread,
    )
    if db_path_obj is not None and not db_existed and db_path_obj.exists():
        _chmod_private(db_path_obj, 0o600)
    db.row_factory = sqlite3.Row
    try:
        pragmas = [
            f"journal_mode={effective_mode}",
            "synchronous=FULL",
            "foreign_keys=ON",
            "secure_delete=ON",
            "busy_timeout=5000",
        ]
        for pragma in pragmas:
            db.execute(f"PRAGMA {pragma}")

        uv = db.execute("PRAGMA user_version").fetchone()[0]
        if uv == 0:
            _apply_schema(db)
        else:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if app_id != APPLICATION_ID or uv != SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"unexpected database header: application_id=0x{app_id:08x} "
                    f"(expected 0x{APPLICATION_ID:08x}), user_version={uv} "
                    f"(expected {SCHEMA_VERSION})"
                )
            _ensure_additive_indexes(db)
    except BaseException:
        db.close()
        raise
    return db


@contextlib.contextmanager
def tx(db: sqlite3.Connection | StoreDB) -> Iterator[sqlite3.Connection]:
    """Atomic BEGIN IMMEDIATE transaction (nested-safe via SAVEPOINT).

    Both ``COMMIT`` and ``RELEASE SAVEPOINT`` execute inside the ``try:`` block
    so a ``SQLITE_BUSY`` commit failure rolls back cleanly and never leaves
    ``conn.in_transaction`` stuck ``True``.
    """
    if isinstance(db, StoreDB):
        with db.tx() as conn:
            yield conn
        return
    if db.in_transaction:
        sp = f"sp_{threading.get_ident()}_{time.monotonic_ns()}"
        with _AFTER_COMMIT_LOCK:
            hook_mark = len(_AFTER_COMMIT_HOOKS.get(id(db), ()))
        db.execute(f'SAVEPOINT "{sp}"')
        try:
            yield db
            db.execute(f'RELEASE SAVEPOINT "{sp}"')
        except BaseException:
            with _AFTER_COMMIT_LOCK:
                hooks = _AFTER_COMMIT_HOOKS.get(id(db))
                if hooks is not None:
                    del hooks[hook_mark:]
            if db.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    db.execute(f'ROLLBACK TO SAVEPOINT "{sp}"')
                with contextlib.suppress(sqlite3.Error):
                    db.execute(f'RELEASE SAVEPOINT "{sp}"')
            raise
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.execute("COMMIT")
    except BaseException:
        _clear_after_commit(db)
        if db.in_transaction:
            with contextlib.suppress(sqlite3.Error):
                db.execute("ROLLBACK")
        raise
    callbacks = _pop_after_commit(db)
    for fn in callbacks:
        fn()


def grams(q: str) -> str:
    """Build an FTS5 trigram MATCH expression for queries with len(q) >= 3."""
    cleaned = q.replace("\x00", "")
    if len(cleaned) < 3:
        raise ValueError("grams() requires a query of at least 3 characters")
    return " AND ".join(
        '"' + cleaned[i : i + 3].replace('"', '""') + '"'
        for i in range(len(cleaned) - 2)
    )


def _escape_like(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def find(
    db: sqlite3.Connection | StoreDB,
    q: str,
    *,
    project_id: str | None = None,
    session_id: str | None = None,
    limit: int = 100,
) -> list[sqlite3.Row]:
    """Search non-trashed item.text via FTS5 trigram (>=3 chars) or LIKE (<3 chars).

    With `detail=none` FTS5 narrows candidate rows and Python verifies the exact
    case-folded substring. Queries shorter than 3 characters (including 2-char
    Chinese words) use parameterized `LIKE ... ESCAPE '\\'`. NUL bytes are
    stripped before querying, and full Unicode casefolding (e.g. German ``ß`` /
    ``STRASSE``) falls back safely when simple 1-to-1 lowercasing differs.
    """
    needle = q.replace("\x00", "").strip()
    if not needle or limit <= 0:
        return []

    conn = db.conn if isinstance(db, StoreDB) else db
    lock: contextlib.AbstractContextManager[Any] = (
        db._lock if isinstance(db, StoreDB) else contextlib.nullcontext()
    )
    needle_cf = needle.casefold()
    needle_lo = needle.lower()

    filters: list[str] = ["s.deleted_at IS NULL"]
    params: list[Any] = []
    if project_id is not None:
        filters.append("s.project_id = ?")
        params.append(project_id)
    if session_id is not None:
        filters.append("i.session_id = ?")
        params.append(session_id)
    where_extra = " AND ".join(filters)

    fts_sql = (
        "SELECT i.* FROM search "
        "JOIN item i ON i.id = search.rowid "
        "JOIN session s ON s.id = i.session_id "
        f"WHERE search MATCH ? AND {where_extra} "
        "ORDER BY i.id DESC"
    )
    like_sql = (
        "SELECT i.* FROM item i "
        "JOIN session s ON s.id = i.session_id "
        f"WHERE i.text IS NOT NULL AND i.text LIKE ? ESCAPE '\\' "
        f"AND {where_extra} "
        "ORDER BY i.id DESC"
    )

    def _run_candidate_query(term: str) -> list[sqlite3.Row]:
        if len(term) >= 3:
            return conn.execute(fts_sql, [grams(term), *params]).fetchall()
        pattern = f"%{_escape_like(term)}%"
        return conn.execute(like_sql, [pattern, *params]).fetchall()

    with lock:
        seen_ids: set[int] = set()
        candidates: list[sqlite3.Row] = []

        def _collect(rows: list[sqlite3.Row]) -> None:
            for row in rows:
                rid = int(row["id"])
                if rid in seen_ids:
                    continue
                text = row["text"]
                if text is not None and needle_cf in text.casefold():
                    seen_ids.add(rid)
                    candidates.append(row)

        _collect(_run_candidate_query(needle))

        # Full Unicode casefold fallback:
        # 1) Query has chars whose casefold expands (e.g. 'Straße' -> 'strasse')
        if needle_cf != needle_lo:
            _collect(_run_candidate_query(needle_cf))

        # 2) Query contains 'ss', which matches stored 'ß' / 'ẞ' under casefold().
        # FTS5 trigram folds ß <-> ẞ but not to ss; parenthesized OR preserves where_extra filters.
        if "ss" in needle_cf:
            sharp_sql = (
                "SELECT i.* FROM item i "
                "JOIN session s ON s.id = i.session_id "
                "WHERE i.text IS NOT NULL AND (i.text LIKE ? ESCAPE '\\' OR i.text LIKE ? ESCAPE '\\') "
                f"AND {where_extra} "
                "ORDER BY i.id DESC"
            )
            _collect(conn.execute(sharp_sql, ["%ß%", "%ẞ%", *params]).fetchall())

        candidates.sort(key=lambda r: int(r["id"]), reverse=True)
        return candidates[:limit]


def _secret_variants(
    secret_text: str, replacement: str
) -> tuple[list[tuple[str, str]], list[tuple[bytes, bytes]]]:
    """Return raw + JSON-escaped (needle, repl) pairs sorted longest-first."""
    raw_pairs: dict[str, str] = {secret_text: replacement}
    for ensure_ascii in (True, False):
        esc_secret = json.dumps(secret_text, ensure_ascii=ensure_ascii)[1:-1]
        esc_repl = json.dumps(replacement, ensure_ascii=ensure_ascii)[1:-1]
        if esc_secret and esc_secret not in raw_pairs:
            raw_pairs[esc_secret] = esc_repl
    str_pairs = sorted(raw_pairs.items(), key=lambda kv: len(kv[0]), reverse=True)
    byte_pairs = [
        (s.encode("utf-8"), r.encode("utf-8")) for s, r in str_pairs
    ]
    return str_pairs, byte_pairs


def redact_text(
    text: str,
    secret_text: str,
    replacement: str = "[REDACTED]",
) -> str:
    """Replace raw and JSON-escaped occurrences of ``secret_text`` in ``text``."""
    if not secret_text:
        raise ValueError("secret_text must be non-empty")
    str_pairs, _ = _secret_variants(secret_text, replacement)
    out = text
    for needle, repl in str_pairs:
        if needle in out:
            out = out.replace(needle, repl)
    return out


def _redact_text_with_flag(
    text: str, str_pairs: list[tuple[str, str]]
) -> tuple[str, bool]:
    out = text
    changed = False
    for needle, repl in str_pairs:
        if needle in out:
            out = out.replace(needle, repl)
            changed = True
    return out, changed


def _redact_bytes_with_flag(
    raw: bytes, byte_pairs: list[tuple[bytes, bytes]]
) -> tuple[bytes, bool]:
    out = raw
    changed = False
    for needle, repl in byte_pairs:
        if needle in out:
            out = out.replace(needle, repl)
            changed = True
    return out, changed


def _redact_json_value(
    value: Any,
    secret: str,
    replacement: str,
    str_pairs: list[tuple[str, str]] | None = None,
) -> tuple[Any, bool]:
    pairs = str_pairs if str_pairs is not None else _secret_variants(secret, replacement)[0]
    if isinstance(value, str):
        return _redact_text_with_flag(value, pairs)
    if isinstance(value, list):
        changed = False
        out_list = []
        for elem in value:
            new_elem, c = _redact_json_value(elem, secret, replacement, pairs)
            out_list.append(new_elem)
            changed = changed or c
        return out_list, changed
    if isinstance(value, dict):
        changed = False
        out_dict = {}
        for k, v in value.items():
            new_k, kc = (
                _redact_text_with_flag(k, pairs) if isinstance(k, str) else (k, False)
            )
            new_v, vc = _redact_json_value(v, secret, replacement, pairs)
            out_dict[new_k] = new_v
            changed = changed or kc or vc
        return out_dict, changed
    return value, False


def put_blob_conn(
    conn: sqlite3.Connection,
    blob_dir: str | os.PathLike[str] | None,
    data: bytes,
    *,
    inline_limit: int = INLINE_BLOB_LIMIT,
    created_at: int | None = None,
) -> str:
    """Store bytes inline (<= inline_limit) or as an fsync'd file on disk.

    Canonical shared implementation for both ``StoreDB.put_blob`` and
    ``control/ledger.py`` (single 64 KB default limit). On duplicate SHA-256
    inserts, refreshes ``created_at`` so re-inserted blobs are never reaped by
    orphan GC, and preserves/upgrades inline storage.
    """
    if inline_limit < SCHEMA_MIN_INLINE_BYTES:
        raise ValueError(
            f"inline_limit ({inline_limit}) must be >= {SCHEMA_MIN_INLINE_BYTES} "
            "to satisfy schema.sql's blob CHECK constraint"
        )
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("blob data must be bytes-like")
    raw = bytes(data)
    digest = hashlib.sha256(raw).hexdigest()
    size = len(raw)
    ts = now_ms() if created_at is None else created_at

    inline_val: bytes | None = raw if size <= inline_limit else None
    if inline_val is None:
        if blob_dir is None:
            raise ValueError(
                f"blob_dir is required for blobs larger than {inline_limit} bytes"
            )
        target = pathlib.Path(os.fspath(blob_dir)) / digest[:2] / digest[2:4] / digest
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{digest}.", suffix=".tmp", dir=str(target.parent)
            )
            tmp_path = pathlib.Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(raw)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, target)
                _fsync_dir(target.parent)
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise

    with tx(conn) as db:
        db.execute(
            "INSERT INTO blob(sha256, size, inline, created_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(sha256) DO UPDATE SET "
            "created_at = excluded.created_at, "
            "inline = COALESCE(blob.inline, excluded.inline)",
            (digest, size, inline_val, ts),
        )
    return digest


class StoreDB:
    """Thread-safe single-writer wrapper around the v1.0 18-table SQLite store."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        blobs_dir: str | os.PathLike[str] | None = None,
        inline_limit: int = INLINE_BLOB_LIMIT,
        journal_mode: JournalMode = "WAL",
        rollback_journal: bool = False,
        proc_mounts: pathlib.Path | None = None,
    ) -> None:
        if inline_limit < SCHEMA_MIN_INLINE_BYTES:
            raise ValueError(
                f"inline_limit ({inline_limit}) must be >= {SCHEMA_MIN_INLINE_BYTES} "
                "to satisfy schema.sql's blob CHECK constraint"
            )
        self.path = pathlib.Path(os.fspath(path))
        self.blobs_dir = (
            pathlib.Path(os.fspath(blobs_dir))
            if blobs_dir is not None
            else self.path.parent / "blobs"
        )
        self.inline_limit = inline_limit
        self._lock = threading.RLock()
        self.conn = connect(
            path,
            journal_mode=journal_mode,
            rollback_journal=rollback_journal,
            check_same_thread=False,
            proc_mounts=proc_mounts,
        )
        self.journal_mode: str = self.conn.execute("PRAGMA journal_mode").fetchone()[0].upper()

    def close(self) -> None:
        with self._lock:
            _clear_after_commit(self.conn)
            self.conn.close()

    def __enter__(self) -> StoreDB:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @contextlib.contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            with tx(self.conn) as conn:
                yield conn

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, params)

    def fetchone(self, sql: str, params: Any = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: Any = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    # ------------------------------------------------------------------ Blobs
    def blob_path(self, sha256: str) -> pathlib.Path:
        return self.blobs_dir / sha256[:2] / sha256[2:4] / sha256

    def put_blob(self, data: bytes, *, created_at: int | None = None) -> str:
        """Store bytes inline (<= inline_limit) or as an fsync'd file on disk."""
        with self._lock:
            return put_blob_conn(
                self.conn,
                self.blobs_dir,
                data,
                inline_limit=self.inline_limit,
                created_at=created_at,
            )

    def get_blob_from_row(
        self, sha256: str, row: DbRow, *, verify: bool = True
    ) -> bytes:
        """Read and optionally verify blob bytes from a pre-fetched (size, inline) row."""
        expected_size = int(row["size"])
        inline = row["inline"]
        if inline is not None:
            data = bytes(inline)
        else:
            path = self.blob_path(sha256)
            if not path.is_file():
                raise FileNotFoundError(f"blob file missing on disk: {path}")
            data = path.read_bytes()

        if verify:
            if len(data) != expected_size:
                raise BlobIntegrityError(
                    f"blob {sha256} size mismatch: expected {expected_size}, got {len(data)}"
                )
            actual = hashlib.sha256(data).hexdigest()
            if actual != sha256:
                raise BlobIntegrityError(
                    f"blob {sha256} sha256 mismatch: actual {actual}"
                )
        return data

    def get_blob(self, sha256: str, *, verify: bool = True) -> bytes:
        """Read blob bytes (inline or disk) and verify size + SHA-256."""
        row = self.fetchone(
            "SELECT size, inline FROM blob WHERE sha256 = ?", (sha256,)
        )
        if row is None:
            raise KeyError(f"blob not found: {sha256}")
        return self.get_blob_from_row(sha256, row, verify=verify)

    def cleanup_orphan_blobs(self, older_than_ms: int) -> int:
        """Delete unreferenced blobs older than `older_than_ms` (DB + disk)."""
        orphan_where = (
            "created_at < ? AND sha256 NOT IN ("
            "SELECT code_sha256 FROM run "
            "UNION SELECT env_sha256 FROM run WHERE env_sha256 IS NOT NULL "
            "UNION SELECT output_sha256 FROM run WHERE output_sha256 IS NOT NULL "
            "UNION SELECT sha256 FROM artifact_version "
            "UNION SELECT blob_sha256 FROM item WHERE blob_sha256 IS NOT NULL)"
        )
        with self._lock:
            disk_to_unlink: list[str] = []
            with self.tx() as db:
                deleted_rows = db.execute(
                    f"DELETE FROM blob WHERE {orphan_where} RETURNING sha256, inline",
                    (older_than_ms,),
                ).fetchall()
                deleted_count = len(deleted_rows)
                for row in deleted_rows:
                    if row["inline"] is None:
                        disk_to_unlink.append(row["sha256"])
            for digest in disk_to_unlink:
                with contextlib.suppress(OSError):
                    self.blob_path(digest).unlink(missing_ok=True)
        return deleted_count

    # ------------------------------------------------------- Core primitives
    def append_item(
        self,
        session_id: str,
        *,
        actor: str,
        kind: str,
        data: dict[str, Any] | str,
        text: str | None = None,
        turn_id: str | None = None,
        run_id: str | None = None,
        blob_sha256: str | None = None,
        ts: int | None = None,
    ) -> sqlite3.Row:
        """Append one gapless item inside BEGIN IMMEDIATE (seq = last_seq + 1)."""
        if isinstance(data, dict):
            payload_obj = dict(data)
            payload_obj.setdefault("kind", kind)
            data_json = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":"))
        else:
            data_json = data
        item_ts = now_ms() if ts is None else ts

        with self.tx() as db:
            sess = db.execute(
                "SELECT last_seq FROM session WHERE id = ?", (session_id,)
            ).fetchone()
            if sess is None:
                raise KeyError(f"session not found: {session_id}")
            seq = int(sess["last_seq"]) + 1
            cur = db.execute(
                "INSERT INTO item "
                "(session_id, seq, turn_id, ts, actor, kind, text, data, run_id, blob_sha256) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    seq,
                    turn_id,
                    item_ts,
                    actor,
                    kind,
                    text,
                    data_json,
                    run_id,
                    blob_sha256,
                ),
            )
            return db.execute(
                "SELECT * FROM item WHERE id = ?", (cur.lastrowid,)
            ).fetchone()

    def create_run(
        self,
        run_id: str,
        *,
        project_id: str,
        title: str,
        lang: str,
        code: bytes | str,
        session_id: str | None = None,
        turn_id: str | None = None,
        target: str = "local",
        remote_ref: str | None = None,
        kernel_id: str | None = None,
        kernel_epoch: int = 0,
        inputs: list[dict[str, Any]] | None = None,
        status: str = "queued",
        created_at: int | None = None,
    ) -> sqlite3.Row:
        """Allocate ledger_no = max(ledger_no) + 1 inside the same BEGIN IMMEDIATE."""
        code_bytes = code.encode("utf-8") if isinstance(code, str) else bytes(code)
        ts = now_ms() if created_at is None else created_at
        # Write >inline_limit blobs to disk before BEGIN IMMEDIATE so file fsync never holds the write lock.
        external_code_sha = (
            self.put_blob(code_bytes, created_at=ts)
            if len(code_bytes) > self.inline_limit
            else None
        )
        inputs_json = json.dumps(inputs or [], ensure_ascii=False, separators=(",", ":"))

        with self.tx() as db:
            code_sha = (
                external_code_sha
                if external_code_sha is not None
                else put_blob_conn(
                    db,
                    self.blobs_dir,
                    code_bytes,
                    inline_limit=self.inline_limit,
                    created_at=ts,
                )
            )
            next_no = db.execute(
                "SELECT COALESCE(MAX(ledger_no), 0) + 1 FROM run WHERE project_id = ?",
                (project_id,),
            ).fetchone()[0]
            db.execute(
                "INSERT INTO run "
                "(id, project_id, ledger_no, session_id, turn_id, title, lang, target, "
                " remote_ref, kernel_id, kernel_epoch, code_sha256, inputs, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    project_id,
                    int(next_no),
                    session_id,
                    turn_id,
                    title,
                    lang,
                    target,
                    remote_ref,
                    kernel_id,
                    kernel_epoch,
                    code_sha,
                    inputs_json,
                    status,
                    ts,
                ),
            )
            return db.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()

    def fork_session(
        self,
        source_session_id: str,
        *,
        new_session_id: str,
        through_seq: int,
        title: str | None = None,
        created_at: int | None = None,
    ) -> sqlite3.Row:
        """Fork a session at seq <= through_seq with turn_id NULL (O16 §1.2)."""
        ts = now_ms() if created_at is None else created_at
        with self.tx() as db:
            src = db.execute(
                "SELECT project_id, title, last_seq FROM session WHERE id = ?",
                (source_session_id,),
            ).fetchone()
            if src is None:
                raise KeyError(f"session not found: {source_session_id}")
            if through_seq < 0 or through_seq > int(src["last_seq"]):
                raise ValueError(
                    f"through_seq ({through_seq}) out of range 0..{src['last_seq']}"
                )
            new_title = src["title"] if title is None else title
            db.execute(
                "INSERT INTO session "
                "(id, project_id, parent_id, fork_seq, kind, origin, readonly, title, "
                " last_seq, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'chat', 'v1', 0, ?, 0, ?, ?)",
                (
                    new_session_id,
                    src["project_id"],
                    source_session_id,
                    through_seq,
                    new_title,
                    ts,
                    ts,
                ),
            )
            db.execute(
                "INSERT INTO item "
                "(session_id, seq, ts, actor, kind, text, data, run_id, blob_sha256, redacted_at) "
                "SELECT ?, seq, ts, actor, kind, text, data, run_id, blob_sha256, redacted_at "
                "FROM item WHERE session_id = ? AND seq <= ? ORDER BY seq",
                (new_session_id, source_session_id, through_seq),
            )
            return db.execute(
                "SELECT * FROM session WHERE id = ?", (new_session_id,)
            ).fetchone()

    def decide_approval(
        self,
        approval_id: str,
        *,
        status: Literal["approved", "denied", "expired"],
        scope: Literal["once", "session", "project"] = "once",
        answer: str | None = None,
        decided_at: int | None = None,
    ) -> sqlite3.Row:
        """Record an approval decision; clears session_id atomically for project scope.

        Only transitions rows currently in ``status = 'pending'`` so a denied or
        expired approval can never be flipped to approved.
        """
        ts = now_ms() if decided_at is None else decided_at
        with self.tx() as db:
            cur = db.execute(
                "UPDATE approval SET status = ?, scope = ?, answer = ?, decided_at = ?, "
                "session_id = CASE WHEN ? = 'project' THEN NULL ELSE session_id END "
                "WHERE id = ? AND status = 'pending'",
                (status, scope, answer, ts, scope, approval_id),
            )
            if cur.rowcount == 0:
                existing = db.execute(
                    "SELECT status FROM approval WHERE id = ?", (approval_id,)
                ).fetchone()
                if existing is None:
                    raise KeyError(f"approval not found: {approval_id}")
                raise ApprovalStateError(
                    f"approval {approval_id} is already {existing['status']!r} "
                    f"and cannot transition to {status!r}"
                )
            return db.execute(
                "SELECT * FROM approval WHERE id = ?", (approval_id,)
            ).fetchone()

    def trash_session(self, session_id: str, *, deleted_at: int | None = None) -> None:
        ts = now_ms() if deleted_at is None else deleted_at
        with self.tx() as db:
            db.execute(
                "UPDATE session SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                (ts, session_id),
            )

    def purge_session(self, session_id: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM session WHERE id = ?", (session_id,))

    def redact_session(
        self,
        session_id: str,
        *,
        secret_text: str,
        replacement: str = "[REDACTED]",
        seqs: list[int] | None = None,
        redacted_at: int | None = None,
        include_forks: bool = True,
        include_memory: bool = False,
    ) -> dict[str, Any]:
        """Redact ``secret_text`` (raw and JSON-escaped) across session and forks.

        Walks forked/child descendant sessions (``parent_id`` recursion),
        redacts matching text in ``item``, ``blob`` (inline and disk), linked
        ``run`` code/output, ``session.title``, ``reported_value.raw``,
        ``approval``, ``review``/``finding``, and optionally project ``memory``
        (otherwise reports ``memory`` in ``uncovered_surfaces``). Optimizes
        FTS5 and truncates WAL afterwards.
        """
        if not secret_text:
            raise ValueError("secret_text must be non-empty")
        if seqs is not None and not seqs:
            return {
                "items_redacted": 0,
                "runs_redacted": 0,
                "blobs_deleted": 0,
                "redacted_items": 0,
                "redacted_blobs": 0,
                "redacted_sessions": [],
                "redacted_titles": 0,
                "redacted_reported_values": 0,
                "redacted_approvals": 0,
                "redacted_findings": 0,
                "redacted_memories": 0,
                "uncovered_surfaces": [] if include_memory else ["memory"],
            }

        str_pairs, byte_pairs = _secret_variants(secret_text, replacement)
        base_ts = now_ms() if redacted_at is None else redacted_at

        items_redacted = 0
        runs_redacted = 0
        blobs_redacted = 0
        titles_redacted = 0
        rv_redacted = 0
        approvals_redacted = 0
        findings_redacted = 0
        memories_redacted = 0
        redacted_sessions: set[str] = set()
        uncovered_surfaces: list[str] = []
        if not include_memory:
            uncovered_surfaces.append("memory")
        old_blob_candidates: set[str] = set()
        disk_blobs_deleted: list[str] = []
        blobs_deleted = 0

        def _redact_blob(sha: str | None) -> tuple[str | None, bool]:
            nonlocal blobs_redacted
            if sha is None:
                return None, False
            raw = self.get_blob(sha, verify=True)
            new_raw, changed = _redact_bytes_with_flag(raw, byte_pairs)
            if not changed:
                return sha, False
            new_sha = self.put_blob(new_raw, created_at=base_ts)
            old_blob_candidates.add(sha)
            blobs_redacted += 1
            return new_sha, True

        with self._lock:
            with self.tx() as db:
                if include_forks:
                    fork_rows = db.execute(
                        "WITH RECURSIVE forks AS ("
                        "  SELECT id FROM session WHERE id = ? "
                        "  UNION ALL "
                        "  SELECT s.id FROM session s JOIN forks f ON s.parent_id = f.id"
                        ") SELECT id FROM forks",
                        (session_id,),
                    ).fetchall()
                    target_sessions = [str(r["id"]) for r in fork_rows]
                else:
                    exists = db.execute(
                        "SELECT id FROM session WHERE id = ?", (session_id,)
                    ).fetchone()
                    target_sessions = [str(exists["id"])] if exists is not None else []

                if not target_sessions:
                    return {
                        "items_redacted": 0,
                        "runs_redacted": 0,
                        "blobs_deleted": 0,
                        "redacted_items": 0,
                        "redacted_blobs": 0,
                        "redacted_sessions": [],
                        "redacted_titles": 0,
                        "redacted_reported_values": 0,
                        "redacted_approvals": 0,
                        "redacted_findings": 0,
                        "redacted_memories": 0,
                        "uncovered_surfaces": uncovered_surfaces,
                    }

                sess_ph = ",".join("?" for _ in target_sessions)

                # 1. session.title across target_sessions
                for srow in db.execute(
                    f"SELECT id, project_id, title FROM session WHERE id IN ({sess_ph})",
                    target_sessions,
                ).fetchall():
                    new_title, t_changed = _redact_text_with_flag(
                        str(srow["title"] or ""), str_pairs
                    )
                    if t_changed:
                        db.execute(
                            "UPDATE session SET title = ?, updated_at = max(updated_at, ?) "
                            "WHERE id = ?",
                            (new_title, base_ts, srow["id"]),
                        )
                        titles_redacted += 1
                        redacted_sessions.add(str(srow["id"]))

                # 2. items across target_sessions (apply seq filter to root session if provided)
                item_rows: list[sqlite3.Row] = []
                if seqs is not None:
                    seq_ph = ",".join("?" for _ in seqs)
                    item_rows.extend(
                        db.execute(
                            f"SELECT * FROM item WHERE session_id = ? AND seq IN ({seq_ph}) "
                            "ORDER BY seq",
                            [session_id, *seqs],
                        ).fetchall()
                    )
                    descendants = [s for s in target_sessions if s != session_id]
                    if descendants:
                        desc_ph = ",".join("?" for _ in descendants)
                        item_rows.extend(
                            db.execute(
                                f"SELECT * FROM item WHERE session_id IN ({desc_ph}) "
                                "ORDER BY session_id, seq",
                                descendants,
                            ).fetchall()
                        )
                else:
                    item_rows.extend(
                        db.execute(
                            f"SELECT * FROM item WHERE session_id IN ({sess_ph}) "
                            "ORDER BY session_id, seq",
                            target_sessions,
                        ).fetchall()
                    )

                linked_run_ids: set[str] = set()
                for row in item_rows:
                    changed = False
                    new_text = row["text"]
                    if new_text is not None:
                        new_text, txt_changed = _redact_text_with_flag(
                            new_text, str_pairs
                        )
                        changed = changed or txt_changed

                    parsed_data = json.loads(row["data"])
                    new_data_obj, data_changed = _redact_json_value(
                        parsed_data, secret_text, replacement, str_pairs
                    )
                    new_data = (
                        json.dumps(
                            new_data_obj, ensure_ascii=False, separators=(",", ":")
                        )
                        if data_changed
                        else row["data"]
                    )
                    changed = changed or data_changed

                    new_blob_sha, blob_changed = _redact_blob(row["blob_sha256"])
                    changed = changed or blob_changed

                    if row["run_id"] is not None:
                        linked_run_ids.add(str(row["run_id"]))

                    if changed:
                        old_red = row["redacted_at"] or 0
                        next_red = max(base_ts, old_red + 1)
                        db.execute(
                            "UPDATE item SET text = ?, data = ?, blob_sha256 = ?, redacted_at = ? "
                            "WHERE id = ?",
                            (new_text, new_data, new_blob_sha, next_red, row["id"]),
                        )
                        items_redacted += 1
                        redacted_sessions.add(str(row["session_id"]))

                # Also include all runs belonging directly to any session in target_sessions
                for rrow in db.execute(
                    f"SELECT id FROM run WHERE session_id IN ({sess_ph})",
                    target_sessions,
                ).fetchall():
                    linked_run_ids.add(str(rrow["id"]))

                # 3. runs (code_sha256, output_sha256) and reported_value (raw)
                for run_id in sorted(linked_run_ids):
                    rrow = db.execute(
                        "SELECT id, session_id, status, code_sha256, output_sha256, redacted_at "
                        "FROM run WHERE id = ?",
                        (run_id,),
                    ).fetchone()
                    if rrow is None:
                        continue
                    new_code_sha, c_changed = _redact_blob(rrow["code_sha256"])
                    new_out_sha, o_changed = _redact_blob(rrow["output_sha256"])
                    run_marked_redacted = rrow["redacted_at"] is not None
                    if c_changed or o_changed:
                        old_red = rrow["redacted_at"] or 0
                        next_red = max(base_ts, old_red + 1)
                        db.execute(
                            "UPDATE run SET code_sha256 = ?, output_sha256 = ?, redacted_at = ? "
                            "WHERE id = ?",
                            (new_code_sha, new_out_sha, next_red, run_id),
                        )
                        runs_redacted += 1
                        run_marked_redacted = True
                        if rrow["session_id"] is not None:
                            redacted_sessions.add(str(rrow["session_id"]))

                    # reported_value.raw for this run
                    rv_rows = db.execute(
                        "SELECT id, raw FROM reported_value WHERE run_id = ?",
                        (run_id,),
                    ).fetchall()
                    for rv in rv_rows:
                        new_raw, rv_changed = _redact_text_with_flag(
                            str(rv["raw"]), str_pairs
                        )
                        if not rv_changed:
                            continue
                        if not run_marked_redacted and rrow["status"] not in (
                            "queued",
                            "running",
                        ):
                            old_red = rrow["redacted_at"] or 0
                            next_red = max(base_ts, old_red + 1)
                            db.execute(
                                "UPDATE run SET redacted_at = ? WHERE id = ?",
                                (next_red, run_id),
                            )
                            run_marked_redacted = True
                        try:
                            with tx(db):
                                db.execute(
                                    "UPDATE reported_value SET raw = ?, value = NULL "
                                    "WHERE id = ?",
                                    (new_raw, rv["id"]),
                                )
                            rv_redacted += 1
                            if rrow["session_id"] is not None:
                                redacted_sessions.add(str(rrow["session_id"]))
                        except sqlite3.IntegrityError:
                            if "reported_value" not in uncovered_surfaces:
                                uncovered_surfaces.append("reported_value")

                # 4. approvals (summary, action JSON, answer)
                ap_rows = db.execute(
                    f"SELECT id, session_id, summary, action, answer FROM approval "
                    f"WHERE session_id IN ({sess_ph}) "
                    f"OR turn_id IN (SELECT id FROM turn WHERE session_id IN ({sess_ph}))",
                    [*target_sessions, *target_sessions],
                ).fetchall()
                for ap in ap_rows:
                    new_summary, s_ch = _redact_text_with_flag(
                        str(ap["summary"]), str_pairs
                    )
                    act_obj = json.loads(ap["action"])
                    new_act_obj, a_ch = _redact_json_value(
                        act_obj, secret_text, replacement, str_pairs
                    )
                    new_action = (
                        json.dumps(
                            new_act_obj, ensure_ascii=False, separators=(",", ":")
                        )
                        if a_ch
                        else ap["action"]
                    )
                    new_answer = ap["answer"]
                    ans_ch = False
                    if new_answer is not None:
                        new_answer, ans_ch = _redact_text_with_flag(
                            str(new_answer), str_pairs
                        )
                    if s_ch or a_ch or ans_ch:
                        db.execute(
                            "UPDATE approval SET summary = ?, action = ?, answer = ? "
                            "WHERE id = ?",
                            (new_summary, new_action, new_answer, ap["id"]),
                        )
                        approvals_redacted += 1
                        if ap["session_id"] is not None:
                            redacted_sessions.add(str(ap["session_id"]))

                # 5. review & finding (quote, problem, fix, evidence, gates, dropped)
                rev_rows = db.execute(
                    f"SELECT id, session_id, gates, dropped FROM review "
                    f"WHERE session_id IN ({sess_ph})",
                    target_sessions,
                ).fetchall()
                for rev in rev_rows:
                    g_obj = json.loads(rev["gates"])
                    new_g, g_ch = _redact_json_value(
                        g_obj, secret_text, replacement, str_pairs
                    )
                    d_obj = json.loads(rev["dropped"])
                    new_d, d_ch = _redact_json_value(
                        d_obj, secret_text, replacement, str_pairs
                    )
                    if g_ch or d_ch:
                        db.execute(
                            "UPDATE review SET gates = ?, dropped = ? WHERE id = ?",
                            (
                                json.dumps(
                                    new_g, ensure_ascii=False, separators=(",", ":")
                                ),
                                json.dumps(
                                    new_d, ensure_ascii=False, separators=(",", ":")
                                ),
                                rev["id"],
                            ),
                        )
                        redacted_sessions.add(str(rev["session_id"]))

                    f_rows = db.execute(
                        "SELECT id, quote, evidence, problem, fix FROM finding "
                        "WHERE review_id = ?",
                        (rev["id"],),
                    ).fetchall()
                    for frow in f_rows:
                        new_q, q_ch = _redact_text_with_flag(
                            str(frow["quote"]), str_pairs
                        )
                        if q_ch and not new_q:
                            new_q = "[REDACTED]"
                        new_p, p_ch = _redact_text_with_flag(
                            str(frow["problem"]), str_pairs
                        )
                        new_fx, fx_ch = _redact_text_with_flag(
                            str(frow["fix"]), str_pairs
                        )
                        ev_obj = json.loads(frow["evidence"])
                        new_ev, ev_ch = _redact_json_value(
                            ev_obj, secret_text, replacement, str_pairs
                        )
                        if q_ch or p_ch or fx_ch or ev_ch:
                            db.execute(
                                "UPDATE finding SET quote = ?, evidence = ?, "
                                "problem = ?, fix = ? WHERE id = ?",
                                (
                                    new_q,
                                    json.dumps(
                                        new_ev,
                                        ensure_ascii=False,
                                        separators=(",", ":"),
                                    ),
                                    new_p,
                                    new_fx,
                                    frow["id"],
                                ),
                            )
                            findings_redacted += 1
                            redacted_sessions.add(str(rev["session_id"]))

                # 6. project memory (only when requested)
                if include_memory:
                    proj_rows = db.execute(
                        f"SELECT DISTINCT project_id FROM session WHERE id IN ({sess_ph})",
                        target_sessions,
                    ).fetchall()
                    proj_ids = [str(r["project_id"]) for r in proj_rows]
                    if proj_ids:
                        p_ph = ",".join("?" for _ in proj_ids)
                        m_rows = db.execute(
                            f"SELECT id, text FROM memory WHERE project_id IN ({p_ph})",
                            proj_ids,
                        ).fetchall()
                        for mrow in m_rows:
                            new_m, m_ch = _redact_text_with_flag(
                                str(mrow["text"]), str_pairs
                            )
                            if m_ch:
                                if not new_m:
                                    new_m = "[REDACTED]"
                                if len(new_m) > 4000:
                                    new_m = new_m[:4000]
                                db.execute(
                                    "UPDATE memory SET text = ?, updated_at = max(updated_at, ?) "
                                    "WHERE id = ?",
                                    (new_m, base_ts, mrow["id"]),
                                )
                                memories_redacted += 1

                # 7. Delete unreferenced old blobs inside tx()
                for old_sha in sorted(old_blob_candidates):
                    still_ref = db.execute(
                        "SELECT 1 FROM ("
                        "SELECT code_sha256 AS s FROM run WHERE code_sha256 = ? "
                        "UNION SELECT env_sha256 FROM run WHERE env_sha256 = ? "
                        "UNION SELECT output_sha256 FROM run WHERE output_sha256 = ? "
                        "UNION SELECT sha256 FROM artifact_version WHERE sha256 = ? "
                        "UNION SELECT blob_sha256 FROM item WHERE blob_sha256 = ?) LIMIT 1",
                        (old_sha, old_sha, old_sha, old_sha, old_sha),
                    ).fetchone()
                    if still_ref is None:
                        brow = db.execute(
                            "SELECT inline FROM blob WHERE sha256 = ?", (old_sha,)
                        ).fetchone()
                        if brow is not None:
                            cur = db.execute(
                                "DELETE FROM blob WHERE sha256 = ?", (old_sha,)
                            )
                            if cur.rowcount == 1:
                                blobs_deleted += 1
                                if brow["inline"] is None:
                                    disk_blobs_deleted.append(old_sha)

                db.execute("INSERT INTO search(search) VALUES('optimize')")

            # Unlink old disk blobs & truncate WAL while still holding self._lock
            for digest in disk_blobs_deleted:
                with contextlib.suppress(OSError):
                    self.blob_path(digest).unlink(missing_ok=True)

            if self.journal_mode == "WAL":
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        return {
            "items_redacted": items_redacted,
            "runs_redacted": runs_redacted,
            "blobs_deleted": blobs_deleted,
            "redacted_items": items_redacted,
            "redacted_blobs": blobs_redacted,
            "redacted_sessions": sorted(redacted_sessions),
            "redacted_titles": titles_redacted,
            "redacted_reported_values": rv_redacted,
            "redacted_approvals": approvals_redacted,
            "redacted_findings": findings_redacted,
            "redacted_memories": memories_redacted,
            "uncovered_surfaces": uncovered_surfaces,
        }

    def redact_items(
        self,
        session_id: str,
        *,
        seqs: list[int],
        secret_text: str,
        replacement: str = "[REDACTED]",
        redacted_at: int | None = None,
        include_forks: bool = True,
        include_memory: bool = False,
    ) -> dict[str, Any]:
        """Redact ``secret_text`` from item text/data/blobs, forks, and linked surfaces."""
        return self.redact_session(
            session_id,
            secret_text=secret_text,
            replacement=replacement,
            seqs=seqs,
            redacted_at=redacted_at,
            include_forks=include_forks,
            include_memory=include_memory,
        )

    def search(
        self,
        q: str,
        *,
        project_id: str | None = None,
        session_id: str | None = None,
        limit: int = 100,
    ) -> list[sqlite3.Row]:
        return find(
            self, q, project_id=project_id, session_id=session_id, limit=limit
        )

    def search_sessions_and_artifacts(
        self,
        q: str,
        *,
        item_rows: Sequence[sqlite3.Row] = (),
        project_id: str | None = None,
        session_id: str | None = None,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return matching non-deleted chat sessions and artifacts for palette search."""
        needle = q.replace("\x00", "").strip()
        cap = min(max(0, limit), 20)
        if not needle or cap == 0:
            return [], []

        needle_cf = needle.casefold()
        pattern = f"%{_escape_like(needle)}%"

        with self._lock:
            item_sids = list(
                dict.fromkeys(
                    str(r["session_id"])
                    for r in item_rows
                    if r["session_id"] is not None
                )
            )
            sess_clauses: list[str] = ["deleted_at IS NULL", "kind = 'chat'"]
            sess_params: list[Any] = []
            if project_id is not None:
                sess_clauses.append("project_id = ?")
                sess_params.append(project_id)
            if session_id is not None:
                sess_clauses.append("id = ?")
                sess_params.append(session_id)
            sess_match = ["title LIKE ? ESCAPE '\\'"]
            sess_match_params: list[Any] = [pattern]
            if item_sids:
                placeholders = ", ".join("?" for _ in item_sids)
                sess_match.append(f"id IN ({placeholders})")
                sess_match_params.extend(item_sids)
            sess_sql = (
                "SELECT id, title, project_id, updated_at FROM session "
                f"WHERE {' AND '.join(sess_clauses)} AND ({' OR '.join(sess_match)}) "
                "ORDER BY updated_at DESC"
            )
            item_sid_set = set(item_sids)
            sessions_out: list[dict[str, Any]] = []
            for row in self.conn.execute(
                sess_sql, [*sess_params, *sess_match_params]
            ).fetchall():
                sid_val = str(row["id"])
                title = str(row["title"] or "")
                if sid_val in item_sid_set or needle_cf in title.casefold():
                    sessions_out.append(
                        {
                            "id": sid_val,
                            "name": title,
                            "project_id": str(row["project_id"]),
                            "updated_at": int(row["updated_at"]),
                        }
                    )
                    if len(sessions_out) >= cap:
                        break

            art_clauses: list[str] = [
                "a.deleted_at IS NULL",
                "(a.path LIKE ? ESCAPE '\\' OR a.title LIKE ? ESCAPE '\\')",
            ]
            art_params: list[Any] = [pattern, pattern]
            if project_id is not None:
                art_clauses.append("a.project_id = ?")
                art_params.append(project_id)
            if session_id is not None:
                art_clauses.append("r.session_id = ?")
                art_params.append(session_id)
            art_sql = (
                "SELECT a.id, a.path, a.title, a.project_id, "
                "av.id AS latest_version_id, av.mime AS content_type, "
                "r.session_id AS root_frame_id, av.created_at AS latest_created_at "
                "FROM artifact a "
                "JOIN artifact_version av ON av.artifact_id = a.id "
                "AND av.version_no = ("
                "  SELECT MAX(av2.version_no) FROM artifact_version av2 "
                "  WHERE av2.artifact_id = a.id"
                ") "
                "LEFT JOIN run r ON r.id = av.run_id "
                f"WHERE {' AND '.join(art_clauses)} "
                "ORDER BY av.created_at DESC"
            )
            artifacts_out: list[dict[str, Any]] = []
            for row in self.conn.execute(art_sql, art_params).fetchall():
                path_str = str(row["path"] or "")
                title_str = str(row["title"] or "")
                if (
                    needle_cf in path_str.casefold()
                    or needle_cf in title_str.casefold()
                ):
                    aid = str(row["id"])
                    artifacts_out.append(
                        {
                            "id": aid,
                            "artifact_id": aid,
                            "filename": path_str,
                            "title": title_str,
                            "content_type": str(row["content_type"] or ""),
                            "project_id": str(row["project_id"]),
                            "root_frame_id": (
                                str(row["root_frame_id"])
                                if row["root_frame_id"] is not None
                                else None
                            ),
                            "latest_version_id": str(row["latest_version_id"]),
                        }
                    )
                    if len(artifacts_out) >= cap:
                        break

        return sessions_out, artifacts_out
