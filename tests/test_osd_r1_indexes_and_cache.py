"""Regression tests for Migration 47 composite and partial SQLite indexes."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from openai4s.storage.migrations import SCHEMA_VERSION
from openai4s.store import Store

_REQUIRED_INDEXES = (
    "ix_compute_jobs_owner_created",
    "ix_exec_root_order",
    "ix_frames_parent_created",
    "ix_artifacts_root_created",
)


def _plan(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    rows = conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return " | ".join(str(r[-1]) for r in rows)


def test_migration_47_indexes_created_and_used(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 47
    db = tmp_path / "r1.db"
    store = Store(db)
    try:
        assert store.schema_state()["version"] == 47
        existing = {
            row[0]
            for row in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert set(_REQUIRED_INDEXES) <= existing

        plans = {
            "compute_jobs": _plan(
                store._conn,
                "SELECT job_id FROM compute_jobs WHERE owner_key=? "
                "ORDER BY created_at DESC, job_id DESC LIMIT 10",
                ("owner-1",),
            ),
            "frames_roots": _plan(
                store._conn,
                "SELECT frame_id FROM frames WHERE parent_id IS NULL "
                "ORDER BY created_at DESC, frame_id DESC LIMIT 100",
            ),
            "artifacts_root": _plan(
                store._conn,
                "SELECT artifact_id FROM artifacts WHERE root_frame_id=? "
                "ORDER BY created_at DESC",
                ("frame-1",),
            ),
            "exec_order": _plan(
                store._conn,
                "SELECT producing_cell_id FROM execution_log WHERE root_frame_id=? "
                "ORDER BY COALESCE(state_revision, cell_index) DESC, created_at DESC, "
                "producing_cell_id DESC LIMIT 12",
                ("frame-1",),
            ),
        }
        assert "SCAN compute_jobs" not in plans["compute_jobs"], plans["compute_jobs"]
        for name, detail in plans.items():
            assert "USE TEMP B-TREE FOR ORDER BY" not in detail, f"{name}: {detail}"
    finally:
        store.close()


def test_migration_47_upgrades_v46_database(tmp_path: Path) -> None:
    db = tmp_path / "v46.db"
    store = Store(db)
    try:
        for name in _REQUIRED_INDEXES:
            store._conn.execute(f"DROP INDEX IF EXISTS {name}")
        store._conn.execute("DELETE FROM schema_migrations WHERE version = 47")
        store._conn.execute("PRAGMA user_version = 46")
        store._conn.commit()
    finally:
        store.close()

    upgraded = Store(db)
    try:
        assert upgraded.schema_state()["version"] == 47
        existing = {
            row[0]
            for row in upgraded._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert set(_REQUIRED_INDEXES) <= existing
    finally:
        upgraded.close()
