"""Targeted O17a regression tests for OpenSciDesk v1.0 store & v0.6.3 migrator."""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import stat
import subprocess
import sys

import msgspec
import pytest

from tests.fixtures.v063_seed import V063SeedStore as V063Store
from openscidesk.store import (
    DEFAULT_DB_FILENAME,
    INLINE_BLOB_LIMIT,
    ApprovalStateError,
    DataDirLock,
    InstanceLockedError,
    StoreDB,
    after_commit,
    connect,
    find,
    put_blob_conn,
    redact_text,
    tx,
)
from openscidesk.store.v06_migrator import (
    DEFAULT_TARGET_DB_NAME,
    EXIT_OK,
    EXIT_QUARANTINED,
    EXIT_REFUSED,
    SIDECAR_SUFFIXES,
    Refuse,
    main as migrator_main,
    migrate_v063,
)

NOW = 1_760_000_000_000


def _seed_project_and_session(
    store: StoreDB,
    *,
    project_id: str = "p1",
    session_id: str = "s1",
    title: str = "Main chat",
) -> None:
    with store.tx() as db:
        db.execute(
            "INSERT OR IGNORE INTO project(id, name, root_path, created_at) "
            "VALUES (?, ?, ?, ?)",
            (project_id, "OA Study", f"/tmp/{project_id}", NOW),
        )
        db.execute(
            "INSERT INTO session(id, project_id, origin, readonly, title, last_seq, created_at, updated_at) "
            "VALUES (?, ?, 'v1', 0, ?, 0, ?, ?)",
            (session_id, project_id, title, NOW, NOW),
        )


def _fresh_v063(src_dir: pathlib.Path) -> tuple[pathlib.Path, V063Store]:
    src_dir.mkdir(parents=True, exist_ok=True)
    db_path = src_dir / "openai4s.db"
    st = V063Store(str(db_path))
    return db_path, st


# ------------------------------------------------------------ O17a P0 #6
def test_p0_6_tx_commit_busy_rolls_back_and_clears_in_transaction(
    tmp_path: pathlib.Path,
) -> None:
    """A SQLITE_BUSY COMMIT failure must roll back and leave in_transaction=False."""
    db_path = tmp_path / DEFAULT_DB_FILENAME

    # 1. Raw connect() + module-level tx()
    writer = connect(db_path, rollback_journal=True)
    writer.execute("PRAGMA busy_timeout=0")
    reader = sqlite3.connect(db_path, isolation_level=None)
    try:
        # Reader acquires a SHARED lock so writer's COMMIT (needing EXCLUSIVE) hits SQLITE_BUSY
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM setting").fetchone()

        with pytest.raises(sqlite3.OperationalError):
            with tx(writer):
                writer.execute(
                    "INSERT INTO setting(key, value, updated_at) VALUES ('k_busy', '1', ?)",
                    (NOW,),
                )

        assert writer.in_transaction is False
        reader.execute("COMMIT")

        # Subsequent write commits durably and survives reopen
        with tx(writer):
            writer.execute(
                "INSERT INTO setting(key, value, updated_at) VALUES ('k_after', '2', ?)",
                (NOW,),
            )
        assert writer.in_transaction is False
    finally:
        reader.close()
        writer.close()

    # Reopen and verify k_after persisted and k_busy did not
    check = connect(db_path, rollback_journal=True)
    try:
        keys = [r[0] for r in check.execute("SELECT key FROM setting ORDER BY key")]
        assert keys == ["k_after"]
    finally:
        check.close()

    # 2. StoreDB.tx() path too
    with StoreDB(db_path, rollback_journal=True) as store:
        store.execute("PRAGMA busy_timeout=0")
        reader2 = sqlite3.connect(db_path, isolation_level=None)
        try:
            reader2.execute("BEGIN")
            reader2.execute("SELECT COUNT(*) FROM setting").fetchone()
            with pytest.raises(sqlite3.OperationalError):
                with store.tx() as db:
                    db.execute(
                        "INSERT INTO setting(key, value, updated_at) VALUES ('k_busy2', '3', ?)",
                        (NOW,),
                    )
            assert store.conn.in_transaction is False
            reader2.execute("COMMIT")
            with store.tx() as db:
                db.execute(
                    "INSERT INTO setting(key, value, updated_at) VALUES ('k_after2', '4', ?)",
                    (NOW,),
                )
        finally:
            reader2.close()

    with StoreDB(db_path, rollback_journal=True) as store2:
        keys = [r[0] for r in store2.fetchall("SELECT key FROM setting ORDER BY key")]
        assert keys == ["k_after", "k_after2"]


