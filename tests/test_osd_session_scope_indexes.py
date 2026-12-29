"""Reading one session does not get slower with every other session kept."""

from __future__ import annotations

import sqlite3

import pytest

from openai4s.storage.migrations import SCHEMA_VERSION
from openai4s.store import Store

READS = {
    "host_call_totals": lambda store: store.session_host_call_totals("f1"),
    "host_calls": lambda store: store.list_session_host_calls("f1", limit=50),
    "artifact_by_name": lambda store: store.artifact_by_scope_filename(
        "missing.png", root_frame_id="f1", project_id="default"
    ),
}


def _fill(store: Store, sessions: int) -> None:
    conn = store._conn
    for index in range(sessions):
        frame = f"f{index}"
        conn.execute(
            "INSERT INTO frames(frame_id,root_frame_id,project_id,kind,status,"
            "created_at,updated_at) VALUES(?,?,'default','turn','done',?,?)",
            (frame, frame, index, index),
        )
        for item in range(5):
            key = f"{index}-{item}"
            conn.execute(
                "INSERT INTO artifacts(artifact_id,project_id,root_frame_id,filename,"
                "latest_version_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (f"a{key}", "default", frame, f"plot_{item}.png", f"v{key}", index, 0),
            )
            conn.execute(
                "INSERT INTO artifact_versions(version_id,artifact_id,frame_id,"
                "filename,path,created_at) VALUES(?,?,?,?,?,?)",
                (f"v{key}", f"a{key}", frame, f"plot_{item}.png", f"/w/{key}", index),
            )
            conn.execute(
                "INSERT INTO host_call_log(call_id,frame_id,method,ok,created_at)"
                " VALUES(?,?,'bash',1,?)",
                (f"h{key}", frame, index * 10 + item),
            )
    conn.commit()


def _work(store: Store, read) -> int:
    """How many blocks of SQLite instructions one read runs. No clock involved."""
    steps = 0

    def count() -> int:
        nonlocal steps
        steps += 1
        return 0

    store._conn.set_progress_handler(count, 10)
    try:
        read(store)
    finally:
        store._conn.set_progress_handler(None, 0)
    return steps


@pytest.mark.parametrize("name", sorted(READS))
def test_the_work_for_one_session_does_not_grow_with_the_others(tmp_path, name) -> None:
    work = []
    for sessions in (20, 1000):
        store = Store(tmp_path / f"{sessions}.db")
        _fill(store, sessions)
        work.append(_work(store, READS[name]))
        store.close()
    small, large = work
    assert large <= small * 2 + 10, f"{small} blocks for 20 sessions, {large} for 1000"


def test_an_existing_database_gets_the_indexes_and_keeps_its_rows(tmp_path) -> None:
    path = tmp_path / "old.db"
    store = Store(path)
    _fill(store, 3)
    store.close()
    conn = sqlite3.connect(path)
    before = conn.execute("SELECT * FROM host_call_log ORDER BY call_id").fetchall()
    # As the previous version left it: none of the new indexes, version 44.
    for index in ("artifacts_root", "ver_frame", "frames_root", "host_calls_frame"):
        conn.execute(f"DROP INDEX IF EXISTS ix_{index}")
    conn.execute("DELETE FROM schema_migrations WHERE version > 44")
    conn.execute("PRAGMA user_version = 44")
    conn.commit()
    conn.close()

    store = Store(path)
    rows = store._conn.execute("SELECT * FROM host_call_log ORDER BY call_id")
    assert [tuple(row) for row in rows] == before
    assert store._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    names = {
        row[0]
        for row in store._conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }
    assert {
        "ix_artifacts_root",
        "ix_ver_frame",
        "ix_frames_root",
        "ix_host_calls_frame",
    } <= names
    store.close()
