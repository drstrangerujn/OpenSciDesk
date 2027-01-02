"""openscidesk/control/ledger.py - append-only transcript writer & canonical hashing.

Operates directly against ``openscidesk/store/schema.sql`` via ``DbConnection``
with zero ``openai4s`` imports and zero direct ``sqlite3`` import.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import msgspec

import openscidesk.store as _store_mod
from openscidesk.store import (
    INLINE_BLOB_LIMIT,
    DbConnection,
    DbRow,
    tx as _store_tx,
)

from openscidesk.control.events import (
    PAYLOAD,
    Compaction,
    Item,
    Payload,
)

_VOLATILE_ENV_KEYS = frozenset(
    {
        "host",
        "hostname",
        "user",
        "username",
        "time",
        "timestamp",
        "created_at",
        "path",
        "cwd",
        "pid",
        "executable",
        "python_executable",
        "home",
    }
)
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")
_HOME_PATH_RE = re.compile(r"(?:/home/[^/\s]+|/Users/[^/\s]+)")

ItemHook = Callable[[Item], None]
_HOOK_LOCK = threading.RLock()
_ITEM_HOOKS: dict[int, list[ItemHook]] = {}
_PENDING_AFTER_COMMIT: dict[int, list[Callable[[], None]]] = {}


def _conn_key(db: Any) -> int:
    conn = getattr(db, "conn", db)
    return id(conn)


def register_item_hook(db: Any, fn: ItemHook) -> None:
    """Register a post-commit hook invoked with every durable ``Item`` appended to ``db``."""
    key = _conn_key(db)
    with _HOOK_LOCK:
        hooks = _ITEM_HOOKS.setdefault(key, [])
        if fn not in hooks:
            hooks.append(fn)


def unregister_item_hook(db: Any, fn: ItemHook) -> None:
    """Remove a previously registered post-commit item hook."""
    key = _conn_key(db)
    with _HOOK_LOCK:
        hooks = _ITEM_HOOKS.get(key)
        if hooks is None:
            return
        with contextlib.suppress(ValueError):
            hooks.remove(fn)
        if not hooks:
            _ITEM_HOOKS.pop(key, None)


def _fire_item_hooks(db_key: int, item: Item) -> None:
    with _HOOK_LOCK:
        hooks = list(_ITEM_HOOKS.get(db_key, ()))
    for fn in hooks:
        fn(item)


def sanitize_utf8(s: str) -> str:
    """Replace lone UTF-16 surrogates (\\ud800-\\udfff) with U+FFFD for safe UTF-8 encoding."""
    if not s or s.isascii():
        return s
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return _SURROGATE_RE.sub("\ufffd", s)


_sanitize_utf8 = sanitize_utf8


def now_ms() -> int:
    """Return current UTC epoch time in milliseconds."""
    return int(time.time() * 1000)


@contextlib.contextmanager
def tx(db: DbConnection) -> Iterator[None]:
    """Delegate to ``openscidesk.store.tx`` with safe commit-failure rollback & post-commit hooks."""
    conn = getattr(db, "conn", db)
    key = id(conn)
    was_in_tx = bool(getattr(conn, "in_transaction", False))
    if not was_in_tx:
        with _HOOK_LOCK:
            _PENDING_AFTER_COMMIT.setdefault(key, [])
    try:
        with _store_tx(db):
            yield
    except BaseException:
        if not was_in_tx:
            with _HOOK_LOCK:
                _PENDING_AFTER_COMMIT.pop(key, None)
            if getattr(conn, "in_transaction", False):
                with contextlib.suppress(Exception):
                    conn.execute("ROLLBACK")
        raise
    if not was_in_tx:
        with _HOOK_LOCK:
            pending = _PENDING_AFTER_COMMIT.pop(key, [])
        for cb in pending:
            cb()


def canonical_json(obj: Any) -> bytes:
    """Encode ``obj`` as deterministic UTF-8 canonical JSON bytes."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 of ``data``."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return lowercase hex SHA-256 of UTF-8 encoded ``text``."""
    return sha256_bytes(text.encode("utf-8"))


def code_sha256(code: str) -> str:
    """Hash of the exact cell text (O16 §4.2)."""
    return sha256_text(code)


def _scrub_home_path(value: Any) -> Any:
    """Scrub user home directory paths from canonical env-lock values."""
    if isinstance(value, str):
        home = os.path.expanduser("~")
        out = value
        if home and home not in ("/", "~") and home in out:
            out = out.replace(home, "~")
        out = _HOME_PATH_RE.sub("~", out)
        return out
    if isinstance(value, Mapping):
        return {str(k): _scrub_home_path(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_home_path(v) for v in value]
    return value


def _normalize_package_entry(entry: Any) -> list[str]:
    """Accept either ``[name, version]`` pair or ``{'name': ..., 'version': ...}`` dict."""
    if isinstance(entry, Mapping):
        return [str(entry.get("name", "")), str(entry.get("version", ""))]
    return [str(entry[0]), str(entry[1])]


def canonical_env_lock(env_lock: Mapping[str, Any]) -> bytes:
    """Build canonical env-lock JSON excluding volatile host/user/time/path/executable fields."""
    cleaned: dict[str, Any] = {}
    for k, v in env_lock.items():
        if k in _VOLATILE_ENV_KEYS:
            continue
        if k == "packages" and isinstance(v, (list, tuple)):
            cleaned[k] = sorted(
                (_normalize_package_entry(pair) for pair in v),
                key=lambda item: (item[0], item[1]),
            )
        elif k == "vars" and isinstance(v, Mapping):
            cleaned[k] = {
                str(ek): _scrub_home_path(str(ev)) for ek, ev in sorted(v.items())
            }
        else:
            cleaned[k] = _scrub_home_path(v)
    return canonical_json(cleaned)


def env_sha256(env_lock: Mapping[str, Any]) -> tuple[str, bytes]:
    """Return ``(sha256, canonical_bytes)`` for an environment lock mapping."""
    raw = canonical_env_lock(env_lock)
    return sha256_bytes(raw), raw


def compute_result_digest(
    status: str,
    output_sha256: str | None,
    reported: Sequence[tuple[str, str]] = (),
    files: Sequence[tuple[str, str]] = (),
) -> str:
    """Compute canonical ``result_digest`` matching O16 §4.2."""
    payload = {
        "status": status,
        "output": output_sha256,
        "reported": sorted([name, raw] for name, raw in reported),
        "files": sorted([path, sha] for path, sha in files),
    }
    return sha256_bytes(canonical_json(payload))


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_blob_file(blob_dir: Path, sha: str, data: bytes) -> Path:
    dest = blob_dir / sha[:2] / sha[2:4] / sha
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{sha[:8]}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
        _fsync_file(dest.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return dest


def _prepare_blob_row(
    data: bytes,
    *,
    blob_dir: Path | None = None,
) -> tuple[str, int, bytes | None]:
    """Hash ``data`` and write >INLINE_BLOB_LIMIT files to disk outside tx()."""
    sha = sha256_bytes(data)
    size = len(data)
    inline: bytes | None = data if size <= INLINE_BLOB_LIMIT else None
    if inline is None:
        if blob_dir is None:
            raise ValueError(
                f"blob_dir is required for blobs larger than {INLINE_BLOB_LIMIT} bytes"
            )
        _write_blob_file(blob_dir, sha, data)
    return sha, size, inline


def put_blob(
    db: DbConnection,
    data: bytes,
    *,
    blob_dir: Path | None = None,
    ts: int | None = None,
) -> str:
    """Store ``data`` content-addressed in ``blob`` (inline <= 64 KB, else disk)."""
    sha, size, inline = _prepare_blob_row(data, blob_dir=blob_dir)
    with tx(db):
        db.execute(
            "INSERT OR IGNORE INTO blob (sha256, size, inline, created_at) VALUES (?, ?, ?, ?)",
            (sha, size, inline, now_ms() if ts is None else ts),
        )
    return sha


def read_blob(
    db: DbConnection,
    sha: str,
    *,
    blob_dir: Path | None = None,
) -> bytes:
    """Load blob bytes by SHA-256 from inline storage or ``blob_dir``."""
    row = db.execute("SELECT size, inline FROM blob WHERE sha256 = ?", (sha,)).fetchone()
    if row is None:
        raise KeyError(f"blob not found: {sha}")
    inline = row["inline"] if isinstance(row, DbRow) else row[1]
    if inline is not None:
        return bytes(inline)
    if blob_dir is None:
        raise ValueError("blob_dir is required to read non-inline blobs")
    return (blob_dir / sha[:2] / sha[2:4] / sha).read_bytes()


def _payload_kind(payload: Payload) -> str:
    kind = getattr(payload, "kind", None)
    if kind is None:
        cfg = getattr(type(payload), "__struct_config__", None)
        kind = getattr(cfg, "tag", None)
    if not isinstance(kind, str) or not kind:
        raise TypeError(f"payload {type(payload).__name__} has no struct tag")
    return kind


def append_item(
    db: DbConnection,
    session_id: str,
    actor: Literal["user", "assistant", "system", "reviewer"],
    payload: Payload,
    *,
    turn_id: str | None = None,
    text: str | None = None,
    run_id: str | None = None,
    blob_sha256: str | None = None,
    ts: int | None = None,
) -> Item:
    """Append a durable event item with gapless ``seq = session.last_seq + 1``."""
    clean_text = None if text is None else sanitize_utf8(text)
    kind = _payload_kind(payload)
    try:
        encoded_str = msgspec.json.encode(payload).decode("utf-8")
    except UnicodeEncodeError:
        raw_obj = msgspec.to_builtins(payload)
        encoded_str = json.dumps(
            _sanitize_json_obj(raw_obj),
            ensure_ascii=False,
            separators=(",", ":"),
        )
    stamp = now_ms() if ts is None else ts
    key = _conn_key(db)
    store_after_commit = getattr(_store_mod, "after_commit", None)
    item: Item | None = None
    with tx(db):
        row = db.execute(
            "SELECT last_seq FROM session WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"session not found: {session_id}")
        last_seq = row["last_seq"] if isinstance(row, DbRow) else row[0]
        seq = int(last_seq) + 1
        cur = db.execute(
            """INSERT INTO item
               (session_id, seq, turn_id, ts, actor, kind, text, data, run_id, blob_sha256)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                seq,
                turn_id,
                stamp,
                actor,
                kind,
                clean_text,
                encoded_str,
                run_id,
                blob_sha256,
            ),
        )
        item_id = int(cur.lastrowid)  # type: ignore[arg-type]
        item = Item(
            id=item_id,
            session_id=session_id,
            seq=seq,
            ts=stamp,
            actor=actor,
            data=payload,
            turn_id=turn_id,
            text=clean_text,
            run_id=run_id,
            blob_sha256=blob_sha256,
        )
        if store_after_commit is not None:
            store_after_commit(db, lambda _k=key, _it=item: _fire_item_hooks(_k, _it))
        else:
            with _HOOK_LOCK:
                pending = _PENDING_AFTER_COMMIT.get(key)
                if pending is not None:
                    pending.append(lambda _k=key, _it=item: _fire_item_hooks(_k, _it))
    assert item is not None
    return item