# ------------------------------------------------------------ O17a P0 #7
def test_p0_7_shared_db_filename_empty_target_and_target_inside_source(
    tmp_path: pathlib.Path,
) -> None:
    assert DEFAULT_DB_FILENAME == "openscidesk.db"
    assert DEFAULT_DB_FILENAME == DEFAULT_TARGET_DB_NAME

    src_dir = tmp_path / "src"
    db_path, st = _fresh_v063(src_dir)
    proj = st.create_project(name="P1", folder_path=str(tmp_path / "ws1"))
    fid = st.new_frame(project_id=proj["project_id"], name="Chat 1")
    st.add_message(root_frame_id=fid, frame_id=fid, role="user", content="hello")
    st.close()

    # Reject target-inside-source BEFORE copying anything
    inside = src_dir / "nested_v1"
    with pytest.raises(Refuse, match="inside source"):
        migrate_v063(db_path, inside)
    assert not inside.exists()
    assert not inside.with_name(inside.name + ".staging").exists()

    with pytest.raises(Refuse, match="inside source"):
        migrate_v063(db_path, src_dir)

    # Allow migrating into an existing EMPTY target directory
    empty_target = tmp_path / "empty_target"
    empty_target.mkdir()
    res = migrate_v063(db_path, empty_target)
    assert res.exit_code == EXIT_OK
    assert res.db_path == empty_target / DEFAULT_DB_FILENAME
    assert res.db_path.is_file()

    # Refuse target directories containing openscidesk.db, openscidesk.sqlite, v1.partial, or other files
    for fname in ("openscidesk.db", "openscidesk.sqlite", "v1.partial", "other.txt"):
        t = tmp_path / f"occupied_{fname.replace('.', '_')}"
        t.mkdir()
        (t / fname).write_bytes(b"x")
        with pytest.raises(Refuse, match="already exists"):
            migrate_v063(db_path, t)


# ------------------------------------------------------------ O17a P0 #8
def test_p0_8_data_dir_lock_contention_and_private_permissions(
    tmp_path: pathlib.Path,
) -> None:
    data_dir = tmp_path / "private_data"
    lock1 = DataDirLock(data_dir)
    with lock1:
        assert lock1.locked is True
        assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(lock1.lock_path.stat().st_mode) == 0o600
        lock_text = lock1.lock_path.read_text("ascii")
        assert f"pid={os.getpid()}" in lock_text
        assert "ts=" in lock_text

        # Second lock in same process fails cleanly with InstanceLockedError
        lock2 = DataDirLock(data_dir)
        with pytest.raises(InstanceLockedError, match="already locked"):
            lock2.acquire()
        assert lock2.locked is False

        # Second lock from a separate OS process also fails cleanly
        env = dict(os.environ)
        env["PYTHONPATH"] = str(pathlib.Path(__file__).resolve().parents[1])
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; from openscidesk.store import DataDirLock, InstanceLockedError; "
                    f"lock = DataDirLock({str(data_dir)!r});\n"
                    "try:\n"
                    "    lock.acquire()\n"
                    "except InstanceLockedError:\n"
                    "    sys.exit(42)\n"
                    "sys.exit(1)\n"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 42, proc.stderr

        # First lock holder was not disturbed
        assert f"pid={os.getpid()}" in lock1.lock_path.read_text("ascii")

    assert lock1.locked is False
    # After release, another lock can acquire cleanly
    with DataDirLock(data_dir) as lock3:
        assert lock3.locked is True

    # Newly created StoreDB dir (0700) and DB file (0600)
    store_dir = tmp_path / "fresh_store_dir"
    db_file = store_dir / DEFAULT_DB_FILENAME
    with StoreDB(db_file):
        assert stat.S_IMODE(store_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_file.stat().st_mode) == 0o600


# ------------------------------------------------------------ P1 #10 after_commit
def test_after_commit_fires_on_commit_discards_on_rollback_and_immediate_outside_tx(
    tmp_path: pathlib.Path,
) -> None:
    events: list[str] = []
    with StoreDB(tmp_path / "hooks.db", rollback_journal=True) as store:
        # Outside a transaction: fires immediately
        after_commit(store, lambda: events.append("immediate"))
        assert events == ["immediate"]

        # Inside outer transaction: fires only AFTER commit
        with store.tx() as db:
            db.execute(
                "INSERT INTO setting(key, value, updated_at) VALUES ('a', '1', ?)", (NOW,)
            )
            after_commit(store, lambda: events.append("outer_1"))
            # Nested savepoint that rolls back: inner hook discarded, outer survives
            with pytest.raises(RuntimeError):
                with store.tx() as db2:
                    db2.execute(
                        "INSERT INTO setting(key, value, updated_at) VALUES ('b', '2', ?)",
                        (NOW,),
                    )
                    after_commit(db2, lambda: events.append("inner_rolled_back"))
                    raise RuntimeError("rollback inner")
            after_commit(db, lambda: events.append("outer_2"))
            assert events == ["immediate"]
        assert events == ["immediate", "outer_1", "outer_2"]

        # Outer rollback discards all hooks
        with pytest.raises(RuntimeError):
            with store.tx() as db:
                db.execute(
                    "INSERT INTO setting(key, value, updated_at) VALUES ('c', '3', ?)",
                    (NOW,),
                )
                after_commit(store, lambda: events.append("outer_rolled_back"))
                raise RuntimeError("rollback outer")
        assert events == ["immediate", "outer_1", "outer_2"]

        # SQLITE_BUSY commit failure discards hooks
        store.execute("PRAGMA busy_timeout=0")
        reader = sqlite3.connect(tmp_path / "hooks.db", isolation_level=None)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM setting").fetchone()
            with pytest.raises(sqlite3.OperationalError):
                with store.tx() as db:
                    db.execute(
                        "INSERT INTO setting(key, value, updated_at) VALUES ('d', '4', ?)",
                        (NOW,),
                    )
                    after_commit(store, lambda: events.append("busy_discarded"))
            assert events == ["immediate", "outer_1", "outer_2"]
        finally:
            reader.close()


