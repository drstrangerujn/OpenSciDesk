"""Settings, model profiles, and message feedback on Store's connection."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Callable


@contextmanager
def _write_transaction(
    connection: sqlite3.Connection, *, immediate: bool = False
) -> Iterator[None]:
    """Run a write with rollback on ``BaseException`` (savepoint-safe when nested)."""
    if connection.in_transaction:
        savepoint = f"_osd_sp_{uuid.uuid4().hex[:8]}"
        connection.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
        except BaseException:
            connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            raise
        connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        return
    if immediate:
        connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.commit()
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise


class SettingsRepository:
    """Own the ``settings`` key/value table and its structured projections."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        lock: Any,
        *,
        clock_ms: Callable[[], int],
    ) -> None:
        self._connection = connection
        self._lock = lock
        self._clock_ms = clock_ms

    def get(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT value FROM settings WHERE key=?",
                (key,),
            ).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, value, self._clock_ms()),
        )

    def delete(self, key: str) -> None:
        self._execute("DELETE FROM settings WHERE key=?", (key,))

    def delete_if_value(self, key: str, expected_value: str) -> bool:
        """Delete one exact setting generation without an ABA race."""

        with self._lock, _write_transaction(self._connection):
            cursor = self._connection.execute(
                "DELETE FROM settings WHERE key=? AND value=?",
                (key, expected_value),
            )
            return cursor.rowcount == 1

    def list_model_profiles(self) -> list[dict]:
        raw = self.get("model_profiles")
        if not raw:
            return []
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            return []
        return value if isinstance(value, list) else []

    def set_model_profiles(self, profiles: list[dict]) -> None:
        self.set("model_profiles", json.dumps(profiles))

    def mutate_model_profiles(self, mutate: Callable[[list[dict]], Any]) -> Any:
        """Atomically read, mutate, and write profiles under Store's RLock.

        Fail closed if the stored ``model_profiles`` JSON is corrupt or not a
        list so a subsequent mutation cannot silently wipe saved profiles.
        """
        with self._lock, _write_transaction(self._connection, immediate=True):
            raw = self.get("model_profiles")
            if not raw:
                profiles: list[dict] = []
            else:
                try:
                    value = json.loads(raw)
                except (ValueError, TypeError) as error:
                    raise ValueError(
                        "model_profiles setting contains invalid JSON"
                    ) from error
                if not isinstance(value, list):
                    raise ValueError(
                        "model_profiles setting must be a JSON list"
                    )
                profiles = value
            result = mutate(profiles)
            self.set_model_profiles(profiles)
            return result

    def set_feedback(self, frame_id: str, key: str, rating: str | None) -> None:
        setting_key = f"fb:{frame_id}:{key}"
        if rating:
            self.set(setting_key, rating)
        else:
            self._execute(
                "DELETE FROM settings WHERE key=?",
                (setting_key,),
            )

    def list_feedback(self, frame_id: str) -> dict:
        prefix = f"fb:{frame_id}:"
        with self._lock:
            rows = self._connection.execute(
                "SELECT key,value FROM settings WHERE key LIKE ?",
                (f"{prefix}%",),
            ).fetchall()
        return {row["key"][len(prefix) :]: row["value"] for row in rows}

    def _execute(self, sql: str, params: tuple = ()) -> None:
        with self._lock, _write_transaction(self._connection):
            self._connection.execute(sql, params)


__all__ = ["SettingsRepository"]
