"""Standalone WAL concurrency and crash-recovery stress tests (Phase 2B)."""

from __future__ import annotations

import shutil
import sqlite3
import threading
import time
from pathlib import Path

from openai4s.store import Store
from openscidesk.migration.evidence_memory import EvidenceMemory

_LIVE_DATA_DIR = Path.home() / ".openscidesk"


def _snapshot_db(src: Path, dst: Path) -> bool:
    """Copy a SQLite DB (and WAL/SHM sidecars if present) safely to a temp file."""
    if not src.is_file():
        return False
    shutil.copyfile(src, dst)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(src) + suffix)
        if sidecar.is_file():
            shutil.copyfile(sidecar, Path(str(dst) + suffix))
    return True


def _enable_wal(conn: sqlite3.Connection) -> str:
    conn.execute("PRAGMA busy_timeout = 5000")
    mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    conn.execute("PRAGMA synchronous = NORMAL")
    return str(mode).lower()


def _wal_stress_roundtrip(db_path: Path, write_fn) -> None:
    writer_conn = sqlite3.connect(db_path, timeout=5.0, check_same_thread=False)
    try:
        assert _enable_wal(writer_conn) == "wal"
        writer_conn.commit()
    finally:
        writer_conn.close()

    errors: list[BaseException] = []
    stop_readers = threading.Event()
    reads_completed = [0]

    def reader_worker() -> None:
        rconn = sqlite3.connect(db_path, timeout=5.0)
        try:
            rconn.execute("PRAGMA busy_timeout = 5000")
            while not stop_readers.is_set():
                rconn.execute(
                    "SELECT count(*) FROM sqlite_master"
                ).fetchone()
                reads_completed[0] += 1
                time.sleep(0.005)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            rconn.close()

    threads = [threading.Thread(target=reader_worker, daemon=True) for _ in range(4)]
    for t in threads:
        t.start()

    try:
        for i in range(15):
            write_fn(i)
    finally:
        stop_readers.set()
        for t in threads:
            t.join(timeout=5)

    assert not errors, f"WAL concurrent reader/writer failures: {errors!r}"
    assert reads_completed[0] >= 4

    # Simulate uncheckpointed connection reopen & clean TRUNCATE checkpoint.
    check_conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        check_conn.execute("PRAGMA busy_timeout = 5000")
        assert _enable_wal(check_conn) == "wal"
        integrity = check_conn.execute("PRAGMA integrity_check").fetchone()[0]
        assert integrity == "ok"
        res = check_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert res is not None and res[0] == 0
        quick = check_conn.execute("PRAGMA quick_check").fetchone()[0]
        assert quick == "ok"
    finally:
        check_conn.close()


def test_openai4s_store_wal_concurrency_and_recovery(tmp_path):
    """Verify Store WAL concurrency and checkpoint recovery on live copy or synthetic fixture."""
    dst = tmp_path / "openai4s.db"
    _snapshot_db(_LIVE_DATA_DIR / "openai4s.db", dst)

    store = Store(dst)
    try:
        pid = store.create_project(name="WAL Probe")["project_id"]
        fid = store.new_frame(kind="turn", name="WAL Frame", project_id=pid)

        def write_step(idx: int) -> None:
            store.add_message(
                root_frame_id=fid,
                branch_id=fid,
                role="assistant",
                content=f"wal probe msg {idx}",
                frame_id=fid,
            )

        _wal_stress_roundtrip(dst, write_step)
        assert store.message_count(fid) >= 15
    finally:
        store.close()


def test_knowledge_db_wal_concurrency_and_recovery(tmp_path):
    """Verify EvidenceMemory WAL concurrency and recovery without modifying live DB."""
    live_kb = _LIVE_DATA_DIR / "osd_knowledge.db"
    dst_kb = tmp_path / "osd_knowledge.db"
    if not _snapshot_db(live_kb, dst_kb):
        mem = EvidenceMemory(tmp_path)
        mem.add_memory(project_id="wal-proj", body="baseline seed memory", evidence_tier="observed")
    else:
        mem = EvidenceMemory(tmp_path)

    def write_step(idx: int) -> None:
        mem.add_memory(
            project_id="wal-proj",
            body=f"WAL memory stress item {idx}",
            evidence_tier="observed",
        )

    _wal_stress_roundtrip(dst_kb, write_step)
    rows = mem.list_memories(project_id="wal-proj")
    assert len(rows) >= 15


def test_store_wal_mode_is_opt_in(tmp_path, monkeypatch):
    """Default stays rollback-journal; OPENAI4S_SQLITE_WAL opts into durable WAL."""
    monkeypatch.delenv("OPENAI4S_SQLITE_WAL", raising=False)
    default_store = Store(tmp_path / "default.db")
    try:
        mode = default_store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "delete"
    finally:
        default_store.close()

    monkeypatch.setenv("OPENAI4S_SQLITE_WAL", "1")
    wal_store = Store(tmp_path / "wal.db")
    try:
        mode = wal_store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert wal_store._conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        wal_store.close()