# ------------------------------------------------------------ P1 #26 + GC race
def test_p1_26_shared_put_blob_conn_duplicate_created_at_refresh_and_safe_gc(
    tmp_path: pathlib.Path,
) -> None:
    assert INLINE_BLOB_LIMIT == 65536
    with StoreDB(tmp_path / "blob_gc.db") as store:
        # 20 KB blob stored via put_blob_conn stays inline (64 KB limit)
        payload_20k = b"B" * 20_000
        sha_20k = put_blob_conn(
            store.conn, store.blobs_dir, payload_20k, created_at=NOW - 50_000
        )
        row = store.fetchone(
            "SELECT inline, created_at FROM blob WHERE sha256 = ?", (sha_20k,)
        )
        assert row["inline"] is not None
        assert not store.blob_path(sha_20k).exists()

        # Re-inserting duplicate 20 KB blob refreshes created_at so GC does NOT delete it
        put_blob_conn(
            store.conn, store.blobs_dir, payload_20k, created_at=NOW + 10_000
        )
        assert store.cleanup_orphan_blobs(older_than_ms=NOW) == 0
        assert store.get_blob(sha_20k) == payload_20k

        # Disk blob (> 64 KB): re-insert refreshes created_at -> survives GC
        big_keep = b"K" * 70_000
        sha_keep = store.put_blob(big_keep, created_at=NOW - 50_000)
        assert store.blob_path(sha_keep).is_file()
        store.put_blob(big_keep, created_at=NOW + 5_000)
        assert store.cleanup_orphan_blobs(older_than_ms=NOW) == 0
        assert store.blob_path(sha_keep).is_file()
        assert store.get_blob(sha_keep) == big_keep

        # Truly old orphan disk blob is deleted from DB and disk cleanly
        big_drop = b"D" * 70_000
        sha_drop = store.put_blob(big_drop, created_at=NOW - 50_000)
        assert store.blob_path(sha_drop).is_file()
        assert store.cleanup_orphan_blobs(older_than_ms=NOW) == 1
        assert store.fetchone("SELECT 1 FROM blob WHERE sha256 = ?", (sha_drop,)) is None
        assert not store.blob_path(sha_drop).exists()


