"""Pure-stdlib two-tier LRU + SQLite TTL cache for scientific connector responses."""

from __future__ import annotations

import atexit
import copy
import hashlib
import json
import os
import sqlite3
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping

__all__ = ["ConnectorResultCache", "make_cache_key", "shared_cache_for_store"]

_SHARED_LOCK = threading.Lock()
_SHARED_CACHES: dict[str, "ConnectorResultCache"] = {}
_OPEN_CACHES_LOCK = threading.Lock()
_OPEN_CACHES: "weakref.WeakSet[ConnectorResultCache]" = weakref.WeakSet()


def _close_open_caches() -> None:
    with _SHARED_LOCK:
        _SHARED_CACHES.clear()
    with _OPEN_CACHES_LOCK:
        caches = list(_OPEN_CACHES)
    for cache in caches:
        try:
            cache.close()
        except Exception:  # noqa: BLE001 - best-effort shutdown cleanup
            pass


atexit.register(_close_open_caches)


def make_cache_key(
    kind: str,
    database: str,
    query: str,
    limit: int = 0,
    filters: Mapping[str, Any] | None = None,
) -> str:
    payload = {
        "kind": str(kind or ""),
        "database": str(database or "").strip().lower(),
        "query": " ".join(str(query or "").split()),
        "limit": int(limit),
        "filters": dict(filters or {}),
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class ConnectorResultCache:
    """Thread-safe in-memory LRU cache backed optionally by SQLite WAL."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        max_memory: int = 512,
        max_rows: int = 2000,
    ) -> None:
        self._max_memory = max(1, int(max_memory))
        self._max_rows = max(1, int(max_rows))
        self._lock = threading.RLock()
        self._mem: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._db_path = Path(db_path).expanduser() if db_path else None
        self._conn: sqlite3.Connection | None = None
        self._db_ready = False
        if self._db_path is not None:
            self._init_db()
        with _OPEN_CACHES_LOCK:
            _OPEN_CACHES.add(self)

    def _connect(self) -> sqlite3.Connection:
        assert self._db_path is not None
        conn = sqlite3.connect(
            str(self._db_path), timeout=5.0, check_same_thread=False
        )
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _ensure_conn(self) -> sqlite3.Connection | None:
        if not self._db_ready or self._db_path is None:
            return None
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    def _init_db(self) -> None:
        assert self._db_path is not None
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = self._connect()
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS connector_cache (
                        cache_key TEXT PRIMARY KEY,
                        value_json TEXT NOT NULL,
                        expires_at REAL NOT NULL,
                        last_used_at REAL NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_connector_cache_used "
                    "ON connector_cache(last_used_at)"
                )
            try:
                os.chmod(self._db_path, 0o600)
            except OSError:
                pass
            self._conn = conn
            self._db_ready = True
        except (OSError, sqlite3.Error):
            self._conn = None
            self._db_ready = False

    def get(self, key: str) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            entry = self._mem.get(key)
            if entry is not None:
                expires_at, value = entry
                if expires_at > now:
                    self._mem.move_to_end(key)
                    return copy.deepcopy(value)
                self._mem.pop(key, None)

            try:
                conn = self._ensure_conn()
                if conn is None:
                    return None
                row = conn.execute(
                    "SELECT value_json, expires_at FROM connector_cache WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    return None
                raw_json, expires_at = row[0], float(row[1])
                if expires_at <= now:
                    with conn:
                        conn.execute(
                            "DELETE FROM connector_cache WHERE cache_key = ?", (key,)
                        )
                    return None
                value = json.loads(raw_json)
                if not isinstance(value, dict):
                    with conn:
                        conn.execute(
                            "DELETE FROM connector_cache WHERE cache_key = ?", (key,)
                        )
                    return None
                with conn:
                    conn.execute(
                        "UPDATE connector_cache SET last_used_at = ? WHERE cache_key = ?",
                        (now, key),
                    )
            except (OSError, sqlite3.Error, ValueError, TypeError):
                return None

            self._put_mem(key, expires_at, value)
            return copy.deepcopy(value)

    def _put_mem(self, key: str, expires_at: float, value: dict[str, Any]) -> None:
        self._mem[key] = (expires_at, copy.deepcopy(value))
        self._mem.move_to_end(key)
        while len(self._mem) > self._max_memory:
            self._mem.popitem(last=False)

    def set(self, key: str, value: Mapping[str, Any], ttl_s: float) -> None:
        if ttl_s <= 0:
            return
        now = time.time()
        expires_at = now + float(ttl_s)
        snapshot = copy.deepcopy(dict(value))
        with self._lock:
            self._put_mem(key, expires_at, snapshot)
            try:
                conn = self._ensure_conn()
                if conn is None:
                    return
                encoded = json.dumps(snapshot, ensure_ascii=False, default=str)
                with conn:
                    conn.execute(
                        """
                        INSERT INTO connector_cache (cache_key, value_json, expires_at, last_used_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(cache_key) DO UPDATE SET
                            value_json = excluded.value_json,
                            expires_at = excluded.expires_at,
                            last_used_at = excluded.last_used_at
                        """,
                        (key, encoded, expires_at, now),
                    )
                    count = int(
                        conn.execute("SELECT COUNT(*) FROM connector_cache").fetchone()[0]
                    )
                    if count > self._max_rows:
                        overflow = count - self._max_rows
                        conn.execute(
                            """
                            DELETE FROM connector_cache
                            WHERE cache_key IN (
                                SELECT cache_key FROM connector_cache
                                ORDER BY last_used_at ASC
                                LIMIT ?
                            )
                            """,
                            (overflow,),
                        )
            except (OSError, sqlite3.Error, TypeError, ValueError):
                return

    def clear(self) -> None:
        with self._lock:
            self._mem.clear()
            try:
                conn = self._ensure_conn()
                if conn is None:
                    return
                with conn:
                    conn.execute("DELETE FROM connector_cache")
            except (OSError, sqlite3.Error):
                return

    def close(self) -> None:
        with self._lock:
            conn = self._conn
            self._conn = None
            self._db_ready = False
            if conn is not None:
                try:
                    conn.execute("PRAGMA optimize")
                except sqlite3.Error:
                    pass
                try:
                    conn.close()
                except sqlite3.Error:
                    pass


def shared_cache_for_store(store: Any) -> ConnectorResultCache:
    """Return a shared cache instance keyed by the store's directory."""
    db_path = getattr(store, "db_path", None) if store is not None else None
    if not db_path:
        key = "__memory__"
        target: Path | None = None
    else:
        target = Path(db_path).expanduser().parent / "connector_cache.db"
        try:
            key = str(target.resolve())
        except OSError:
            key = str(target)
    with _SHARED_LOCK:
        cache = _SHARED_CACHES.get(key)
        if cache is None:
            cache = ConnectorResultCache(target)
            _SHARED_CACHES[key] = cache
        return cache