def _sanitize_json_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_utf8(obj)
    if isinstance(obj, Mapping):
        return {sanitize_utf8(str(k)): _sanitize_json_obj(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_obj(v) for v in obj]
    return obj


def _row_to_item(row: DbRow | tuple[Any, ...]) -> Item:
    if isinstance(row, DbRow):
        return Item(
            id=int(row["id"]),
            session_id=row["session_id"],
            seq=int(row["seq"]),
            ts=int(row["ts"]),
            actor=row["actor"],
            data=PAYLOAD.decode(row["data"]),
            turn_id=row["turn_id"],
            text=row["text"],
            run_id=row["run_id"],
            blob_sha256=row["blob_sha256"],
        )
    return Item(
        id=int(row[0]),
        session_id=row[1],
        seq=int(row[2]),
        ts=int(row[4]),
        actor=row[5],
        data=PAYLOAD.decode(row[8]),
        turn_id=row[3],
        text=row[7],
        run_id=row[9],
        blob_sha256=row[10],
    )


def read_items(
    db: DbConnection,
    session_id: str,
    *,
    after: int = 0,
    limit: int = 200,
) -> list[Item]:
    """Read durable transcript items with ``seq > after`` in ascending order."""
    capped = max(1, min(limit, 500))
    rows = db.execute(
        """SELECT id, session_id, seq, turn_id, ts, actor, kind, text, data, run_id, blob_sha256
           FROM item WHERE session_id = ? AND seq > ?
           ORDER BY seq ASC LIMIT ?""",
        (session_id, after, capped),
    ).fetchall()
    return [_row_to_item(r) for r in rows]


def record_run_start(
    db: DbConnection,
    *,
    run_id: str,
    project_id: str,
    session_id: str | None,
    turn_id: str | None,
    title: str,
    lang: Literal["python", "r", "bash"],
    code: str,
    target: str = "local",
    kernel_id: str | None = None,
    kernel_epoch: int = 0,
    env_lock: Mapping[str, Any] | None = None,
    inputs: Sequence[Mapping[str, Any]] = (),
    remote_ref: str | None = None,
    status: Literal["queued", "running"] = "running",
    blob_dir: Path | None = None,
    ts: int | None = None,
) -> int:
    """Create a ``run`` ledger entry with monotonic ``ledger_no`` inside ``tx(db)``."""
    stamp = now_ms() if ts is None else ts
    # Write >INLINE_BLOB_LIMIT files before entering tx() so fsync never holds BEGIN IMMEDIATE.
    code_row = _prepare_blob_row(code.encode("utf-8"), blob_dir=blob_dir)
    env_row: tuple[str, int, bytes | None] | None = None
    if env_lock is not None:
        _, lock_bytes = env_sha256(env_lock)
        env_row = _prepare_blob_row(lock_bytes, blob_dir=blob_dir)
    with tx(db):
        c_sha = code_row[0]
        db.execute(
            "INSERT OR IGNORE INTO blob (sha256, size, inline, created_at) VALUES (?, ?, ?, ?)",
            (code_row[0], code_row[1], code_row[2], stamp),
        )
        e_sha: str | None = None
        if env_row is not None:
            e_sha = env_row[0]
            db.execute(
                "INSERT OR IGNORE INTO blob (sha256, size, inline, created_at) VALUES (?, ?, ?, ?)",
                (env_row[0], env_row[1], env_row[2], stamp),
            )
        max_row = db.execute(
            "SELECT COALESCE(MAX(ledger_no), 0) FROM run WHERE project_id = ?",
            (project_id,),
        ).fetchone()
        ledger_no = int(max_row[0]) + 1
        db.execute(
            """INSERT INTO run
               (id, project_id, ledger_no, session_id, turn_id, title, lang, target,
                remote_ref, kernel_id, kernel_epoch, code_sha256, env_sha256, inputs,
                status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                project_id,
                ledger_no,
                session_id,
                turn_id,
                title,
                lang,
                target,
                remote_ref,
                kernel_id,
                kernel_epoch,
                c_sha,
                e_sha,
                canonical_json(list(inputs)).decode("utf-8"),
                status,
                stamp,
            ),
        )
    return ledger_no


def record_reported_value(
    db: DbConnection,
    *,
    run_id: str,
    name: str,
    value: Any,
    unit: str | None = None,
    n: int | None = None,
    ci: tuple[float, float] | None = None,
    ci_level: float | None = None,
    p: float | None = None,
    method: str | None = None,
) -> int:
    """Insert/replace an ``osd.report()`` value while the run is still open."""
    raw = repr(value)
    finite: float | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fval = float(value)
        if math.isfinite(fval):
            finite = fval
    ci_low = float(ci[0]) if ci is not None else None
    ci_high = float(ci[1]) if ci is not None else None
    with tx(db):
        row = db.execute(
            """INSERT INTO reported_value
               (run_id, name, raw, value, unit, n, ci_low, ci_high, ci_level, p, method)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(run_id, name) DO UPDATE SET
                 raw = excluded.raw,
                 value = excluded.value,
                 unit = excluded.unit,
                 n = excluded.n,
                 ci_low = excluded.ci_low,
                 ci_high = excluded.ci_high,
                 ci_level = excluded.ci_level,
                 p = excluded.p,
                 method = excluded.method
               RETURNING id""",
            (run_id, name, raw, finite, unit, n, ci_low, ci_high, ci_level, p, method),
        ).fetchone()
        assert row is not None
        row_id = int(row[0])
    return row_id


def finish_run(
    db: DbConnection,
    *,
    run_id: str,
    status: Literal["ok", "error", "interrupted", "lost"],
    output_bytes: bytes = b"",
    env_lock: Mapping[str, Any] | None = None,
    error_name: str | None = None,
    error_sig: str | None = None,
    files: Sequence[tuple[str, str]] = (),
    cost_uusd: int = 0,
    blob_dir: Path | None = None,
    ts: int | None = None,
) -> str:
    """Finalize an open ``run`` with canonical ``output_sha256`` and ``result_digest``."""
    stamp = now_ms() if ts is None else ts
    # Pre-check run existence before writing >INLINE_BLOB_LIMIT files so LookupError leaves no orphan file.
    if db.execute("SELECT 1 FROM run WHERE id = ?", (run_id,)).fetchone() is None:
        raise LookupError(f"run not found: {run_id}")
    env_row: tuple[str, int, bytes | None] | None = None
    if env_lock is not None:
        _, lock_bytes = env_sha256(env_lock)
        env_row = _prepare_blob_row(lock_bytes, blob_dir=blob_dir)
    out_row = _prepare_blob_row(output_bytes, blob_dir=blob_dir)
    with tx(db):
        run_row = db.execute(
            "SELECT env_sha256 FROM run WHERE id = ?",
            (run_id,),
        ).fetchone()
        if run_row is None:
            raise LookupError(f"run not found: {run_id}")
        e_sha = run_row[0]
        if env_row is not None:
            e_sha = env_row[0]
            db.execute(
                "INSERT OR IGNORE INTO blob (sha256, size, inline, created_at) VALUES (?, ?, ?, ?)",
                (env_row[0], env_row[1], env_row[2], stamp),
            )
        o_sha = out_row[0]
        db.execute(
            "INSERT OR IGNORE INTO blob (sha256, size, inline, created_at) VALUES (?, ?, ?, ?)",
            (out_row[0], out_row[1], out_row[2], stamp),
        )
        rep_rows = db.execute(
            "SELECT name, raw FROM reported_value WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        reported = [(str(r[0]), str(r[1])) for r in rep_rows]
        digest = compute_result_digest(status, o_sha, reported, files)
        db.execute(
            """UPDATE run
               SET env_sha256 = ?, status = ?, error_name = ?, error_sig = ?,
                   output_sha256 = ?, result_digest = ?, cost_uusd = ?, ended_at = ?
               WHERE id = ?""",
            (
                e_sha,
                status,
                error_name,
                error_sig,
                o_sha,
                digest,
                cost_uusd,
                stamp,
                run_id,
            ),
        )
    return digest


def build_compaction_item(
    db: DbConnection,
    session_id: str,
    *,
    through_seq: int,
    summary: str,
    keep_run_ids: Sequence[str] = (),
    ts: int | None = None,
) -> Item:
    """Append a non-destructive compaction summary item (O16 §4.3)."""
    return append_item(
        db,
        session_id,
        "system",
        Compaction(through_seq=through_seq, keep_run_ids=list(keep_run_ids)),
        text=summary,
        ts=ts,
    )


def delete_session(
    db: DbConnection,
    session_id: str,
    *,
    purge: bool = False,
    purge_ledger: bool = False,
    ts: int | None = None,
) -> None:
    """Trash or purge a session while preserving runs by default (O16 §4.3).

    When ``purge=True``, any subagent child sessions (``parent_id = session_id``
    and ``kind = 'subagent'``) are also purged so they are not orphaned or left
    searchable after their parent chat is deleted.
    """
    stamp = now_ms() if ts is None else ts
    with tx(db):
        child_rows = db.execute(
            "SELECT id FROM session WHERE parent_id = ? AND kind = 'subagent'",
            (session_id,),
        ).fetchall()
        child_ids = [str(r[0]) for r in child_rows]

        db.execute(
            "UPDATE session SET deleted_at = COALESCE(deleted_at, ?) WHERE id = ?",
            (stamp, session_id),
        )
        for cid in child_ids:
            db.execute(
                "UPDATE session SET deleted_at = COALESCE(deleted_at, ?) WHERE id = ?",
                (stamp, cid),
            )
        if purge:
            for cid in child_ids:
                if purge_ledger:
                    db.execute("DELETE FROM run WHERE session_id = ?", (cid,))
                db.execute("DELETE FROM session WHERE id = ?", (cid,))
            if purge_ledger:
                db.execute("DELETE FROM run WHERE session_id = ?", (session_id,))
            db.execute("DELETE FROM session WHERE id = ?", (session_id,))


def redact_run(
    db: DbConnection,
    run_id: str,
    *,
    secret: str,
    replacement: str = "[REDACTED]",
    blob_dir: Path | None = None,
    ts: int | None = None,
) -> None:
    """Replace ``secret`` inside a finished run's code/output blobs and mark ``redacted_at``."""
    if not secret:
        raise ValueError("secret must be non-empty")
    secret_b = secret.encode("utf-8")
    repl_b = replacement.encode("utf-8")
    stamp = now_ms() if ts is None else ts
    with tx(db):
        row = db.execute(
            "SELECT code_sha256, output_sha256, redacted_at FROM run WHERE id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"run not found: {run_id}")
        code_sha, out_sha, old_redacted = row[0], row[1], row[2]
        new_code_sha = code_sha
        new_out_sha = out_sha

        code_data = read_blob(db, code_sha, blob_dir=blob_dir)
        if secret_b in code_data:
            new_code_sha = put_blob(
                db, code_data.replace(secret_b, repl_b), blob_dir=blob_dir, ts=stamp
            )
        if out_sha is not None:
            out_data = read_blob(db, out_sha, blob_dir=blob_dir)
            if secret_b in out_data:
                new_out_sha = put_blob(
                    db, out_data.replace(secret_b, repl_b), blob_dir=blob_dir, ts=stamp
                )
        new_ts = max(stamp, int(old_redacted or 0) + 1)
        db.execute(
            """UPDATE run
               SET code_sha256 = ?, output_sha256 = ?, redacted_at = ?
               WHERE id = ?""",
            (new_code_sha, new_out_sha, new_ts, run_id),
        )


def latest_reported_values(
    db: DbConnection, session_id: str
) -> dict[str, tuple[int, float]]:
    """Return ``name -> (value_id, float)`` for the newest report per name.

    Includes non-finite newest rows (``value IS NULL`` -> ``float('nan')`` or
    ``inf``/``-inf``) so callers never silently fall back to an older stale
    finite value and ``tokens.render()`` flags them as missing/non-finite.
    """
    rows = db.execute(
        """SELECT rv.id, rv.name, rv.value, rv.raw
           FROM reported_value rv
           JOIN (
               SELECT rv2.name, MAX(rv2.id) AS max_id
               FROM reported_value rv2
               JOIN run r2 ON r2.id = rv2.run_id
               WHERE r2.session_id = ?
               GROUP BY rv2.name
           ) m ON rv.id = m.max_id""",
        (session_id,),
    ).fetchall()
    latest: dict[str, tuple[int, float]] = {}
    for row in rows:
        val = row[2]
        if val is None:
            raw_str = str(row[3]).strip().lower()
            if raw_str in ("inf", "+inf", "infinity", "+infinity", "float('inf')"):
                fval = float("inf")
            elif raw_str in ("-inf", "-infinity", "float('-inf')"):
                fval = float("-inf")
            else:
                fval = float("nan")
        else:
            fval = float(val)
        latest[str(row[1])] = (int(row[0]), fval)
    return latest


def session_evidence(
    db: DbConnection, session_id: str, *, auto_run_id: str | None = None
) -> set[str]:
    """Rebuild ``seen`` evidence keys for Auto Mode resume (O16 §2.1)."""
    seen: set[str] = set()
    if auto_run_id is not None:
        run_rows = db.execute(
            """SELECT r.id, r.result_digest, r.status
               FROM run r
               JOIN turn t ON t.id = r.turn_id
               WHERE t.auto_run_id = ?""",
            (auto_run_id,),
        ).fetchall()
        rv_rows = db.execute(
            """SELECT rv.name, rv.raw
               FROM reported_value rv
               JOIN run r ON r.id = rv.run_id
               JOIN turn t ON t.id = r.turn_id
               WHERE t.auto_run_id = ? AND r.status = 'ok'""",
            (auto_run_id,),
        ).fetchall()
        item_rows = db.execute(
            """SELECT i.kind, i.data
               FROM item i
               JOIN turn t ON t.id = i.turn_id
               WHERE t.auto_run_id = ? AND i.kind IN ('artifact', 'tool_result', 'code_result')""",
            (auto_run_id,),
        ).fetchall()
    else:
        run_rows = db.execute(
            "SELECT id, result_digest, status FROM run WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        rv_rows = db.execute(
            """SELECT rv.name, rv.raw
               FROM reported_value rv
               JOIN run r ON r.id = rv.run_id
               WHERE r.session_id = ? AND r.status = 'ok'""",
            (session_id,),
        ).fetchall()
        item_rows = db.execute(
            """SELECT kind, data FROM item
               WHERE session_id = ? AND kind IN ('artifact', 'tool_result', 'code_result')""",
            (session_id,),
        ).fetchall()

    for _run_id, digest, status in run_rows:
        if status == "ok" and digest:
            seen.add(f"run:{digest}")
    for name, raw in rv_rows:
        seen.add(f"{name}={raw}")
        seen.add(f"rv:{name}={raw}")

    for kind, data_raw in item_rows:
        data = json.loads(data_raw)
        if kind == "artifact" and data.get("sha256"):
            seen.add(str(data["sha256"]))
        elif kind == "code_result" and data.get("status") == "ok" and data.get("result_digest"):
            seen.add(f"run:{data['result_digest']}")
        elif kind == "tool_result":
            for src in data.get("sources", ()):
                seen.add(str(src))
            if data.get("status") == "ok" and data.get("preview"):
                seen.add(f"tool:{sha256_text(str(data['preview']))[:16]}")
    return seen