# ------------------------------------------------------------ P1 #27 Redaction
def test_p1_27_redaction_json_escaped_forks_and_all_surfaces(
    tmp_path: pathlib.Path,
) -> None:
    secret = r'pa"ss\word-SECRET'
    esc_secret = json.dumps(secret)[1:-1]
    assert esc_secret != secret
    assert secret not in redact_text(json.dumps({"k": secret}), secret)
    assert esc_secret not in redact_text(json.dumps({"k": secret}), secret)

    with StoreDB(tmp_path / "redact.db") as store:
        _seed_project_and_session(
            store, project_id="p1", session_id="s1", title=f"Study with {secret}"
        )

        # Turn + finished run with secret in code, JSON-escaped disk output, and reported_value
        with store.tx() as db:
            db.execute(
                "INSERT INTO turn(id, session_id, ordinal, origin, status, model, started_at, ended_at) "
                "VALUES ('t1', 's1', 1, 'user', 'done', 'gemini-4', ?, ?)",
                (NOW, NOW + 20),
            )
        store.create_run(
            "r1",
            project_id="p1",
            title="run with secret",
            lang="python",
            code=f"cfg = {json.dumps({'pw': secret})}\n",
            session_id="s1",
            turn_id="t1",
            created_at=NOW,
        )
        # > 64KB JSON blob on disk containing JSON-escaped secret
        big_json_out = json.dumps({"pad": "x" * 70_000, "pw": secret}).encode("utf-8")
        out_sha = store.put_blob(big_json_out, created_at=NOW)
        assert store.blob_path(out_sha).is_file()
        env_sha = store.put_blob(b'{"python":"3.12"}', created_at=NOW)
        with store.tx() as db:
            db.execute(
                "INSERT INTO reported_value(run_id, name, raw, value) "
                "VALUES ('r1', 'leak_val', ?, NULL)",
                (f"val={secret}",),
            )
            db.execute(
                "UPDATE run SET status='ok', env_sha256=?, output_sha256=?, "
                "result_digest='abcd', ended_at=? WHERE id='r1'",
                (env_sha, out_sha, NOW + 10),
            )

        # Inline JSON blob with JSON-escaped secret attached to item
        inline_json_blob = store.put_blob(
            json.dumps({"nested": secret}).encode("utf-8"), created_at=NOW
        )
        item1 = store.append_item(
            "s1",
            actor="user",
            kind="user_msg",
            data={"kind": "user_msg", "raw": secret},
            text=f"My key is {secret}",
            turn_id="t1",
            run_id="r1",
            blob_sha256=inline_json_blob,
        )

        # Approval, Review, Finding, Memory
        with store.tx() as db:
            db.execute(
                "INSERT INTO approval(id, project_id, session_id, turn_id, trigger, rule, summary, "
                "action, action_sha256, status, scope, answer, created_at) "
                "VALUES ('ap1', 'p1', 's1', 't1', 'question', 'q:1', ?, ?, 'h1', 'pending', 'once', ?, ?)",
                (
                    f"Approve {secret}",
                    json.dumps({"cmd": secret}),
                    f"Ans {secret}",
                    NOW,
                ),
            )
            db.execute(
                "INSERT INTO review(id, session_id, turn_id, subject_sha256, cause, gate_status, "
                "gates, llm_status, dropped, created_at) "
                "VALUES ('rev1', 's1', 't1', 'sub', 'click', 'fail', ?, 'done', ?, ?)",
                (json.dumps([f"gate {secret}"]), json.dumps([f"drop {secret}"]), NOW),
            )
            db.execute(
                "INSERT INTO finding(id, review_id, source, rule, severity, item_id, quote, "
                "evidence, problem, fix, fingerprint) "
                "VALUES ('f1', 'rev1', 'gate', 'G1', 'blocker', ?, ?, ?, ?, ?, 'fp1')",
                (
                    item1["id"],
                    f"quote {secret}",
                    json.dumps([f"ev {secret}"]),
                    f"problem {secret}",
                    f"fix {secret}",
                ),
            )
            db.execute(
                "INSERT INTO memory(id, project_id, text, source, created_at, updated_at) "
                "VALUES ('mem1', 'p1', ?, 'user', ?, ?)",
                (f"Remember {secret}", NOW, NOW),
            )

        # Fork s1 -> s_fork1 -> s_fork2 (2 levels deep!)
        store.fork_session(
            "s1", new_session_id="s_fork1", through_seq=1, title=f"Fork1 {secret}"
        )
        store.fork_session(
            "s_fork1", new_session_id="s_fork2", through_seq=1, title=f"Fork2 {secret}"
        )

        # Redact session s1 without memory first
        res = store.redact_session("s1", secret_text=secret, include_memory=False)
        assert res["redacted_items"] == 3  # s1 + s_fork1 + s_fork2
        assert res["redacted_blobs"] >= 3  # inline item blob + run code + run disk output
        assert set(res["redacted_sessions"]) == {"s1", "s_fork1", "s_fork2"}
        assert res["redacted_titles"] == 3
        assert res["redacted_reported_values"] == 1
        assert res["redacted_approvals"] == 1
        assert res["redacted_findings"] == 1
        assert res["uncovered_surfaces"] == ["memory"]

        # Verify all session/fork/blob/run/approval/review/finding/reported_value surfaces are clean
        for sid in ("s1", "s_fork1", "s_fork2"):
            srow = store.fetchone("SELECT title FROM session WHERE id = ?", (sid,))
            assert secret not in srow["title"]
            irow = store.fetchone(
                "SELECT text, data, blob_sha256 FROM item WHERE session_id = ? AND seq = 1",
                (sid,),
            )
            assert secret not in irow["text"]
            assert secret not in irow["data"] and esc_secret not in irow["data"]
            bbytes = store.get_blob(irow["blob_sha256"])
            assert secret.encode() not in bbytes and esc_secret.encode() not in bbytes

        rrow = store.fetchone("SELECT code_sha256, output_sha256 FROM run WHERE id = 'r1'")
        for sha in (rrow["code_sha256"], rrow["output_sha256"]):
            raw = store.get_blob(sha)
            assert secret.encode() not in raw and esc_secret.encode() not in raw
        assert not store.blob_path(out_sha).exists()

        rv = store.fetchone("SELECT raw, value FROM reported_value WHERE run_id = 'r1'")
        assert secret not in rv["raw"] and rv["value"] is None

        ap = store.fetchone("SELECT summary, action, answer FROM approval WHERE id = 'ap1'")
        assert secret not in ap["summary"]
        assert secret not in ap["action"] and esc_secret not in ap["action"]
        assert json.loads(ap["action"])["cmd"] == "[REDACTED]"
        assert secret not in ap["answer"]

        fr = store.fetchone("SELECT quote, problem, fix, evidence FROM finding WHERE id = 'f1'")
        assert all(secret not in fr[c] for c in ("quote", "problem", "fix", "evidence"))

        # Memory was uncovered when include_memory=False
        mem_before = store.fetchone("SELECT text FROM memory WHERE id = 'mem1'")
        assert secret in mem_before["text"]

        # Redact again with include_memory=True
        res2 = store.redact_session("s1", secret_text=secret, include_memory=True)
        assert res2["redacted_memories"] == 1
        assert res2["uncovered_surfaces"] == []
        mem_after = store.fetchone("SELECT text FROM memory WHERE id = 'mem1'")
        assert secret not in mem_after["text"]

        # FTS5 integrity & raw DB file free of secret
        store.execute("INSERT INTO search(search) VALUES('integrity-check')")
        db_bytes = (tmp_path / "redact.db").read_bytes()
        assert secret.encode() not in db_bytes
        assert esc_secret.encode() not in db_bytes


# ------------------------------------------------------------ Store P2s & Perf
def test_store_p2_approval_indexes_decide_guard_and_search_edge_cases(
    tmp_path: pathlib.Path,
) -> None:
    with StoreDB(tmp_path / "p2.db") as store:
        # 1. approval_turn & approval_session indexes exist
        idx_names = {
            r[0]
            for r in store.fetchall(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='approval'"
            )
        }
        assert {"approval_turn", "approval_session"} <= idx_names

        # 2. decide_approval refuses non-pending transitions
        _seed_project_and_session(store)
        with store.tx() as db:
            db.execute(
                "INSERT INTO approval(id, project_id, session_id, trigger, rule, summary, "
                "action, action_sha256, status, scope, created_at) "
                "VALUES ('ap_deny', 'p1', 's1', 'network', 'network:a', 'Allow A', "
                "'{}', 'h1', 'pending', 'once', ?)",
                (NOW,),
            )
            db.execute(
                "INSERT INTO approval(id, project_id, session_id, trigger, rule, summary, "
                "action, action_sha256, status, scope, created_at) "
                "VALUES ('ap_exp', 'p1', 's1', 'network', 'network:b', 'Allow B', "
                "'{}', 'h2', 'pending', 'once', ?)",
                (NOW,),
            )
        assert store.decide_approval("ap_deny", status="denied")["status"] == "denied"
        with pytest.raises(ApprovalStateError):
            store.decide_approval("ap_deny", status="approved")
        assert store.fetchone("SELECT status FROM approval WHERE id = 'ap_deny'")["status"] == "denied"

        assert store.decide_approval("ap_exp", status="expired")["status"] == "expired"
        with pytest.raises(ApprovalStateError):
            store.decide_approval("ap_exp", status="approved")
        assert store.fetchone("SELECT status FROM approval WHERE id = 'ap_exp'")["status"] == "expired"

        # 3. Search NUL bytes never raise OperationalError & German ß/STRASSE casefold works
        store.append_item(
            "s1",
            actor="user",
            kind="user_msg",
            data={"kind": "user_msg"},
            text="Berliner Straße 42 und Gross-Straße",
        )
        store.append_item(
            "s1",
            actor="assistant",
            kind="assistant_msg",
            data={"kind": "assistant_msg"},
            text="UPPERCASE STRASSE REPORT",
        )

        # NUL queries never crash
        assert find(store, "\x00") == []
        assert find(store, "\x00\x00\x00") == []
        assert find(store, "abc\x00def") == []
        assert len(find(store, "Berliner\x00")) == 1

        # German ß <-> STRASSE bidirectional casefold
        hits_upper = find(store, "STRASSE")
        assert len(hits_upper) == 2
        hits_sharp = find(store, "Straße")
        assert len(hits_sharp) == 2
        hits_mixed = find(store, "GROSS-STRASSE")
        assert len(hits_mixed) == 1
        assert "Gross-Straße" in hits_mixed[0]["text"]


# ------------------------------------------------------------ Migrator #29-#33 & P2s
def test_migrator_p1_29_30_corrupt_rows_and_non_finite_json(
    tmp_path: pathlib.Path,
) -> None:
    src_dir = tmp_path / "src_p29_30"
    db_path, st = _fresh_v063(src_dir)
    proj = st.create_project(name="P1", folder_path=str(tmp_path / "ws_p29"))
    pid = proj["project_id"]
    fid = st.new_frame(project_id=pid, name="Chat")
    st.add_message(root_frame_id=fid, frame_id=fid, role="user", content="good message")
    st.close()

    con = sqlite3.connect(db_path)
    try:
        # #29: inf timestamp, invalid UTF-8 bytes in TEXT, lone surrogate in JSON metadata,
        # BLOB stdout, inf wall_s
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
            "VALUES ('m_inf_ts', ?, ?, ?, 2, 'user', 'bad ts', 9e999)",
            (fid, fid, fid),
        )
        # Raw invalid UTF-8 bytes in a TEXT column (handled by tolerant text_factory)
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
            "VALUES ('m_bad_utf8', ?, ?, ?, 3, 'user', CAST(X'68656c6c6fff776f726c64' AS TEXT), 1760000000100)",
            (fid, fid, fid),
        )
        # Lone surrogate inside JSON metadata (parsed by json.loads into '\ud800')
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, metadata, created_at) "
            "VALUES ('m_surr_meta', ?, ?, ?, 4, 'user', 'meta with surrogate', '{\"bad\": \"\\ud800\"}', 1760000000150)",
            (fid, fid, fid),
        )
        con.execute(
            "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id, "
            "cell_seq, cell_index, language, status, code, code_hash, stdout, wall_s, created_at) "
            "VALUES ('c_blob_out', ?, ?, ?, 1, 0, 'python', 'ok', 'print(1)', 'h1', ?, 0.1, 1760000000200)",
            (fid, fid, pid, b"\xff\xfeBINARY_STDOUT"),
        )
        con.execute(
            "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id, "
            "cell_seq, cell_index, language, status, code, code_hash, stdout, wall_s, created_at) "
            "VALUES ('c_inf_wall', ?, ?, ?, 2, 1, 'python', 'ok', 'print(2)', 'h2', '2', 9e999, 1760000000300)",
            (fid, fid, pid),
        )
        # #30: Legacy NaN / Infinity in metadata JSON
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, metadata, created_at) "
            "VALUES ('m_nan_json', ?, ?, ?, 5, 'assistant', 'has nan meta', "
            "'{\"p_val\": NaN, \"hi\": Infinity, \"lo\": -Infinity}', 1760000000400)",
            (fid, fid, fid),
        )
        con.commit()
    finally:
        con.close()

    target = tmp_path / "v1_p29_30"
    res = migrate_v063(db_path, target)
    assert res.exit_code == EXIT_QUARANTINED
    assert res.quarantine_path is not None
    q_recs = [
        json.loads(line)
        for line in res.quarantine_path.read_text("utf-8").splitlines()
        if line.strip()
    ]
    q_pks = {r["pk"] for r in q_recs}
    assert q_pks == {"m_inf_ts", "c_blob_out", "c_inf_wall"}

    # Verify NaN/Inf, invalid-UTF8 (replaced with U+FFFD), and surrogate-meta messages
    # are all strict RFC-8259 JSON decodable by msgspec
    v1 = sqlite3.connect(res.db_path)
    v1.row_factory = sqlite3.Row
    try:
        rows = v1.execute("SELECT text, data FROM item ORDER BY seq").fetchall()
        assert len(rows) == 4
        for r in rows:
            decoded = msgspec.json.decode(r["data"].encode("utf-8"))
            assert isinstance(decoded, dict)
        utf8_row = [r for r in rows if "m_bad_utf8" in r["data"]][0]
        assert "\ufffd" in utf8_row["text"]
        surr_row = msgspec.json.decode(
            [r["data"] for r in rows if "m_surr_meta" in r["data"]][0].encode("utf-8")
        )
        assert surr_row["legacy_metadata"]["bad"] in ("?", "\ufffd")
        assert not any(
            0xD800 <= ord(ch) <= 0xDFFF for ch in surr_row["legacy_metadata"]["bad"]
        )
        nan_row = [
            msgspec.json.decode(r["data"].encode("utf-8"))
            for r in rows
            if "m_nan_json" in r["data"]
        ][0]
        assert nan_row["legacy_metadata"] == {
            "p_val": "NaN",
            "hi": "Infinity",
            "lo": "-Infinity",
        }
    finally:
        v1.close()


def test_migrator_p1_31_duplicate_root_path_and_p1_32_delegate_messages(
    tmp_path: pathlib.Path,
) -> None:
    src_dir = tmp_path / "src_p31_32"
    db_path, st = _fresh_v063(src_dir)
    shared_dir = tmp_path / "shared_ws"
    shared_dir.mkdir()
    p1 = st.create_project(name="Proj A", folder_path=str(shared_dir))
    p2 = st.create_project(name="Proj B", folder_path=str(shared_dir))
    f1 = st.new_frame(project_id=p1["project_id"], name="Root A")
    f2 = st.new_frame(project_id=p2["project_id"], name="Root B")
    st.add_message(root_frame_id=f1, frame_id=f1, role="user", content="msg in A")
    st.add_message(root_frame_id=f2, frame_id=f2, role="user", content="msg in B")
    st.close()

    # Add a delegate frame under f1 with a delegate message, cell, and frame_step
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "UPDATE projects SET created_at = 1760000000100 WHERE project_id = ?",
            (p1["project_id"],),
        )
        con.execute(
            "UPDATE projects SET created_at = 1760000000200 WHERE project_id = ?",
            (p2["project_id"],),
        )
        con.execute(
            "INSERT INTO frames(frame_id, project_id, parent_id, root_frame_id, kind, name, depth, created_at, updated_at) "
            "VALUES ('del_1', ?, ?, ?, 'delegate', 'Worker', 1, 1760000001000, 1760000001000)",
            (p1["project_id"], f1, f1),
        )
        con.execute(
            "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
            "VALUES ('m_del', ?, ?, 'del_1', 1, 'assistant', 'delegate reply', 1760000001100)",
            (f1, f1),
        )
        con.execute(
            "INSERT INTO frame_steps(step_id, frame_id, seq, kind, title, summary, status, created_at, updated_at) "
            "VALUES ('st_del', 'del_1', 1, 'analysis', 'Step 1', 'delegate step', 'done', 1760000001200, 1760000001200)"
        )
        con.execute(
            "INSERT INTO execution_log(producing_cell_id, frame_id, root_frame_id, project_id, "
            "cell_seq, cell_index, language, status, code, code_hash, stdout, stderr, wall_s, created_at) "
            "VALUES ('cell_del', 'del_1', ?, ?, 7, 3, 'python', 'ok', 'x=1', 'chash7', 'out7', 'err7', 0.25, 1760000001300)",
            (f1, p1["project_id"]),
        )
        con.commit()
    finally:
        con.close()

    target = tmp_path / "v1_p31_32"
    res = migrate_v063(db_path, target)
    assert res.exit_code == EXIT_OK

    v1 = sqlite3.connect(res.db_path)
    v1.row_factory = sqlite3.Row
    try:
        # #31: Both projects imported; second has synthetic root and archived_at
        projs = {
            r["id"]: dict(r)
            for r in v1.execute("SELECT * FROM project").fetchall()
        }
        assert len(projs) == 2
        assert projs[p1["project_id"]]["root_path"] == str(shared_dir)
        assert projs[p1["project_id"]]["archived_at"] is None
        assert projs[p2["project_id"]]["root_path"] == f"v063://project/{p2['project_id']}"
        assert projs[p2["project_id"]]["archived_at"] is not None

        # Project B's chat & message survived (not orphaned)
        b_msgs = v1.execute(
            "SELECT text FROM item WHERE session_id = ?", (f2,)
        ).fetchall()
        assert [r["text"] for r in b_msgs] == ["msg in B"]

        # #32: Delegate message, step, and cell all landed in del_1, NOT f1
        root_texts = [
            r["text"]
            for r in v1.execute(
                "SELECT text FROM item WHERE session_id = ? ORDER BY seq", (f1,)
            ).fetchall()
        ]
        assert root_texts == ["msg in A"]

        del_items = v1.execute(
            "SELECT kind, text, data FROM item WHERE session_id = 'del_1' ORDER BY seq"
        ).fetchall()
        del_texts = [r["text"] for r in del_items]
        assert "delegate reply" in del_texts
        assert "delegate step" in del_texts
        assert "x=1" in del_texts

        # Mapped columns from execution_log preserved
        code_data = json.loads(
            [r["data"] for r in del_items if r["kind"] == "code"][0]
        )
        assert code_data["cell_seq"] == 7
        assert code_data["cell_index"] == 3
        assert code_data["old_code_hash"] == "chash7"
        assert code_data["wall_s"] == 0.25
        res_data = json.loads(
            [r["data"] for r in del_items if r["kind"] == "code_result"][0]
        )
        assert res_data["stdout"] == "out7"
        assert res_data["stderr"] == "err7"
    finally:
        v1.close()


def test_migrator_p1_33_secret_scrubbing_quarantine_masking_and_permissions(
    tmp_path: pathlib.Path,
) -> None:
    src_dir = tmp_path / "src_p33"
    db_path, st = _fresh_v063(src_dir)
    proj = st.create_project(name="P1", folder_path=str(tmp_path / "ws_p33"))
    fid = st.new_frame(project_id=proj["project_id"], name="Chat")
    st.add_message(root_frame_id=fid, frame_id=fid, role="user", content="hi")
    st.upsert_connector(
        connector_id="sec-mcp",
        name="Sec MCP",
        command=["uvx", "tool"],
        args=[
            "--api-key",
            "sk-ant-ARGSECRET1",
            "--token=TOKSECRET2",
            "DB_PASSWORD=PASSSECRET3",
            "https://alice:URLPASS4@api.example.com/v1?api_key=QSECRET5",
        ],
        env={"OPENAI_API_KEY": "ENVSECRET6"},
        enabled=True,
    )
    st.close()

    con = sqlite3.connect(db_path)
    try:
        # Endpoint with URL password, credential, and start_script secrets
        con.execute(
            "INSERT INTO managed_endpoints(name, url, skill, port, start_script, stop_script, "
            "live_route, credential, status, created_at, updated_at) "
            "VALUES ('ep1', 'https://bob:EPPASS7@gpu.local:8000/v1?token=EPQ8', 'sk', 8000, "
            "'export API_TOKEN=SCRIPTSEC9\nserver --secret=FLAGSEC10', 'stop', '/r', 'CREDSEC11', "
            "'running', 1760000000000, 1760000000000)"
        )
        # Quarantined connector (bad env JSON) containing raw secrets
        con.execute(
            "INSERT INTO connectors(connector_id, name, description, command, args, env, enabled, created_at, updated_at) "
            "VALUES ('bad-conn', 'Bad', '', 'cmd', '[\"--api-key\",\"sk-ant-QUARANTINE12\"]', "
            "'{broken sk-ant-QUARANTINE13', 1, 1760000000000, 1760000000000)"
        )
        con.commit()
    finally:
        con.close()

    target = tmp_path / "v1_p33"
    res = migrate_v063(db_path, target)
    assert res.exit_code == EXIT_QUARANTINED

    # Target dir 0700 and target DB 0600
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert stat.S_IMODE(res.db_path.stat().st_mode) == 0o600

    secrets = [
        "sk-ant-ARGSECRET1",
        "TOKSECRET2",
        "PASSSECRET3",
        "URLPASS4",
        "QSECRET5",
        "ENVSECRET6",
        "EPPASS7",
        "EPQ8",
        "SCRIPTSEC9",
        "FLAGSEC10",
        "CREDSEC11",
        "sk-ant-QUARANTINE12",
        "sk-ant-QUARANTINE13",
    ]
    v1 = sqlite3.connect(res.db_path)
    try:
        all_settings = "\n".join(
            r[0] for r in v1.execute("SELECT value FROM setting").fetchall()
        )
    finally:
        v1.close()
    q_text = res.quarantine_path.read_text("utf-8")

    for sec in secrets:
        assert sec not in all_settings, f"leaked in settings: {sec}"
        assert sec not in q_text, f"leaked in quarantine.jsonl: {sec}"


def test_migrator_p2_shm_tool_failed_regex_schema_mismatch_i5_and_batching(
    tmp_path: pathlib.Path,
) -> None:
    # 1. -shm dropped from SIDECAR_SUFFIXES
    assert "-shm" not in SIDECAR_SUFFIXES
    assert SIDECAR_SUFFIXES == ("", "-wal", "-journal")

    src_dir = tmp_path / "src_p2"
    db_path, st = _fresh_v063(src_dir)
    proj = st.create_project(name="P2", folder_path=str(tmp_path / "ws_p2"))
    pid = proj["project_id"]
    fid = st.new_frame(project_id=pid, name="Chat P2")

    # Harmless settings with key/auth substrings must survive; real secrets must be dropped
    st.set_setting("ui.keyboard", '"qwerty"')
    st.set_setting("ui.author", '"Dr. Smith"')
    st.set_setting("ui.monkey", '"patch"')
    st.set_setting("ui.api_token", '"drop-me"')
    st.set_setting("ui.clientSecret", '"drop-me-2"')
    st.close()

    # Add 550 messages + a tool_failed action event + mapped action_events columns + garbage -shm
    con = sqlite3.connect(db_path)
    try:
        for i in range(550):
            con.execute(
                "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'user', ?, ?)",
                (f"m_{i}", fid, fid, fid, i + 1, f"msg {i}", 1760000000000 + i),
            )
        con.execute(
            "INSERT INTO action_groups(group_id, root_frame_id, branch_id, turn_id, ordinal, kind, created_at) "
            "VALUES ('ag1', ?, ?, 't1', 1, 'tool', 1760000002000)",
            (fid, fid),
        )
        con.execute(
            "INSERT INTO action_events(event_id, group_id, sequence, type, action_id, tool_call_id, "
            "canonical_arguments, raw_arguments, result, created_at) "
            "VALUES ('ae_fail', 'ag1', 9, 'tool_failed', 'act_9', 'tc_9', '{\"x\":1}', '{\"x\": 1}', "
            "'Traceback: BoomError', 1760000002100)"
        )
        con.commit()
    finally:
        con.close()

    # Plant garbage -shm sidecar; must NOT be copied or hashed
    shm_path = db_path.with_name(db_path.name + "-shm")
    shm_path.write_bytes(b"GARBAGE_SHM_BYTES" * 100)

    target = tmp_path / "v1_p2"
    res = migrate_v063(db_path, target, batch_size=100)
    assert res.exit_code == EXIT_OK
    assert "openai4s.db-shm" not in res.receipt["source_files_sha256"]

    v1 = sqlite3.connect(res.db_path)
    v1.row_factory = sqlite3.Row
    try:
        # Harmless keys preserved, secret keys dropped
        settings = {
            r["key"]: json.loads(r["value"])
            for r in v1.execute("SELECT key, value FROM setting").fetchall()
        }
        assert settings["ui.keyboard"] == "qwerty"
        assert settings["ui.author"] == "Dr. Smith"
        assert settings["ui.monkey"] == "patch"
        assert "ui.api_token" not in settings
        assert "ui.clientSecret" not in settings

        # tool_failed has status='error' and all mapped columns
        ae_row = v1.execute(
            "SELECT data FROM item WHERE json_extract(data, '$.old_event_id') = 'ae_fail'"
        ).fetchone()
        assert ae_row is not None
        ae_data = json.loads(ae_row["data"])
        assert ae_data["status"] == "error"
        assert ae_data["old_sequence"] == 9
        assert ae_data["action_id"] == "act_9"
        assert ae_data["raw_args"] == '{"x": 1}'
        assert ae_data["result"] == "Traceback: BoomError"

        # All 550 batched messages migrated cleanly
        msg_cnt = v1.execute(
            "SELECT COUNT(*) FROM item WHERE json_extract(data, '$.source_table') = 'messages'"
        ).fetchone()[0]
        assert msg_cnt == 550
    finally:
        v1.close()

    # 2. Invariant I5 queries ACTUAL target DB rows (detects missing row via hook)
    def _delete_one_project(staging_dir: pathlib.Path) -> None:
        con_p = sqlite3.connect(staging_dir / "v1.partial")
        try:
            con_p.execute("DELETE FROM project WHERE id = ?", (pid,))
            con_p.commit()
        finally:
            con_p.close()

    with pytest.raises(Refuse, match="I5 failed"):
        migrate_v063(db_path, tmp_path / "v1_i5_fail", _after_stage_hook=_delete_one_project)

    # 3. Schema-hash mismatch (extra index passes I4 table/col check, fails schema sha256)
    con_idx = sqlite3.connect(db_path)
    con_idx.execute("CREATE INDEX idx_extra_schema_drift ON projects(name)")
    con_idx.commit()
    con_idx.close()

    with pytest.raises(Refuse, match="schema sha256 mismatch"):
        migrate_v063(db_path, tmp_path / "v1_schema_mismatch")

    rc = migrator_main([str(db_path), str(tmp_path / "v1_schema_mismatch_cli")])
    assert rc == EXIT_REFUSED
    assert not (tmp_path / "v1_schema_mismatch_cli").exists()


def test_migrator_batch_insert_fallback_isolates_single_bad_row(
    tmp_path: pathlib.Path,
) -> None:
    """When one row in a batch fails a SQLite constraint, only that row is quarantined."""
    src_dir = tmp_path / "src_batch_fallback"
    db_path, st = _fresh_v063(src_dir)
    proj = st.create_project(name="P_batch", folder_path=str(tmp_path / "ws_bf"))
    pid = proj["project_id"]
    fid = st.new_frame(project_id=pid, name="Chat BF")
    st.close()

    # Insert 10 valid messages and inject a custom DDL trigger that rejects msg #5
    con = sqlite3.connect(db_path)
    try:
        for i in range(10):
            con.execute(
                "INSERT INTO messages(message_id, root_frame_id, branch_id, frame_id, seq, role, content, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'user', ?, ?)",
                (f"m_{i}", fid, fid, fid, i + 1, f"msg-{i}", 1760000000000 + i),
            )
        con.commit()
    finally:
        con.close()

    base_ddl = (
        pathlib.Path(__file__).resolve().parents[1]
        / "openscidesk"
        / "store"
        / "schema.sql"
    ).read_text("utf-8")
    custom_ddl = tmp_path / "schema_with_poison_trigger.sql"
    custom_ddl.write_text(
        base_ddl
        + "\nCREATE TRIGGER poison_msg_5 BEFORE INSERT ON item "
        "WHEN NEW.text = 'msg-5' "
        "BEGIN SELECT RAISE(ABORT, 'simulated batch row failure'); END;\n",
        encoding="utf-8",
    )

    target = tmp_path / "v1_batch_fallback"
    res = migrate_v063(db_path, target, ddl_path=custom_ddl, batch_size=10)
    assert res.exit_code == EXIT_QUARANTINED
    assert res.receipt["tables"]["messages"]["source"] == 10
    assert res.receipt["tables"]["messages"]["migrated"] == 9
    assert res.receipt["tables"]["messages"]["quarantined"] == 1

    v1 = sqlite3.connect(res.db_path)
    try:
        texts = [r[0] for r in v1.execute("SELECT text FROM item ORDER BY seq").fetchall()]
        assert texts == [f"msg-{i}" for i in range(10) if i != 5]
        # Sequences must remain strictly gapless 1..9
        seqs = [r[0] for r in v1.execute("SELECT seq FROM item ORDER BY seq").fetchall()]
        assert seqs == list(range(1, 10))
    finally:
        v1.close()

